"""Conditional script rendering inside a second, isolated WebView2 process."""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from urllib.parse import unquote, urlsplit

from serve import web_reader as reader, winjob

MAX_REQUESTS = 20
MAX_RUNTIME = 12
TYPES = {
    "script": {"text/javascript", "application/javascript", "application/x-javascript", "application/ecmascript"},
    "style": {"text/css"},
    "data": {"application/json", "text/plain", "application/xml", "text/xml", "text/html", "text/csv"},
}
SENSITIVE = re.compile(
    r"(?:[?&]|^)(?:token|key|api[_-]?key|auth|code|session(?:id)?|password|secret|sig(?:nature)?|"
    r"(?:access|refresh|id)_token|x-amz-credential|x-amz-signature|x-goog-signature)="
    r"|/(?:login|logout|sign[-_]?in|sign[-_]?out|oauth|checkout|unsubscribe|password-reset)(?:[/?]|$)", re.I)
TRACKING = re.compile(r"/(?:analytics|telemetry|beacon|track(?:ing)?|pixel|collect)(?:[./?_-]|$)", re.I)
GATE = re.compile(
    r"captcha|verify (?:that )?you are (?:a )?human|checking your browser|just a moment|"
    r"access denied|security verification|attention required|you have been blocked|"
    r"sign (?:in|up) to (?:read|continue)|members?[- ]only (?:story|content)|"
    r"تحقق من أنك إنسان|سجل الدخول للمتابعة|التحقق من هويتك", re.I)
WAIT = re.compile(r"(?:^|\n)\s*(?:loading(?:\s+(?:content|data))?|please wait|جار[ٍي]? التحميل)[ .…!]*($|\n)|"
                  r"(?:enable|requires?|turn on|need to enable) (?:your )?javascript|"
                  r"javascript (?:is )?(?:disabled|required)|تفعيل (?:جافا|javascript)", re.I)


def needed(url, title, body, html, parser):
    """Don't execute for readable articles, authentication or human verification."""
    if (not parser.scripts or not url.startswith("https://") or parser.password or len(body) > 1200
            or SENSITIVE.search(unquote(url)) or GATE.search(title + "\n" + body)
            or re.search(r"/cdn-cgi/challenge-platform|cf-chl-|__cf_chl_|g-recaptcha|h-captcha|cf-turnstile",
                         html, re.I)):
        return False
    if not body or WAIT.search(body) and len(body) < 450:
        return True
    # Header, footer and login links are common on otherwise empty app shells.
    shell = {title.casefold(), "log in", "login", "sign in", "register", "menu", "home", "تسجيل الدخول", "القائمة"}
    if all(line.strip().casefold() in shell for line in body.splitlines()):
        return True
    if parser.app_root and len(body) < 400 and not parser.paragraph:
        return True
    return len(body) < 90 and not parser.paragraph and re.search(
        r"\b(?:innerHTML|innerText|textContent|appendChild|createElement|fetch|XMLHttpRequest|"
        r"render|mount|append|document\.write)\b|<script\b[^>]*\bsrc\s*=", html, re.I) is not None


def improved(original, result):
    text = result["text"]
    if (len(text) < 12 or reader.tidy(original) == reader.tidy(text) or reader.challenge(result["title"], text)
            or GATE.search(result["title"] + "\n" + text[:900]) or (len(text) < 400 and WAIT.search(text))):
        return False
    return not original or WAIT.search(original) is not None or len(text) >= len(original) + 12


class Resources:
    """Only the parent performs outbound GETs. Never forward headers from the renderer."""
    def __init__(self, url, deadline):
        self.host = urlsplit(reader.public_url(url)).hostname
        self.deadline = deadline
        self.remaining = reader.MAX_BYTES
        self.count = 0

    def get(self, kind, url):
        if kind not in TYPES or self.count >= MAX_REQUESTS or self.remaining <= 0:
            return b""
        self.count += 1
        try:
            url = reader.public_url(url)
            parts = urlsplit(url)
            if (parts.scheme != "https" or parts.hostname != self.host or SENSITIVE.search(unquote(url))
                    or TRACKING.search(unquote(parts.path))
                    or time.monotonic() >= self.deadline):
                return b""
            _, mime, _, raw = reader.download(url, min(self.deadline, time.monotonic() + 3),
                                               self.remaining, provider=self.host, redirects=False)
            self.remaining -= len(raw)
            if self.remaining < 0 or not raw:
                return b""
            if kind == "data" and re.fullmatch(r"application/[\w.-]+\+json", mime):
                mime = "application/json"
            if mime not in TYPES[kind]:
                return b""
            return mime.encode("ascii") + b" " + base64.b64encode(raw)
        except (reader.ReadError, OSError, ValueError):
            return b""


def exchange(proc, url, html, policy, deadline):
    resources = Resources(url, deadline)
    proc.stdin.write((resources.host + "\n" + url + "\n").encode("ascii"))
    proc.stdin.write(base64.b64encode(policy.encode("utf-8")) + b"\n")
    proc.stdin.write(base64.b64encode(html) + b"\n")
    proc.stdin.flush()
    for _ in range(MAX_REQUESTS + 1):
        line = proc.stdout.readline(3_000_000)
        if not line.endswith(b"\n") or time.monotonic() >= deadline:
            return None
        if line.startswith(b"TEXT "):
            data = json.loads(base64.b64decode(line[5:].strip(), validate=True))
            if (not isinstance(data, dict) or not isinstance(data.get("text"), str)
                    or not isinstance(data.get("title"), str) or not isinstance(data.get("partial"), bool)):
                return None
            text = "\n".join(t for ln in data["text"][:reader.MAX_CHARS].splitlines() if (t := reader.tidy(ln)))
            return {"title": reader.tidy(data["title"])[:200], "text": text, "partial": data["partial"]}
        if len(line) > 2100 or not line.startswith(b"GET "):
            return None
        _, kind, target = line.rstrip(b"\r\n").decode("ascii").split(" ", 2)
        proc.stdin.write(resources.get(kind, target) + b"\n")
        proc.stdin.flush()
    return None


def render(url, html, policy, deadline):
    """One fresh process per render. Its input excludes history, credentials and project data."""
    if os.name != "nt" or not reader.ISOLATED_READER.is_file():
        return None
    try:
        url = reader.public_url(url)
        payload = html.encode("utf-8")
        if (not url.startswith("https://") or SENSITIVE.search(unquote(url)) or len(url) > 2048
                or len(payload) > reader.MAX_BYTES or len(policy) > 16384 or re.search(r"[^\x20-\x7e]", policy)):
            return None
        with reader.BROWSER_SLOTS:
            end = min(deadline, time.monotonic() + MAX_RUNTIME)
            if end - time.monotonic() < 2:
                return None
            with tempfile.TemporaryDirectory(prefix="strata-js-", ignore_cleanup_errors=True) as profile:
                with subprocess.Popen([str(reader.ISOLATED_READER), profile, "render"],
                                      cwd=reader.ISOLATED_READER.parent, creationflags=subprocess.CREATE_NO_WINDOW,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
                    guard = threading.Timer(max(.1, end - time.monotonic()), proc.kill)
                    try:
                        if not winjob.contain(proc):
                            return None
                        guard.start()
                        data = exchange(proc, url, payload, policy, end)
                        if data and proc.wait(timeout=1.5) == 0:
                            return data
                    finally:
                        guard.cancel()
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait()
                        time.sleep(.35)
    except (reader.ReadError, OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
        return None
    return None
