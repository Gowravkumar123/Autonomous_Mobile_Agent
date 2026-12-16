"""
Built-in read-only research tools (blueprint capability "Research: search, compare,
analyze"), available even with no MCP servers configured.

  web.search(query, max_results)  -> list of {title, url, snippet}
  web.fetch(url, max_chars)       -> page title + readable text

SECURITY: these run on the backend server, so web.fetch is an SSRF risk. Every hop
(including redirects) must resolve ONLY to public IPs — loopback, private, link-local
(e.g. the cloud metadata address 169.254.169.254), multicast and reserved ranges are
refused — and only http(s) on ports 80/443 is allowed. Responses are size-capped.
"""
from __future__ import annotations

import asyncio
import html
import ipaddress
import os
import re
import socket
import time
import urllib.parse as up
from html.parser import HTMLParser

import httpx

from .base import ALLOW, ToolError, ToolResult, ToolSpec

MAX_BYTES = 1_000_000
MAX_PDF_BYTES = 15_000_000
# Identify honestly (app/version + what it is). Wikimedia 403s browser-lookalike UAs —
# that broke every Wikipedia fetch on the server. Override with TOOLS_USER_AGENT (e.g. to
# add a contact URL/e-mail as Wikimedia's policy asks).
UA = "OnePieceAgent/0.4 (self-hosted personal assistant) httpx"
WIKI_API = "https://en.wikipedia.org/w/api.php"


async def _assert_public(url: str, allow_private: bool = False) -> None:
    u = up.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ToolError("only http(s) URLs are allowed")
    port = u.port or (443 if u.scheme == "https" else 80)
    if port not in (80, 443) and not allow_private:
        raise ToolError("only ports 80/443 are allowed")
    if allow_private:
        return
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(u.hostname, port,
                                                             type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ToolError(f"cannot resolve host {u.hostname}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise ToolError(f"refusing to fetch a non-public address ({u.hostname} -> {ip})")


_SKIP_TAGS = {"script", "style", "noscript", "svg", "template",
              # page chrome — live (chittorgarh IPO page): the first 3000 chars were all
              # site menus, so the model never saw the price band and made it up
              "nav", "header", "footer", "aside", "form", "select", "button"}
_BLOCK_TAGS = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section",
               "article", "main", "ul", "ol", "table", "br", "dd", "dt", "blockquote", "pre"}
_VOID_TAGS = {"br", "img", "hr", "input", "meta", "link", "area", "base", "col", "embed",
              "source", "track", "wbr", "param"}


class _TextParser(HTMLParser):
    """Linear-time HTML -> text (a hostile page can't make it backtrack: the old regexes
    took ~20 s on 160 KB of unclosed <script>/<main> tags and blocked the event loop)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title: list[str] = []
        self.all: list[str] = []
        self.main: list[str] = []        # text inside <main>/<article> (the content)
        self._skip = 0                   # depth inside skipped elements
        self._main = 0                   # depth inside main/article
        self._in_title = False

    def _out(self, s: str) -> None:
        self.all.append(s)
        if self._main:
            self.main.append(s)

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in ("main", "article") and not self._skip:
            self._main += 1
        if not self._skip:
            self._out("\n" if tag in _BLOCK_TAGS else " ")   # inline tags still split words

    def handle_startendtag(self, tag, attrs):
        if tag in _BLOCK_TAGS and not self._skip:
            self._out("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if tag == "title":
            self._in_title = False
        elif tag in ("main", "article") and self._main:
            self._main -= 1
        if self._skip:
            return
        if tag in ("td", "th"):
            self._out(" | ")             # table rows stay on one line: "Price Band | ₹400"
        elif tag in _BLOCK_TAGS:
            self._out("\n")
        else:
            self._out(" ")

    def handle_data(self, data):
        if self._in_title:
            self.title.append(data)
        elif not self._skip:
            self._out(data)


def _html_to_text(doc: str) -> tuple[str, str]:
    p = _TextParser()
    try:
        p.feed(doc)
        p.close()
    except Exception:                    # malformed markup: keep what was parsed
        pass
    title = re.sub(r"\s+", " ", "".join(p.title)).strip()
    main = "".join(p.main)
    text = main if len(re.sub(r"\s+", "", main)) > 400 else "".join(p.all)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    lines = [ln.strip(" |") for ln in text.split("\n")]
    lines = [ln for ln in lines if ln]
    return title, "\n".join(_label_tables(_drop_menus(lines)))


def _label_tables(lines: list[str]) -> list[str]:
    """Table rows get their column headers next to every value. Live: the header said
    "Period Ended | 30 Sep 2026 | 31 Mar 2026 | …" and the answer still called the
    six-month figures "FY 2026"; a labelled value can't be put in the wrong column."""
    out, head = [], None
    for ln in lines:
        cells = [c.strip() for c in ln.split(" | ")] if " | " in ln else []
        if len(cells) >= 3 and head and len(cells) == len(head):
            out.append(f"{cells[0]}: " + "; ".join(f"{h} = {v}" for h, v in zip(head[1:], cells[1:])))
            continue
        # A header names columns (dates, years, periods): few or no plain amounts in it.
        if len(cells) >= 3 and sum(bool(re.fullmatch(r"[\d,.\-–()%₹$ ]+", c)) for c in cells[1:]) == 0:
            head = cells
        elif not cells:
            head = None
        out.append(ln)
    return out


def _drop_menus(lines: list[str]) -> list[str]:
    """Remove runs of 5+ short, number-free lines — navigation menus and link lists
    ('IPO Dashboard', 'Current IPOs', ...). Real content has sentences or numbers."""
    def short(ln: str) -> bool:
        return len(ln.split()) <= 4 and not re.search(r"\d", ln)
    out: list[str] = []
    i = 0
    while i < len(lines):
        j = i
        while j < len(lines) and short(lines[j]):
            j += 1
        if j - i >= 5:
            i = j                                   # a menu: skip the whole run
            continue
        out.extend(lines[i:j] if j > i else [lines[i]])
        i = j if j > i else i + 1
    return out


def _pdf_text(raw: bytes) -> str:
    try:
        import io
        from pypdf import PdfReader
        r = PdfReader(io.BytesIO(raw))
        pages = list(r.pages[:40])
    except Exception as e:                                   # noqa: BLE001
        raise ToolError(f"couldn't read the PDF ({type(e).__name__}) — use a different source")
    out = []
    for pg in pages:
        try:                               # one unreadable page (a huge chart) mustn't sink the rest
            out.append(pg.extract_text() or "")
        except Exception:                                    # noqa: BLE001
            continue
    return "\n".join(out).strip()


async def fetch_text(url: str, max_chars: int = 6000, allow_private: bool = False,
                     transport=None) -> tuple[str, str, str]:
    """GET with manual, re-validated redirects. Returns (final_url, title, text)."""
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, transport=transport,
                                 headers={"User-Agent": UA}) as client:
        for _ in range(4):
            await _assert_public(url, allow_private)
            async with client.stream("GET", url) as r:
                if r.is_redirect and r.headers.get("location"):
                    url = up.urljoin(url, r.headers["location"])
                    continue
                if r.status_code >= 400:
                    raise ToolError(f"HTTP {r.status_code} from {url}")
                chunks, size = [], 0
                # Broker IPO notes are image-heavy PDFs (live: 8 MB): read those whole.
                cap = MAX_PDF_BYTES if "pdf" in r.headers.get("content-type", "") else MAX_BYTES
                async for chunk in r.aiter_bytes():
                    size += len(chunk)
                    if size > cap:
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks)
                ctype = r.headers.get("content-type", "")
            if "pdf" in ctype or raw[:5] == b"%PDF-":
                # Live: a broker's IPO note came back as raw PDF bytes.
                text = await asyncio.get_running_loop().run_in_executor(None, _pdf_text, raw)
                return url, "", text[:max_chars]
            body = raw.decode(r.encoding or "utf-8", errors="replace")
            if "html" in ctype or body.lstrip().startswith("<"):
                # Off the event loop: parsing a big page must not stall other users.
                title, text = await asyncio.get_running_loop().run_in_executor(
                    None, _html_to_text, body)
            else:
                title, text = "", body
            return url, title, text[:max_chars]
        raise ToolError("too many redirects")


# Text a script replaces once it loads: the real content isn't in the HTML.
_PLACEHOLDER = re.compile(r"(?:^|\n)\s*(?:loading\s*(?:\.\.\.|…)|loading data|please wait\s*"
                          r"(?:\.\.\.|…)?|please enable javascript|you need to enable javascript|"
                          r"javascript is (?:required|disabled))\s*(?:\n|$)", re.I)


def _body(title: str, text: str) -> str:
    return text.replace(title, "", 1).strip() if title else text.strip()


async def web_fetch(args: dict, *, allow_private: bool = False, render=None) -> ToolResult:
    t0 = time.monotonic()
    max_chars = int(args.get("max_chars") or 12000)
    url, title, text = await fetch_text(args["url"], max_chars, allow_private)
    rendered = False
    thin = len(_body(title, text)) < 200
    if thin or _PLACEHOLDER.search(text):
        # Live (ticker.finology.in): only the page title came back; investorgain's GMP
        # table said "Loading..." — the content is drawn by script. Render it once in a
        # real (headless, honest) browser and read that.
        if render is None and os.getenv("WEB_RENDER", "1") != "0":
            from .render import render_html as render
        if render is not None:
            try:
                final, html = await render(url, allow_private=allow_private)
            except ToolError:
                if thin:
                    raise
                final, html = "", ""                     # keep what the plain fetch got
            if html:
                r_title, r_text = await asyncio.get_running_loop().run_in_executor(
                    None, _html_to_text, html)
                if thin or len(_body(r_title, r_text)) >= len(_body(title, text)) * 0.8:
                    url, title, text = final, r_title or title, r_text[:max_chars]
                    rendered = True
    if len(_body(title, text)) < 200:
        # Still nothing (or no renderer): reported as "ok", the model kept re-fetching it
        # hoping for more. Say plainly that it can't be read.
        raise ToolError("the page has no readable text (it is loaded by script or blocked) "
                        "— use a different source")
    return ToolResult(True, f"{title}\n{url}\n\n{text}".strip(),
                      {"url": url, "title": title, "rendered": rendered},
                      elapsed_s=time.monotonic() - t0)


_DDG_RESULT = re.compile(
    r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>.*?'
    r'(?:<a[^>]+class="result__snippet"[^>]*>(.*?)</a>)?', re.S)


def _clean(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


def _unwrap_ddg(href: str) -> str:
    href = html.unescape(href)
    if href.startswith("//"):
        href = "https:" + href
    q = up.parse_qs(up.urlparse(href).query)
    return q.get("uddg", [href])[0]


def _region() -> tuple[str, str]:
    """(SearXNG language, DuckDuckGo kl) for the user's region (SEARCH_REGION, default
    en-IN). Live: "Who wrote Wings of Fire?" found only the US fantasy series — never
    A.P.J. Abdul Kalam's autobiography — with an unregioned search."""
    try:
        from ..config import get_settings
        reg = (get_settings().search_region or "").strip()
    except Exception:
        reg = ""
    if not reg or "-" not in reg:
        return "en", "wt-wt"
    lang, cc = reg.split("-", 1)
    return reg, f"{cc.lower()}-{lang.lower()}"


async def _ddg(client: httpx.AsyncClient, url: str, query: str, n: int) -> list[dict]:
    try:
        r = await client.post(url, data={"q": query, "kl": _region()[1]})
    except httpx.HTTPError:
        return []
    if r.status_code != 200:            # 202 = bot challenge (typical from data centres)
        return []
    out = []
    for href, title, snippet in _DDG_RESULT.findall(r.text):
        out.append({"title": _clean(title), "url": _unwrap_ddg(href), "snippet": _clean(snippet)})
        if len(out) >= n:
            break
    return out


async def _wikipedia(client: httpx.AsyncClient, api: str, query: str, n: int) -> list[dict]:
    """Encyclopedic fallback: Wikipedia's search API (bot-friendly, works from servers)."""
    try:
        r = await client.get(api, params={"action": "query", "list": "search", "srsearch": query,
                                          "srlimit": n, "format": "json", "utf8": 1})
        hits = r.json().get("query", {}).get("search", []) if r.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        return []
    return [{"title": h.get("title", ""),
             "url": "https://en.wikipedia.org/wiki/" + up.quote(h.get("title", "").replace(" ", "_")),
             "snippet": _clean(h.get("snippet", ""))} for h in hits[:n]]


async def _searxng(client: httpx.AsyncClient, base: str, query: str, n: int) -> list[dict]:
    """Self-hosted SearXNG (JSON API) — the server's own meta-search. Its engines can
    still be rate-limited from a data-centre IP, so an empty answer falls through."""
    try:
        r = await client.get(base.rstrip("/") + "/search",
                             params={"q": query, "format": "json", "safesearch": 1,
                                     "language": _region()[0]})
        data = r.json() if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return []
    out = []
    for x in data.get("results") or []:
        url = str(x.get("url") or "")
        if not url.startswith(("http://", "https://")):
            continue
        out.append({"title": _clean(str(x.get("title") or ""))[:200], "url": url,
                    "snippet": _clean(str(x.get("content") or ""))[:400]})
        if len(out) >= n:
            break
    return out


async def web_search(args: dict, *, search_url: str = "https://html.duckduckgo.com/html/",
                     wiki_api: str = WIKI_API, transport=None,
                     searxng_url: str | None = None) -> ToolResult:
    """SearXNG (if configured: SEARXNG_URL) first, then DuckDuckGo, then Wikipedia.
    DuckDuckGo alone blocks many data-centre IPs — every search failed on the Hetzner
    server — so the self-hosted SearXNG is the primary source there."""
    t0 = time.monotonic()
    query = str(args["query"]).strip()
    n = max(1, min(int(args.get("max_results") or 5), 10))
    if searxng_url is None:
        from ..config import get_settings
        searxng_url = get_settings().searxng_url
    async with httpx.AsyncClient(timeout=15, headers={"User-Agent": UA},
                                 transport=transport) as client:
        results, source = [], "web"
        if searxng_url:
            results = await _searxng(client, searxng_url, query, n)
        if not results:
            results = await _ddg(client, search_url, query, n)
        if not results:
            results, source = await _wikipedia(client, wiki_api, query, n), "wikipedia"
    if not results:
        return ToolResult(False, error="no results (web search unavailable from this server, "
                                       "and Wikipedia had no match)",
                          elapsed_s=time.monotonic() - t0)
    head = "" if source == "web" else "(web search unavailable; results from Wikipedia)\n"
    text = head + "\n".join(f"{i+1}. {x['title']} — {x['url']}\n   {x['snippet']}"
                             for i, x in enumerate(results))
    return ToolResult(True, text, results, elapsed_s=time.monotonic() - t0)


def builtin_specs(allow_private_fetch: bool = False) -> list[ToolSpec]:
    async def _fetch(args: dict) -> ToolResult:
        return await web_fetch(args, allow_private=allow_private_fetch)

    return [
        ToolSpec(
            name="web.search", source="builtin", read_only=True, idempotent=True,
            policy=ALLOW, risk=1, handler=web_search,
            description="Search the web. Returns the top results with title, URL and snippet.",
            input_schema={"type": "object", "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 300},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 10}},
                "required": ["query"], "additionalProperties": False}),
        ToolSpec(
            name="web.fetch", source="builtin", read_only=True, idempotent=True,
            policy=ALLOW, risk=1, handler=_fetch,
            description="Fetch a public web page and return its title and readable text.",
            input_schema={"type": "object", "properties": {
                "url": {"type": "string", "pattern": "^https?://"},
                "max_chars": {"type": "integer", "minimum": 200, "maximum": 20000}},
                "required": ["url"], "additionalProperties": False}),
    ]
