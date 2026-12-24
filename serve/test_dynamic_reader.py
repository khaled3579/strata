"""Offline regression tests for conditional, first-party JavaScript rendering."""
import base64
import io
import json
import os
import time
import unittest
from unittest.mock import Mock, patch

from serve import dynamic_reader as js, web_reader as reader


ROOT = "https://reader.example.org/"
SHELL = b'<title>Demo</title><main id="app">Loading...</main><script src="/app.js"></script>'
ARTICLE = "A useful paragraph that is generated only after the data arrives."
RESULT = {"text": ARTICLE, "title": "Article", "partial": False}


class Decision(unittest.TestCase):
    def evaluate(self, html, url=ROOT):
        parser = reader.Article()
        title, body, _ = parser.extract(html)
        return js.needed(url, title, body, html, parser)

    def test_empty_and_loading_shells(self):
        for html in [SHELL.decode(), '<div id="root"></div><script type="module" src="/bundle"></script>',
                     '<title>Test</title><h1>Test</h1><p>Login</p><script src="a.js"></script>',
                     '<p>جارٍ التحميل...</p><script type="text/javascript" src="/main.js"></script>']:
            self.assertTrue(self.evaluate(html), html)

    def test_ordinary_pages_and_metadata_do_not_execute(self):
        for html in ['<h1>News</h1><p>Short article.</p><script src="/stats.js"></script>',
                     '<script type="application/ld+json">{}</script>',
                     '<article>' + ARTICLE * 20 + '</article><script>render()</script>']:
            self.assertFalse(self.evaluate(html))

    def test_private_and_challenge_pages_are_skipped(self):
        for fragment in ['<input type="password">', '<title>Just a moment...</title>',
                         '<div class="cf-turnstile"></div>', '<div>Please verify you are human</div>',
                         '<h2>Sign in to continue</h2>']:
            self.assertFalse(self.evaluate(fragment + SHELL.decode()))
        for url in ['http://reader.example.org/', ROOT+'?access_token=abc', ROOT+'login', ROOT+'?sig=abc']:
            self.assertFalse(self.evaluate(SHELL.decode(), url))

    def test_both_html_transports_and_site_policy(self):
        raw = reader.ProtectedBody(SHELL, "default-src 'self'")
        for browser in (False, True):
            with patch.object(js, "render", return_value=RESULT) as render:
                page = reader.parse_document(ROOT, "text/html", None, raw, browser=browser, deadline=float("inf"))
                self.assertEqual((page["url"],page["text"],page["kind"]), (ROOT,ARTICLE,"dynamic"))
                render.assert_called_once_with(ROOT, SHELL.decode(), "default-src 'self'", float("inf"))

    def test_reject_placeholder_or_verification(self):
        for text in ["Loading...", "Please verify you are human", "Access denied", ""]:
            with patch.object(js, "render", return_value=dict(RESULT, text=text)):
                with self.assertRaisesRegex(reader.ReadError, "dynamic"):
                    reader.parse_document(ROOT, "text/html", None, SHELL, deadline=float("inf"))

    def test_no_login_or_local_network_on_render_errors(self):
        with patch.object(reader, "download", return_value=(ROOT,"text/html",None,SHELL)), \
                patch.object(js, "render",return_value=None), patch.object(reader, "browser_request") as fetch:
            with self.assertRaisesRegex(reader.ReadError, "dynamic"):
                reader.read_page(ROOT,float("inf"))
            fetch.assert_not_called()


class Resources(unittest.TestCase):
    def test_policy_rejects_before_any_request(self):
        resources = js.Resources(ROOT,float("inf"))
        with patch.object(reader, "download") as fetch:
            for url in ["http://reader.example.org/", "https://third.example.org/", "https://127.0.0.1/",
                        "https://localhost/", "file:///private", ROOT+"?token=hidden", ROOT+"logout", ROOT+"telemetry",
                        "https://user@reader.example.org/", "https://reader.example.org:8443/s"]:
                self.assertEqual(resources.get("script",url), b"")
            self.assertEqual(resources.get("frame",ROOT), b"")
            self.assertEqual(js.Resources(ROOT,0).get("script",ROOT), b"")
            fetch.assert_not_called()

    def test_script_json_and_cap(self):
        resources = js.Resources(ROOT,float("inf"))
        with patch.object(reader, "download",return_value=(ROOT,"application/json",None,b"{}")) as fetch:
            self.assertEqual(resources.get("script", ROOT), b"")
            self.assertEqual(resources.get("data", ROOT), b"application/json e30=")
            self.assertEqual(fetch.call_args.kwargs, {"provider":"reader.example.org","redirects":False})
            resources.remaining = 1
            self.assertEqual(resources.get("data",ROOT),b"")
            resources.remaining = 100
            resources.count = js.MAX_REQUESTS
            self.assertEqual(resources.get("data",ROOT),b"")
            self.assertEqual(fetch.call_count, 3)

    def test_only_plain_text_fields_survive(self):
        data = dict(RESULT, url="https://other.example.org/", private="ignore", html="<script>ignored</script>")
        output = b"TEXT " + base64.b64encode(json.dumps(data).encode()) + b"\n"
        proc = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(output))
        self.assertEqual(js.exchange(proc,ROOT,SHELL,"",float("inf")), RESULT)

    def test_unrecognised_message_does_not_trigger_io(self):
        proc = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(b"POST data https://reader.example.org/\n"))
        with patch.object(reader, "download") as get:
            self.assertIsNone(js.exchange(proc,ROOT,SHELL,"",float("inf")))
            get.assert_not_called()


@unittest.skipUnless(os.name == "nt" and os.getenv("STRATA_TEST_WEBVIEW") == "1", "Windows WebView2 opt-in")
class RenderFixture(unittest.TestCase):
    def test_isolated_webview(self):
        # Only synthetic responses. No fixture endpoint is contacted.
        script = """
        (async () => {
          const fresh = !localStorage.getItem('seen') && !document.cookie;
          localStorage.setItem('seen', 'true'); document.cookie='test=1';
          const data = await fetch('/data').then(r=>r.json());
          const blocked = await fetch('/write',{method:'POST'}).then(r=>!r.ok).catch(()=>true);
          const safe = !window.open && !window.RTCPeerConnection && !navigator.clipboard && !window.WebSocket;
          if(fresh && safe && blocked) document.querySelector('#app').textContent=data.text;
        })();"""
        def respond(url, *args, **kwargs):
            if url == ROOT+"app.js":
                return url, "text/javascript", None, script.encode()
            self.assertEqual(url, ROOT+"data")
            return url, "application/json", None, json.dumps(RESULT).encode()
        with patch.object(reader, "download", side_effect=respond) as fetch:
            for _ in range(2):
                doc = js.render(ROOT,SHELL.decode(),"",time.monotonic()+15)
                self.assertEqual(doc["text"],ARTICLE)
            self.assertEqual(fetch.call_count,4)
            locked = js.render(ROOT,SHELL.decode(),"script-src 'none'",time.monotonic()+15)
            self.assertFalse(locked and js.improved("Loading...",locked))
            self.assertEqual(fetch.call_count,4)
