"""Public web research for the Strata chat UI."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlsplit

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from serve.web_reader import ReadError, download, public_url, read_page, tidy

SLOTS = threading.BoundedSemaphore(2)
PRIVATE_QUERY = re.compile(
    r"https?://|www\.|(?:[a-z]:\\|/users/|/home/)|[\w.+-]+@[\w.-]+\.|"
    r"(?:password|passwd|token|api[_ -]?key|secret|authorization|كلمة المرور)\s*[:=]|"
    r"\b(?:bearer\s+|sk-[\w-]{10,}|ghp_[\w]{10,})|\x60{3}", re.I)


def validate(data):
    if not isinstance(data, dict):
        raise ValueError
    urls = data.get("urls", [])
    query = data.get("query", "")
    focus = data.get("focus", "")
    budget = data.get("budget", 12000)
    if (not isinstance(urls, list) or len(urls) > 4
            or not all(isinstance(u, str) and 0 < len(u) <= 2048 for u in urls)
            or not isinstance(query, str) or len(query) > 240 or PRIVATE_QUERY.search(query)
            or not isinstance(focus, str) or len(focus) > 600
            or not (urls or query.strip()) or type(budget) is not int):
        raise ValueError
    return dict(urls=list(dict.fromkeys(urls)), query=tidy(query), focus=tidy(focus), budget=max(1600, min(24000, budget)))


def run(data, cancel):
    """Keep web parsing off the model server. Bound concurrency, wall time and worker memory."""
    plan = validate(data)
    if not SLOTS.acquire(blocking=False):
        raise RuntimeError("busy")
    try:
        with subprocess.Popen([sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve())],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
            try:
                payload = json.dumps(plan).encode()
                end = time.monotonic() + 22
                while not cancel.is_set() and time.monotonic() < end:
                    try:
                        output, _ = proc.communicate(payload, timeout=.3)
                        if proc.returncode:
                            raise RuntimeError("worker")
                        return json.loads(output)
                    except subprocess.TimeoutExpired:
                        payload = None
                raise RuntimeError("timeout")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
    finally:
        SLOTS.release()


def memory_limit():
    cap = 512 * 1024**2
    if os.name == "nt":
        from serve import winjob
        import ctypes
        k32 = winjob._k32
        job = k32.CreateJobObjectW(None, None)
        info = winjob._ExtendedLimits()
        info.BasicLimitInformation.LimitFlags = 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
        info.ProcessMemoryLimit = cap
        if not (job and k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
                and k32.AssignProcessToJobObject(job, k32.GetCurrentProcess())):
            raise RuntimeError("worker")
    elif sys.platform.startswith("linux"):
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))


class LiteResults(HTMLParser):
    def __init__(self):
        super().__init__()
        self.results = []
        self.capture = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "a" and "result-link" in classes:
            url = a.get("href") or ""
            p = urlsplit(url)
            if p.hostname in ("duckduckgo.com", "www.duckduckgo.com", "lite.duckduckgo.com"):
                url = parse_qs(p.query).get("uddg", [""])[0]
            self.results.append(dict(url=url, title="", snippet=""))
            self.capture = ("a", "title")
        if tag == "td" and "result-snippet" in classes and self.results:
            self.capture = ("td", "snippet")

    def handle_data(self, data):
        if self.capture:
            self.results[-1][self.capture[1]] += data

    def handle_endtag(self, tag):
        if self.capture and self.capture[0] == tag:
            self.capture = None


def search_results(query, engine, deadline):
    if engine == "DuckDuckGo":
        host = "lite.duckduckgo.com"
        url = "https://" + host + "/lite/?" + urlencode({"q": query})
    else:
        host = "www.bing.com"
        url = "https://" + host + "/search?" + urlencode({"format": "rss", "q": query})
    raw = download(url, deadline, 1024**2, provider=host)[3]
    if engine == "DuckDuckGo":
        parser = LiteResults()
        parser.feed(raw.decode("utf-8", "replace"))
        parser.close()
        return parser.results
    if b"<!DOCTYPE" in raw.upper() or b"\0" in raw:
        raise ReadError("format")
    return [dict(url=item.findtext("link", ""), title=item.findtext("title", ""),
                 snippet=item.findtext("description", "")) for item in ET.fromstring(raw).iter("item")]


def category(url, title=""):
    p = urlsplit(url)
    host = p.hostname.lower()
    path = p.path.lower()
    if re.search(r"(^|\.)(gov|gouv|gob|mil)(\.|$)", host) or host in {"www.who.int", "www.un.org", "europa.eu"}:
        return "public"
    if re.search(r"(^|\.)(edu|ac|arxiv\.org|doi\.org|nature\.com|sciencedirect\.com|researchgate\.net)(\.|$)", host):
        return "research"
    if re.search(r"(^|\.)(docs?|developer|manual|learn|readthedocs|support)\.", host) or re.search(r"/(docs?|manual|reference|documentation)/", path):
        return "docs"
    if re.search(r"(^|\.)(reddit|stackoverflow|stackexchange|quora|forum|forums|community|discuss)\.", host):
        return "community"
    if re.search(r"(^|\.)(wikipedia|britannica|wikimedia|wikibooks)\.", host):
        return "reference"
    if re.search(r"(^|\.)(news|reuters|bbc|cnn|aljazeera|apnews)\.", host) or "/news/" in path:
        return "news"
    if re.search(r"(^|\.)(youtube\.com|youtu\.be|vimeo\.com|dailymotion\.com)$", host):
        return "video"
    if host in {"github.com", "gitlab.com", "pypi.org", "www.npmjs.com"}:
        return "code"
    if path.endswith(".pdf"):
        return "document"
    if re.search(r"\b(tutorial|how to|guide|شرح|دليل|كيفية)\b", title.lower()):
        return "guide"
    return "article"


STOP = set(("in to is for with of or the and how what when from on latest about this web search"
            " عن من في ما علي الي التي الذي هذا هذه بين كيف هل اخر احدث اليوم ابحث بحث رابط الموقع").split())
FOLD = str.maketrans("أإآىؤئ", "ااايوي")


def terms(text):
    text = unicodedata.normalize("NFKC", text).casefold().translate(FOLD)
    text = re.sub(r"[\u0640\u064b-\u065f]", "", text)
    tokens = re.findall(r"[\u0621-\u064a]+|[a-z0-9_+#]+|[^\W\d_]+", text)
    return {w.removeprefix("ال") for w in tokens if w not in STOP and len(w) > 1}


def key(url):
    p = urlsplit(url)
    params = sorted((k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith(("utm_", "gclid", "fbclid")))
    return p.hostname.removeprefix("www."), unquote(p.path).rstrip("/"), tuple(params)


def rank(rows, query, strict=False):
    """Combine provider order, topic coverage, requested source types and domain diversity."""
    wanted = terms(query)
    preferred = {"docs", "public", "research", "reference"}
    for pattern, kinds in [(r"news|latest|recent|أخبار|اخبار|أحدث|آخر", {"news", "public"}),
                           (r"paper|research|study|دراس|أبحاث|علمي", {"research", "public"}),
                           (r"tutorial|guide|how to|شرح|كيفية|دليل", {"docs", "guide"}),
                           (r"docs?|documentation|توثيق", {"docs", "code"})]:
        if re.search(pattern, query, re.I):
            preferred = kinds
            break
    hits, seen, titles = [], set(), set()
    for i, row in enumerate(rows[:25]):
        try:
            url = public_url(row["url"])
        except ReadError:
            continue
        title, snippet = tidy(row["title"])[:180], tidy(row["snippet"])[:480]
        if not title or key(url) in seen or title.casefold() in titles:
            continue
        host = urlsplit(url).hostname.removeprefix("www.")
        if host == "duckduckgo.com" or host.endswith(".duckduckgo.com"):
            continue
        matched = wanted & terms(title + " " + snippet + " " + unquote(url))
        if strict and wanted and len(matched) < min(2, len(wanted)):
            continue
        seen.add(key(url))
        titles.add(title.casefold())
        kind = category(url, title)
        score = (4 / (1 + i * .55) + 4 * len(matched) / max(1, len(wanted))
                 + 1.8 * len(wanted & terms(title)) / max(1, len(wanted)) + (1.6 if kind in preferred else 0))
        hits.append((score, host, dict(title=title, url=url, text=snippet, category=kind, kind="snippet", date="", partial=True)))
    hits.sort(key=lambda h: -h[0])
    ordered, rest, hosts = [], [], set()
    for _, host, hit in hits:
        (rest if host in hosts else ordered).append(hit)
        hosts.add(host)
    # Reserve a reading slot for an institutional result already ranked highly by the search engine.
    # This also covers cross-language queries that share no words with a primary source's title.
    institutional = {"public", "research", "docs"} & preferred
    if not any(item["category"] in institutional for item in ordered[:3]):
        for i, item in enumerate(ordered[3:6], 3):
            if item["category"] in institutional:
                ordered.insert(2, ordered.pop(i))
                break
    return (ordered + rest)[:5]


def search(query, deadline):
    for engine in ("DuckDuckGo", "Bing"):
        try:
            rows = search_results(query, engine, deadline)
            hits = rank(rows, query, strict=engine == "Bing")
            if hits:
                return engine, hits
        except (ReadError, ET.ParseError, ValueError, UnicodeError, AssertionError):
            pass
    return "", []


def passages(text, focus, limit):
    if len(text) <= limit:
        return text
    words = terms(focus)
    width = min(700, max(120, limit // 4))
    blocks = []
    start = 0
    while start < len(text):
        end = min(len(text), start + width)
        if end < len(text):
            for boundary in ("\n", ". ", " "):
                cut = text.rfind(boundary, start + width * 2 // 3, end)
                if cut >= 0:
                    end = cut + 1
                    break
        blocks.append(text[start:end].strip())
        start = end
    # Keep the introduction and the most relevant passages. For a summary sample across the page.
    count = max(1, (limit + 3) // (width + 3))
    weights = [len(words & terms(block)) for block in blocks]
    chosen = {0}
    for i in sorted(range(len(blocks)), key=lambda n: -weights[n]):
        if not weights[i] or len(chosen) >= count:
            break
        chosen.add(i)
    for i in range(count):
        if len(chosen) >= count:
            break
        chosen.add(round(i * (len(blocks) - 1) / max(1, count - 1)))
    return "\n…\n".join(blocks[i] for i in sorted(chosen))[:limit]


def fetch_source(url, deadline, hit=None):
    try:
        page = read_page(url, deadline)
        if hit and page["title"] == urlsplit(page["url"]).hostname:
            page["title"] = hit["title"]
        page["category"] = category(page["url"], page["title"])
        return page, None
    except ReadError as exc:
        code = str(exc)
    except (ValueError, OSError, AssertionError, RecursionError):
        code = "format"
    if hit and hit["text"] and code != "blocked":
        return hit, None
    return None, code


def collect(urls, query, focus, budget):
    end = time.monotonic() + 18
    sources, errors, engine = [], [], ""
    with ThreadPoolExecutor(max_workers=5) as pool:
        direct = [pool.submit(fetch_source, url, end) for url in urls]
        hits = []
        if query:
            engine, hits = search(query, end)
            if not hits:
                errors.append({"code": "search"})
        # Direct URLs come first even when they finish last.
        for n, future in enumerate(direct, 1):
            source, error = future.result()
            if source:
                sources.append(source)
            else:
                errors.append(dict(link=n, code=error))
        keys = {key(s["url"]) for s in sources}
        hits = [hit for hit in hits if key(hit["url"]) not in keys][:6-len(sources)]
        jobs = [pool.submit(fetch_source, hit["url"], end, hit) for hit in hits[:3]]
        for i, hit in enumerate(hits):
            source = jobs[i].result()[0] if i < len(jobs) else hit
            if source and source["text"]:
                sources.append(source)
    unique, seen, bodies = [], set(), set()
    for source in sources:
        if key(source["url"]) not in seen and source["text"] not in bodies:
            seen.add(key(source["url"]))
            bodies.add(source["text"])
            unique.append(source)
    # Give the unused quota of short pages and search snippets to longer articles.
    for i, s in enumerate(sorted(unique, key=lambda item: len(item["text"]))):
        quota = budget // (len(unique) - i)
        text = passages(s["text"], query or focus, quota)
        s["partial"] |= len(text) < len(s["text"])
        s["text"] = text
        budget -= len(text)
    return dict(sources=unique, errors=errors, engine=engine)


if __name__ == "__main__":
    memory_limit()
    request = validate(json.load(sys.stdin))
    print(json.dumps(collect(**request), ensure_ascii=True))
