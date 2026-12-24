"""Public, read-only HTTP(S). No ambient credentials. Script rendering has a separate resource policy."""
from __future__ import annotations

import base64
import codecs
import http.client
import io
import ipaddress
import os
import re
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import zlib
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

MAX_BYTES = 5 * 1024 * 1024
MAX_CHARS = 300_000
HEADERS = {"User-Agent": "StrataReader/1.0", "Accept-Encoding": "identity", "Connection": "close"}
BLOCKED = ("localhost", "local", "lan", "internal", "home.arpa", "onion", "invalid", "test", "example")


class ReadError(Exception):
    """A short error code suitable for display without exposing internal addresses or credentials."""
    def __init__(self, code, url=None):
        super().__init__(code)
        self.url = url  # Internal retry destination only. Never interpolate it into an error.


class ProtectedBody(bytes):
    """Keep enforced CSP alongside HTML without changing the downloader's return shape."""
    def __new__(cls, raw, policy):
        obj = super().__new__(cls, raw)
        obj.policy = policy
        return obj


def check_address(value):
    ip = ipaddress.ip_address(value)
    if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local
            or ip.is_unspecified or ip.is_private or str(ip) == "168.63.129.16"
            or (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip.is_site_local
                                     or ip not in ipaddress.ip_network("2000::/3")))):
        raise ReadError("blocked")


def public_url(raw):
    if (not isinstance(raw, str) or len(raw) > 2048 or re.search(r"[\x00-\x20\x7f\\\s]", raw)):
        raise ReadError("invalid")
    try:
        p = urlsplit(raw)
        if (p.scheme not in ("http", "https") or not p.hostname or p.username is not None
                or "%" in p.netloc or p.port not in (None, 443 if p.scheme == "https" else 80)):
            raise ReadError("blocked")
        host = p.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            if ("." not in host or len(host) > 253 or any(host == s or host.endswith("." + s) for s in BLOCKED)
                    or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s) for s in host.split("."))):
                raise ReadError("blocked")
        else:
            check_address(host)
            if ip.version == 6:
                host = f"[{host}]"
        path = quote(p.path or "/", safe="/%:@!$&'()*+,;=-._~")
        query = quote(p.query, safe="/%?:@!$&'()*+,;=-._~")
        return urlunsplit((p.scheme, host, path, query, ""))
    except (ValueError, UnicodeError):
        raise ReadError("invalid") from None


def public_addresses(host, port):
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not answers:
        raise ReadError("network")
    for family, _, _, _, addr in answers:
        if family not in (socket.AF_INET, socket.AF_INET6) or "%" in addr[0]:
            raise ReadError("blocked")
        check_address(addr[0])
    return answers


def dial(address, timeout, source_address=None):
    """Check *all* answers, then connect to an exact sockaddr. Host and TLS still use the DNS name."""
    answers = public_addresses(*address)
    end = time.monotonic() + timeout
    for family, kind, proto, _, addr in sorted(answers, key=lambda item: item[0] != socket.AF_INET)[:3]:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(max(.1, end - time.monotonic()))
            sock.connect(addr)
            return sock
        except OSError:
            sock.close()
            if time.monotonic() >= end:
                raise ReadError("timeout") from None
    raise ReadError("network")


def redirect_url(url, location):
    if not location:
        raise ReadError("redirect")
    try:
        target = public_url(urljoin(url, location))
    except ValueError:
        raise ReadError("invalid") from None
    if url.startswith("https://") and not target.startswith("https://"):
        raise ReadError("blocked")
    return target


def download(url, deadline, limit=MAX_BYTES, provider=None, *, redirects=True):
    """Follow only validated hops. Search providers cannot redirect the query to a different host."""
    for _ in range(5):
        url = public_url(url)
        parsed = urlsplit(url)
        if provider and (parsed.scheme != "https" or parsed.hostname != provider):
            raise ReadError("blocked")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ReadError("timeout")
        cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        conn = cls(parsed.hostname, timeout=min(6, remaining))
        conn._create_connection = dial
        try:
            conn.request("GET", urlunsplit(("", "", parsed.path, parsed.query, "")), headers=HEADERS)
            with conn.getresponse() as r:
                if r.status in (301, 302, 303, 307, 308):
                    if not redirects:
                        raise ReadError("redirect")
                    url = redirect_url(url, r.getheader("Location"))
                    continue
                if r.status != 200:
                    raise ReadError("http_" + str(r.status))
                if r.length is not None and r.length > limit:
                    raise ReadError("size")
                raw = r.read(limit + 1)
                if len(raw) > limit:
                    raise ReadError("size")
                encoding = r.getheader("Content-Encoding", "identity").lower()
                if encoding == "gzip":
                    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    raw = d.decompress(raw, limit + 1)
                    if len(raw) > limit or not d.eof:
                        raise ReadError("size")
                elif encoding != "identity":
                    raise ReadError("format")
                if r.headers.get_content_type() == "text/html" and r.getheader("Content-Security-Policy"):
                    raw = ProtectedBody(raw, r.getheader("Content-Security-Policy"))
                return url, r.headers.get_content_type(), r.headers.get_content_charset(), raw
        except ReadError as exc:
            exc.url = url
            raise
        except ssl.SSLError:
            raise ReadError("tls") from None
        except TimeoutError:
            raise ReadError("timeout", url) from None
        except (http.client.HTTPException, OSError, zlib.error, ValueError):
            raise ReadError("network", url) from None
        finally:
            conn.close()
    raise ReadError("redirect")


def tidy(s):
    return " ".join(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", s).split())


class Article(HTMLParser):
    """Collect block text. Prefer the main content over page furniture when it is substantial."""
    skip = set("script style noscript svg iframe form button nav footer aside template canvas select audio video".split())
    void = set("area base br col embed hr img input link meta param source track wbr".split())
    blocks = set("div section article main p li h1 h2 h3 h4 h5 h6 pre blockquote br hr tr dt dd table ul ol".split())

    def __init__(self, article_only=False):
        super().__init__()
        self.article_only = article_only
        self.scripts = self.app_root = self.paragraph = self.password = False
        self.canonical = ""
        self.stack = []
        self.lines, self.main, self.buf, self.title = [], [], [], []
        self.meta_title = self.date = ""
        self.hidden = self.primary = self.heading = 0

    def flush(self):
        line = tidy("".join(self.buf))
        self.buf.clear()
        if line:
            self.lines.append(line)
            if self.primary:
                self.main.append(line)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script" and (a.get("type") or "").split(";")[0].strip().lower() in (
                "", "module", "text/javascript", "application/javascript", "application/ecmascript"):
            self.scripts = True
        if tag == "input" and (a.get("type") or "").lower() == "password":
            self.password = True
        if not self.hidden and tag not in self.skip:
            if (a.get("id") or "").lower() in ("root", "app", "__next", "__nuxt", "app-root") or tag == "app-root":
                self.app_root = True
            if tag in ("article", "p", "pre", "blockquote", "table"):
                self.paragraph = True
        if tag == "link" and a.get("rel") == "canonical":
            self.canonical = a.get("href") or ""
        if tag == "meta":
            name = (a.get("property") or a.get("name") or "").lower()
            value = tidy(a.get("content") or "")
            if name == "og:title":
                self.meta_title = value[:200]
            if name in ("article:published_time", "datepublished", "date", "pubdate") and re.match(r"\d{4}-\d\d-\d\d", value):
                self.date = value[:10]
        if tag in self.blocks:
            self.flush()
        if tag in self.void:
            return
        if len(self.stack) >= 1024:
            raise ReadError("format")
        hidden = (tag in self.skip or "hidden" in a or a.get("aria-hidden") == "true"
                  or a.get("role") in ("navigation", "banner", "contentinfo", "search", "menu")
                  or (a.get("id") or "") in ("p-lang", "mw-panel", "mw-navigation", "mw-head", "toc"))
        main = tag == "article" or (not self.article_only and (tag == "main" or a.get("role") == "main"))
        self.stack.append((tag, hidden, main))
        self.hidden += hidden
        self.primary += main
        self.heading += tag == "title"

    def handle_endtag(self, tag):
        if tag in self.blocks:
            self.flush()
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for name, hidden, main in self.stack[i:]:
                    self.hidden -= hidden
                    self.primary -= main
                    self.heading -= name == "title"
                del self.stack[i:]
                break

    def handle_data(self, data):
        if not self.hidden:
            if self.heading:
                self.title.append(data)
            else:
                self.buf.append(data)

    def extract(self, html):
        self.feed(html)
        self.close()
        self.flush()
        body = "\n".join(self.main)
        if not self.article_only and len(body) < 160:
            body = "\n".join(self.lines)
        return self.meta_title or tidy("".join(self.title))[:200], body, self.date


def decode(raw, charset):
    if not charset:
        match = re.search(rb"""charset\s*=\s*["']?([\w-]+)""", raw[:4096], re.I)
        charset = match[1].decode("ascii") if match else "utf-8-sig"
    try:
        name = codecs.lookup(charset).name
        if name.startswith(("utf-8", "utf-16", "iso8859-", "cp125", "shift_jis", "gb", "big5", "euc")):
            return raw.decode(name, "replace")
    except (ValueError, LookupError):
        pass
    return raw.decode("utf-8-sig", "replace")


def pdf_text(raw):
    try:
        from pypdf import PdfReader
        doc = PdfReader(io.BytesIO(raw), strict=False)
        if doc.is_encrypted:
            raise ReadError("encrypted")
        pages = []
        for i in range(min(40, len(doc.pages))):
            pages.append(doc.pages[i].extract_text() or "")
            if sum(map(len, pages)) >= MAX_CHARS:
                break
        return tidy((doc.metadata or {}).get("/Title") or "")[:200], "\n".join(pages), len(pages) < len(doc.pages)
    except ImportError:
        raise ReadError("pdf_missing") from None
    except ReadError:
        raise
    except Exception:
        raise ReadError("pdf") from None


def _reader_path(root):
    # Resolve the executable from the trusted installation, never from a project or URL.
    relative = Path("Scripts/strata-webview/IsolatedReader.exe")
    bundled = root / ".portable/py" / relative
    return bundled if bundled.is_file() else root / ".venv" / relative


ISOLATED_READER = _reader_path(Path(__file__).resolve().parents[1])
BROWSER_SLOTS = threading.BoundedSemaphore(2)
RETRYABLE = {"empty", "network", "timeout", "format", "http_400", "http_403", "http_406", "http_408",
             "http_415", "http_500", "http_502", "http_503", "http_504", "http_520", "http_522", "http_524"}


def medium_story(url):
    """Keep Medium's article extraction and canonical URL check independent of the transport."""
    p = urlsplit(public_url(url))
    if p.scheme != "https" or p.hostname != "medium.com":
        return ""
    path = unquote(p.path).rstrip("/")
    if not re.fullmatch(r"/@?[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,79}/[a-zA-Z0-9_-]{1,600}-[a-f0-9]{12}", path):
        return ""
    return "https://medium.com" + path


def browser_request(url, deadline):
    """Fetch a single document in a disposable WebView. The helper never follows redirects."""
    from serve import winjob
    if os.name != "nt" or not ISOLATED_READER.is_file():
        raise ReadError("unavailable")
    url = public_url(url)
    parsed = urlsplit(url)
    host = parsed.hostname
    if len(url) > 2048:
        raise ReadError("invalid")
    with BROWSER_SLOTS:
        if deadline - time.monotonic() < 1:
            raise ReadError("timeout")
        answers = public_addresses(host, 443 if parsed.scheme == "https" else 80)
        address = next((addr[0] for family, _, _, _, addr in answers if family == socket.AF_INET),
                       answers[0][4][0])
        payload = (host + "\n" + url + "\n").encode("ascii")
        # Use a fresh InPrivate WebView. Never attach to a running browser or inherit its profile.
        with tempfile.TemporaryDirectory(prefix="strata-web-", ignore_cleanup_errors=True) as profile:
            with subprocess.Popen([str(ISOLATED_READER), profile, address], cwd=ISOLATED_READER.parent,
                                  creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
                try:
                    if not winjob.contain(proc):
                        raise ReadError("unavailable")
                    timeout = max(.1, min(12, deadline - time.monotonic()))
                    output, _ = proc.communicate(payload, timeout=timeout)
                    if proc.returncode:
                        raise ReadError("unavailable")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate()
                    # Allow WebView2 to release its transient profile before removing it on Windows.
                    time.sleep(.35)
    header, sep, raw = output.partition(b"\n")
    if not sep or len(header) > 4100 or not re.fullmatch(rb"\d{3} [^\r\n\x00]*", header):
        raise ReadError("format")
    media = header[4:].decode("utf-8")
    if header[:3] == b"200" and "\t" in media:
        media, policy = media.rsplit("\t", 1)
        raw = ProtectedBody(raw, base64.b64decode(policy, validate=True).decode("utf-8"))
    return int(header[:3]), media, raw


def browser_download(url, deadline):
    seen = set()
    for _ in range(4):
        url = public_url(url)
        url = medium_story(url) or url
        if url in seen:
            break
        seen.add(url)
        status, info, raw = browser_request(url, deadline)
        if status in (301, 302, 303, 307, 308):
            url = redirect_url(url, info)
            continue
        if status != 200:
            raise ReadError("http_" + str(status))
        if len(raw) > MAX_BYTES:
            raise ReadError("size")
        header = Message()
        header["Content-Type"] = info
        return url, header.get_content_type(), header.get_content_charset(), raw
    raise ReadError("redirect")


def medium_article(story, raw, kind="webview"):
    if not raw or len(raw) > MAX_BYTES:
        return None
    parser = Article(article_only=True)
    title, body, date = parser.extract(decode(raw, "utf-8"))
    if (not title or len(body) < 160 or not parser.canonical or challenge(title, body)
            or medium_story(parser.canonical) != story):
        return None
    preview = re.search(r"member.only story|sign (?:up|in) to (?:continue|keep) reading|"
                        r"this story is for members only", body, re.I)
    return dict(url=story, title=title, text=body[:MAX_CHARS], date=date, kind=kind,
                partial=bool(preview) or len(body) > MAX_CHARS)


def challenge(title, body):
    return (re.search(r"^just a moment\b|^attention required!.*cloudflare|^security verification$|"
                      r"^(?:access denied|forbidden|robot check|captcha|403 forbidden)(?:$| *[|:-])", title, re.I)
            or re.fullmatch(r"loading[.… ]*|please wait[.… ]*|جار[ٍي]? التحميل[.… ]*", body, re.I)
            or (len(body) < 1400 and re.search(
                r"enable javascript|verify (?:that )?you are (?:a )?human|checking your browser|"
                r"please complete the captcha|you have been blocked|يرجى تفعيل جافا|تحقق من أنك إنسان|"
                r"please sign in to continue|access to this page has been denied",
                title + " " + body, re.I)))


def read_page(url, deadline):
    """Direct first for both links and search hits. Retry only recoverable document failures."""
    target = public_url(url)
    mime = None
    try:
        target, mime, charset, raw = download(target, deadline)
        return parse_document(target, mime, charset, raw, deadline=deadline)
    except ReadError as original:
        if str(original) not in RETRYABLE or (mime and mime not in ("text/html", "application/xhtml+xml")):
            raise
        try:
            return parse_document(*browser_download(original.url or target, deadline), browser=True, deadline=deadline)
        except ReadError as retry:
            if str(retry) in {"blocked", "invalid", "tls", "size", "dynamic", "http_401", "http_429", "http_451"}:
                raise
        except (OSError, ValueError, AssertionError, subprocess.TimeoutExpired):
            pass
        # Preserve the original diagnostic if no readable alternative was returned.
        raise


def parse_document(final, mime, charset, raw, *, browser=False, deadline=0):
    title = date = ""
    partial = False
    if raw.startswith(b"%PDF-") or mime == "application/pdf":
        title, body, partial = pdf_text(raw)
        kind = "pdf"
    elif mime in ("text/html", "application/xhtml+xml"):
        story = medium_story(final)
        if story:
            article = medium_article(story, raw, kind="webview" if browser else "html")
            if not article:
                raise ReadError("empty")
            return article
        html = decode(raw, charset)
        parser = Article()
        title, body, date = parser.extract(html)
        if parser.scripts and mime == "text/html" and deadline > time.monotonic():
            from serve import dynamic_reader
            if dynamic_reader.needed(final, title, body, html, parser):
                result = dynamic_reader.render(final, html, getattr(raw, "policy", ""), deadline)
                if result and dynamic_reader.improved(body, result):
                    return dict(url=final, title=result["title"] or title or urlsplit(final).hostname,
                                text=result["text"], date=date, kind="dynamic", partial=result["partial"])
                # A navigation shell is not evidence that we read the requested article.
                raise ReadError("dynamic")
        kind = "html"
    elif mime in ("text/plain", "text/markdown", "text/csv", "application/json", "text/xml", "application/xml"):
        body = decode(raw, charset)
        kind = "text"
    else:
        raise ReadError("format")
    partial = partial or len(body) > MAX_CHARS
    body = "\n".join(s for line in body[:MAX_CHARS].splitlines() if (s := tidy(line)))
    if not body or (kind == "html" and challenge(title, body)):
        raise ReadError("empty")
    return dict(url=final, title=title or urlsplit(final).hostname, text=body, date=date,
                kind="webview" if browser else kind, partial=partial)
