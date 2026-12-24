"""Network-free unit tests and local HTTP integration for Strata's web reader."""
from __future__ import annotations

import http.client
import io
import json
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from serve import web_reader as reader, web_research as web
from serve.frontend import ChatTemplate
from serve.server import ByteTokenizer, MockEngine, Service, serve


class Reader(unittest.TestCase):
    def test_reader_follows_the_installation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Strata portable"
            helper = Path("Scripts/strata-webview/IsolatedReader.exe")
            original = root / ".venv" / helper
            portable = root / ".portable/py" / helper
            for installed in (original, portable):
                installed.parent.mkdir(parents=True)
                installed.touch()
                self.assertEqual(reader._reader_path(root), installed)

    def test_pdf_metadata_and_page_limit(self):
        from pypdf import PdfWriter
        writer = PdfWriter()
        writer.add_metadata({"/Title": "Strata test"})
        for _ in range(41):
            writer.add_blank_page(width=72, height=72)
        data = io.BytesIO()
        writer.write(data)
        title, content, truncated = reader.pdf_text(data.getvalue())
        self.assertEqual(title, "Strata test")
        self.assertEqual(content.count("\n"), 39)
        self.assertTrue(truncated)

    def test_private_addresses(self):
        for url in ("file:///secrets", "http://127.0.0.1", "http://localhost", "http://a.local",
                    "http://[::1]", "http://[::ffff:127.0.0.1]", "http://169.254.169.254",
                    "http://10.0.0.5", "http://[fc00::1]", "http://224.0.0.1", "http://100.64.0.1",
                    "http://example.org:8080", "http://user@site.org", "http://site.org\\@bad.org",
                    "https://site.org/\nheader", "https://site.org:80/"):
            with self.subTest(url=url), self.assertRaises(reader.ReadError):
                reader.public_url(url)

    def test_public_path_query_unicode(self):
        self.assertEqual(reader.public_url("https://EXAMPLE.org/aب?q=3&x=1#top"),
                         "https://example.org/a%D8%A8?q=3&x=1")

    def test_mixed_dns_answers_are_not_contacted(self):
        results = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip,443)) for ip in ("8.8.8.8","127.0.0.1")]
        with patch.object(socket, "getaddrinfo", return_value=results), patch.object(socket,"socket") as connect:
            with self.assertRaises(reader.ReadError):
                reader.dial(("example.org",443), 1)
            connect.assert_not_called()

    def test_connect_to_validated_ip_only(self):
        results = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8",443))]
        with patch.object(socket, "getaddrinfo", return_value=results) as dns, patch.object(socket,"socket") as sock:
            reader.dial(("example.org",443), 1)
            dns.assert_called_once()
            sock.return_value.connect.assert_called_once_with(("8.8.8.8",443))

    def test_redirect_to_loopback_is_blocked(self):
        with patch.object(http.client, "HTTPSConnection") as conn:
            response = conn.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            response.getheader.return_value = "https://127.0.0.1/"
            with self.assertRaisesRegex(reader.ReadError, "blocked"):
                reader.download("https://example.org/",float("inf"))
            conn.assert_called_once()

    def test_byte_limit(self):
        with patch.object(http.client, "HTTPSConnection") as conn:
            response = conn.return_value.getresponse.return_value.__enter__.return_value
            response.status, response.length = 200, 1025
            with self.assertRaisesRegex(reader.ReadError, "size"):
                reader.download("https://example.org/",float("inf"),1024)
            response.read.assert_not_called()

    def test_article_removes_page_chrome_and_scripts(self):
        title, text, date = reader.Article().extract("""
            <title>عنوان</title><meta property="article:published_time" content="2026-01-04T16:30Z">
            <nav>MENU</nav><main><h1>Introduction</h1><p>Some <b>important</b> text</p>
            <script>BAD</script><span hidden>HIDDEN</span><footer>FOOT</footer></main>""")
        self.assertEqual((title, text, date), ("عنوان", "Introduction\nSome important text", "2026-01-04"))

    def test_format_and_empty(self):
        for mime, raw, error in [("video/mp4", b"demo", "format"), ("text/html", b"Enable JavaScript", "empty")]:
            with patch.object(reader, "download", return_value=("https://example.org/",mime,None,raw)):
                with self.assertRaisesRegex(reader.ReadError,error):
                    reader.read_page("https://example.org/",0)


class Medium(unittest.TestCase):
    story = "https://medium.com/@a.writer/a-sample-story-123456789abc"
    text = "A paragraph from a public article. " * 12

    def html(self, url=None, body=None):
        return (f'<link rel="canonical" href="{url or self.story}">'
                '<meta property="og:title" content="Example story">'
                '<meta property="article:published_time" content="2025-09-09T13:48:29Z">'
                '<main>Recommendations<article><script>do not import</script>'
                f'<p>{body or self.text}</p></article>Related articles</main>').encode()

    def test_direct_success_never_opens_browser(self):
        with patch.object(reader, "download", return_value=(self.story, "text/html", None, self.html())), \
                patch.object(reader, "browser_request") as fetch:
            page = reader.read_page(self.story, 10)
            self.assertEqual((page["text"], page["kind"]), (self.text.strip(), "html"))
            fetch.assert_not_called()

    def test_refusal_recovers_only_article_and_removes_query(self):
        request = self.story.replace("@", "%40") + "?source=tracking&sk=private#bookmark"
        with patch.object(reader, "download", side_effect=reader.ReadError("http_403")), \
                patch.object(reader, "browser_request", return_value=(200, "text/html", self.html())) as fetch:
            page = reader.read_page(request, 10)
            fetch.assert_called_once_with(self.story, 10)
            self.assertEqual(page, dict(title="Example story", text=self.text.strip(), date="2025-09-09",
                                        kind="webview", partial=False, url=self.story))

    def test_wrong_article_empty_and_oversize_never_replace_403(self):
        for raw in [self.html(self.story+"1"), self.html(body="log in"), b"",
                    b"<title>Attention Required! | Cloudflare</title>" + b"X"*1000,
                    self.html().replace(b"article>", b"section>")]:
            with patch.object(reader, "download", side_effect=reader.ReadError("http_403")), \
                    patch.object(reader, "browser_request", return_value=(200, "text/html", raw)):
                with self.assertRaisesRegex(reader.ReadError, "http_403"):
                    reader.read_page(self.story, 10)

    def test_scripted_challenge_with_200_is_not_an_article(self):
        raw = b"<title>Attention Required! | Cloudflare</title>" + b"X"*1000
        with patch.object(reader, "download", return_value=(self.story, "text/html", None, raw)), \
                patch.object(reader, "browser_request", return_value=(200, "text/html", self.html())) as fetch:
            self.assertEqual(reader.read_page(self.story, 12)["kind"], "webview")
            fetch.assert_called_once()

    def test_public_preview_is_partial(self):
        self.assertTrue(reader.medium_article(self.story, self.html(body="Member-only story " + self.text))["partial"])

    def test_search_hits_try_browser_before_snippet(self):
        hit = {"text":"preview", "kind":"snippet"}
        with patch.object(reader, "download", side_effect=reader.ReadError("http_403")), \
                patch.object(reader, "browser_request", return_value=(200, "text/html", self.html())) as fetch:
            page, error = web.fetch_source(self.story, 10, hit)
            self.assertIsNone(error)
            self.assertEqual(page["kind"], "webview")
            fetch.assert_called_once_with(self.story, 10)

    def test_browser_timeout_preserves_direct_error(self):
        with patch.object(reader, "download", side_effect=reader.ReadError("http_403")), \
                patch.object(reader, "browser_request", side_effect=subprocess.TimeoutExpired("reader", 12)):
            with self.assertRaisesRegex(reader.ReadError, "http_403"):
                reader.read_page(self.story, 10)

    @unittest.skipUnless(reader.os.name == "nt", "Windows network checks")
    def test_browser_rechecks_dns_before_launch(self):
        results = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ("8.8.8.8", "127.0.0.1")]
        with patch.object(Path, "is_file", return_value=True), patch.object(socket, "getaddrinfo", return_value=results), \
                patch.object(subprocess, "Popen") as launch:
            with self.assertRaisesRegex(reader.ReadError, "blocked"):
                reader.browser_request(self.story, float("inf"))
            launch.assert_not_called()


class IsolatedReader(unittest.TestCase):
    url = "https://docs.example.org/a?q=42"
    answer = (200, "text/html; charset=utf-8", "<title>مرجع</title><main>نص الصفحة</main>".encode())

    def test_direct_succeeds_without_helper(self):
        with patch.object(reader, "download", return_value=(self.url,"text/html","utf-8",self.answer[2])), \
                patch.object(reader, "browser_request") as fetch:
            self.assertEqual(reader.read_page(self.url, 10)["kind"], "html")
            fetch.assert_not_called()

    def test_recovery_on_multiple_public_domains_and_errors(self):
        for url in [self.url, "http://example.net/", "https://example.edu/about", "https://medium.com/",
                    "https://example.com/topic/%D9%86", "https://www.example.org/?id=42&lang=ar"]:
            for error in ["http_403", "network", "timeout", "format", "http_503", "http_406"]:
                with self.subTest(url=url, error=error), \
                        patch.object(reader, "download", side_effect=reader.ReadError(error)), \
                        patch.object(reader, "browser_request", return_value=self.answer) as fetch:
                    page = reader.read_page(url+"#section", 10)
                    self.assertEqual((page["kind"], page["text"], page["url"]), ("webview","نص الصفحة",url))
                    fetch.assert_called_once_with(url, 10)

    def test_no_retry_for_address_policy_auth_or_permanent_failures(self):
        with patch.object(reader, "browser_request") as fetch:
            for url in ["http://127.0.0.1", "file:///secret", "http://user@site.org/", "http://localhost/"]:
                with self.assertRaises(reader.ReadError):
                    reader.read_page(url, 10)
            for code in ["tls", "http_401", "http_404", "http_410", "http_429", "http_451",
                         "size", "blocked", "invalid", "encrypted", "redirect"]:
                with patch.object(reader, "download", side_effect=reader.ReadError(code)):
                    with self.assertRaisesRegex(reader.ReadError, code):
                        reader.read_page(self.url, 10)
            with patch.object(reader, "download", return_value=(self.url, "video/mp4", None, b"demo")):
                with self.assertRaisesRegex(reader.ReadError, "format"):
                    reader.read_page(self.url, 10)
            fetch.assert_not_called()

    def test_follows_valid_redirects_and_preserves_charset(self):
        final = "https://www.example.net/path"
        with patch.object(reader, "download", side_effect=reader.ReadError("http_403",final)), \
                patch.object(reader, "browser_request", side_effect=[(302, "/second", b""),
                    (200, "text/html; charset=windows-1256", "<p>مثال</p>".encode("cp1256"))]) as fetch:
            page = reader.read_page(self.url, 10)
            self.assertEqual(page["url"], "https://www.example.net/second")
            self.assertEqual(page["text"], "مثال")
            self.assertEqual(fetch.call_args_list[0].args, (final, 10))

    def test_browser_redirect_rechecks_target(self):
        for loc in ["https://127.0.0.1/private", "http://example.org/", "file:///file", "//localhost"]:
            with patch.object(reader, "browser_request", return_value=(302,loc,b"")) as fetch:
                with self.assertRaisesRegex(reader.ReadError,"blocked"):
                    reader.browser_download(self.url, 10)
                fetch.assert_called_once()
        with patch.object(reader, "browser_request", return_value=(302,self.url,b"")) as fetch:
            with self.assertRaisesRegex(reader.ReadError, "redirect"):
                reader.browser_download(self.url, 10)
            fetch.assert_called_once()

    def test_unreadable_browser_results_do_not_replace_snippets(self):
        hit = dict(url=self.url, text="Preview", kind="snippet", partial=True)
        for body in (b"<title>Access denied</title>Denied", b"Please verify you are human", b"Loading...",
                     b"<script>code</script>", b"<title>Just a moment</title>Wait"):
            with patch.object(reader, "download", side_effect=reader.ReadError("empty")), \
                    patch.object(reader, "browser_request", return_value=(200, "text/html", body)) as fetch:
                self.assertEqual(web.fetch_source(self.url, 10, hit), (hit, None))
                fetch.assert_called_once()

    def test_browser_size_and_no_local_fallback(self):
        with patch.object(reader,"browser_request",return_value=(200,"text/html",b"a"*(reader.MAX_BYTES+1))):
            with self.assertRaisesRegex(reader.ReadError, "size"):
                reader.browser_download(self.url,10)
        with patch.object(reader, "download", side_effect=reader.ReadError("http_403")), \
                patch.object(reader, "browser_request", side_effect=reader.ReadError("blocked")):
            self.assertEqual(web.fetch_source(self.url, 10, {"text":"preview"}), (None, "blocked"))

    def test_mixed_links_keep_successes_and_do_not_open_search(self):
        with patch.object(reader, "download", side_effect=reader.ReadError("http_403")), \
                patch.object(reader, "browser_request", return_value=self.answer), patch.object(web,"search") as search:
            d = web.collect([self.url, "http://localhost"], "", "", 10000)
            self.assertEqual(d["sources"][0]["category"],"docs")
            self.assertEqual(d["errors"], [{"link":2,"code":"blocked"}])
            search.assert_not_called()


class Research(unittest.TestCase):
    def test_private_query(self):
        for data in ([], {}, {"query":"secret=XYZ"}, {"query":"C:\\private"}, {"query":"test@example.org"},
                     {"query":"https://example.org"}, {"urls":["a"] * 5}, {"query":"abc", "budget":[]}):
            with self.assertRaises(ValueError):
                web.validate(data)

    def test_untangle_duckduckgo(self):
        p=web.LiteResults()
        p.feed('<a class="result-link" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2F">Py<b>thon</b></a>'
               '<td class="result-snippet">تعلّم &amp; اقرأ</td>')
        self.assertEqual(p.results,[dict(url="https://docs.python.org/", title="Python", snippet="تعلّم & اقرأ")])

    def test_rank_and_diversify(self):
        rows = [dict(url="https://"+url,title=title,snippet="python") for url, title in [
            ("forum.example.org/", "First post"), ("docs.python.org/a", "Python documentation"),
            ("docs.python.org/b", "Python tutorial"), ("docs.python.org/a?utm_source=x","Docs duplicate"),
            ("site.edu/1", "Python course"), ("other.net/", "Python course")]]
        out = web.rank(rows,"Python documentation")
        self.assertEqual(out[0]["category"],"docs")
        self.assertEqual(len(out),4)
        self.assertEqual(len({web.urlsplit(s["url"]).hostname for s in out[:3]}),3)
        self.assertEqual(web.rank(rows,"تلسكوب جيمس ويب",strict=True),[])

    def test_focus_and_budget(self):
        result = web.passages("Intro " + "a " * 3000 + "كواكب المريخ" + "b " * 3000, "المريخ", 1100)
        self.assertIn("المريخ", result)
        self.assertTrue(result.startswith("Intro"))
        self.assertLessEqual(len(result),1100)

    def test_cross_language_source(self):
        rows = [dict(url=f"https://p{i}.org/",title=f"جيمس ويب {i}",snippet="تلسكوب") for i in range(4)]
        rows.append(dict(url="https://science.nasa.gov/",title="James Webb",snippet="Space Telescope"))
        self.assertIn("public", [s["category"] for s in web.rank(rows, "تلسكوب جيمس ويب")[:3]])
        self.assertEqual(web.category("https://www.youtube.com/"),"video")

    def test_fallback_rejects_irrelevant_results(self):
        with patch.object(web,"search_results",side_effect=[reader.ReadError("timeout"),
                          [dict(title="generic", url="https://example.org/", snippet="irrelevant")]]) as search:
            self.assertEqual(web.search("unrelated query",0),("",[]))
            self.assertEqual(search.call_count,2)

    def test_read_only_never_searches(self):
        with patch.object(web,"search") as search, patch.object(web,"read_page",side_effect=reader.ReadError("empty")):
            out = web.collect(["https://example.org"], "", "local context", 5000)
            search.assert_not_called()
            self.assertEqual(out["errors"],[dict(link=1,code="empty")])

    def test_partial_failure_keeps_successes_and_labels_snippets(self):
        hit = dict(url="https://site.org/",title="Result",text="preview",kind="snippet",partial=True)
        with patch.object(web,"search",return_value=("DuckDuckGo",[hit])), \
             patch.object(web,"read_page",side_effect=reader.ReadError("timeout")):
            out = web.collect(["https://example.org"], "query", "", 4000)
            self.assertEqual(out["sources"][0]["kind"],"snippet")
            self.assertEqual(out["errors"][0]["link"],1)

    def test_isolated_worker(self):
        result = web.run(dict(urls=["http://localhost/"]), threading.Event())
        self.assertEqual(result["errors"][0]["code"],"blocked")

    @unittest.skipUnless(shutil.which("node"),"node required")
    def test_browser_logic(self):
        subprocess.run(["node", str(Path(__file__).with_suffix(".js"))],check=True,timeout=10)


class LocalAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tok = ByteTokenizer()
        cls.svc = Service(MockEngine(tok,"ok"),tok,ChatTemplate(Path(__file__).with_name("chat_template.jinja")))
        cls.httpd = serve(cls.svc,port=0)
        cls.host = f"127.0.0.1:{cls.httpd.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def post(self, data, origin=None, mime="application/json"):
        c = http.client.HTTPConnection(self.host,timeout=10)
        try:
            c.request("POST","/web/research",json.dumps(data),
                      {"Origin":origin or "http://"+self.host, "Content-Type":mime})
            r = c.getresponse()
            return r.status, r.getheader("Cache-Control"), json.loads(r.read())
        finally:
            c.close()

    def test_origin_type_and_limits(self):
        self.assertEqual(self.post({},"https://elsewhere.org")[0],403)
        self.assertEqual(self.post({},mime="text/plain")[0],415)
        self.assertEqual(self.post({"query":"a"*33000})[0],413)
        self.assertEqual(self.post({"query":"a"*241})[0],400)
        self.assertFalse(self.svc.active_cancels)

    def test_local_request_not_cached(self):
        code, cache, result = self.post({"urls":["http://127.0.0.1/"]})
        self.assertEqual((code,cache),(200,"no-store"))
        self.assertEqual(result["errors"][0]["code"],"blocked")
        self.assertFalse(self.svc.active_cancels)


if __name__ == "__main__":
    unittest.main()
