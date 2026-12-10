"""Read a page whose text is drawn by JavaScript (a plain fetch got only the title).

One headless Chromium on the server renders the page once and the same text extraction
as web.fetch reads it. Boundaries:
  * honest: identifies itself as Zoro's reader - no stealth, fingerprint or CAPTCHA tricks.
    A bot-check / "access denied" page is reported as blocked and Zoro moves on.
  * every request the page makes (its scripts' fetch/XHR, frames, redirects) must go to a
    public http(s) address, re-checked per host - a page can't reach the server's own
    network. WebSockets / service workers are refused; images, media and fonts aren't
    loaded.
  * bounded: 2 renders at a time, ~20 s each, the context is thrown away after every page.
"""
from __future__ import annotations

import asyncio
import logging
import re
import urllib.parse as up

from .base import ToolError

log = logging.getLogger("agent.tools.render")

UA = ("Mozilla/5.0 (compatible; OnePieceAgent/0.4; self-hosted personal assistant) "
      "HeadlessChrome")
_SKIP_TYPES = {"image", "media", "font"}
_CHALLENGE = re.compile(
    r"just a moment|attention required|access denied|verify you are (?:a )?human|"
    r"are you a robot|captcha|checking your browser|request blocked|pardon our interruption|"
    r"enable javascript and cookies", re.I)

_lock = asyncio.Lock()
_sem = asyncio.Semaphore(2)
_pw = None
_browser = None


async def _get_browser():
    global _pw, _browser
    async with _lock:
        if _browser is not None and _browser.is_connected():
            return _browser
        from playwright.async_api import async_playwright
        if _pw is None:
            _pw = await async_playwright().start()
        _browser = await _pw.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
        return _browser


async def close() -> None:
    global _pw, _browser
    for obj in (_browser,):
        try:
            if obj is not None:
                await obj.close()
        except Exception:
            pass
    try:
        if _pw is not None:
            await _pw.stop()
    except Exception:
        pass
    _pw = _browser = None


async def render_html(url: str, *, allow_private: bool = False,
                      timeout_s: float = 20.0) -> tuple[str, str]:
    """Render `url`; returns (final_url, html). Raises ToolError when it can't."""
    from .builtins import _assert_public
    await _assert_public(url, allow_private)
    checked: dict[str, bool] = {}

    async def public(u: str) -> bool:
        p = up.urlparse(u)
        if p.scheme not in ("http", "https") or not p.hostname:
            return p.scheme in ("data", "blob", "about")
        key = f"{p.hostname}:{p.port or ''}"
        if key not in checked:
            try:
                await _assert_public(u, allow_private)
                checked[key] = True
            except ToolError:
                checked[key] = False
        return checked[key]

    async def guard(route, request) -> None:
        if request.resource_type in _SKIP_TYPES or not await public(request.url):
            await route.abort("blockedbyclient")
        else:
            await route.continue_()

    async with _sem:
        try:
            browser = await _get_browser()
        except Exception as e:                           # noqa: BLE001  (not installed …)
            log.warning("render: no browser (%s)", e)
            raise ToolError("the page is loaded by script and the page renderer isn't "
                            "available — use a different source")
        ctx = await browser.new_context(user_agent=UA, java_script_enabled=True,
                                        accept_downloads=False, service_workers="block",
                                        locale="en-IN", viewport={"width": 1280, "height": 900})
        try:
            await ctx.route("**/*", guard)
            try:
                await ctx.route_web_socket(re.compile(".*"), lambda ws: ws.close())
            except Exception:                            # older Playwright
                await ctx.add_init_script("try{delete window.WebSocket}catch(e){}")
            page = await ctx.new_page()
            page.on("dialog", lambda d: asyncio.ensure_future(d.dismiss()))
            try:
                resp = await page.goto(url, wait_until="domcontentloaded",
                                       timeout=int(timeout_s * 1000 * 0.6))
            except Exception as e:                       # noqa: BLE001
                raise ToolError(f"the page didn't load ({type(e).__name__}) — use a "
                                f"different source")
            if resp is not None and resp.status >= 400:
                raise ToolError(f"HTTP {resp.status} from {url} — use a different source")
            try:
                await page.wait_for_load_state("networkidle", timeout=int(timeout_s * 1000 * 0.3))
            except Exception:
                pass                                     # busy pages: read what's there
            if not await public(page.url):
                raise ToolError("the page redirected to a non-public address")
            html = await page.content()
            title = await page.title()
            if _CHALLENGE.search(title or ""):
                raise ToolError("the site blocks automated readers (bot check) — use a "
                                "different source")
            return page.url, html
        finally:
            await ctx.close()
