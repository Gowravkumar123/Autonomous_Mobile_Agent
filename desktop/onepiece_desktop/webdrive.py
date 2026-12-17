"""
Zoro's own browser, driven over Chrome's DevTools protocol (the browser-use / Playwright
approach) instead of Windows UI Automation + real mouse clicks.

Why: live, web tasks failed mechanically — Canva text could not be reached by clicking,
clicks were refused when the window was behind the user's apps ("isn't in front"), covered
windows stopped rendering, the user's mouse got taken over. Over DevTools the page is read
from its DOM (every interactive element, indexed) and elements are clicked/typed DIRECTLY:
no focus, no mouse, works while the user keeps using the PC.

- The user's installed Chrome, with Zoro's OWN profile (~/.onepiece/chrome): Chrome refuses
  DevTools on the main profile; the user signs in to their sites there once, and the logins
  persist. The window is visible (with Chrome's "controlled by automated software" bar).
- Flags keep pages rendering when the window is covered or minimized.
- JS dialogs ("Confirm booking?") are DISMISSED, never accepted; downloads are off.
- Runs on the UIA worker thread (Playwright's sync API is bound to one thread).
"""
from __future__ import annotations

import base64
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("onepiece.web")

ARGS = ["--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
        "--disable-background-timer-throttling", "--no-first-run",
        "--no-default-browser-check"]

# Walk the visible DOM; tag elements with data-agent-ref so actions can target them.
_SERIALIZE_JS = r"""
(maxEls) => {
  const INTERACTIVE = 'a[href],button,input,select,textarea,summary,[role=button],[role=link],'
    + '[role=tab],[role=menuitem],[role=checkbox],[role=radio],[role=option],[role=textbox],'
    + '[onclick],[contenteditable=""],[contenteditable=true],label[for],[tabindex]:not([tabindex="-1"])';
  const NONCLICK_INPUT = ['text','search','email','tel','url','password','number','date','time'];
  document.querySelectorAll('[data-agent-ref]').forEach(e => e.removeAttribute('data-agent-ref'));
  const vis = (el) => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && s.visibility !== 'hidden' && s.display !== 'none'
      && parseFloat(s.opacity || '1') > 0.05 && r.bottom > 0 && r.top < innerHeight * 2.5
      && r.right > 0 && r.left < innerWidth;
  };
  const out = []; let next = 0;
  const dialogs = [...document.querySelectorAll('[role=dialog],[role=alertdialog],dialog[open]')]
    .filter(vis);
  const roots = dialogs.length ? dialogs.concat([document.body]) : [document.body];
  const seen = new Set();
  const walk = (node, depth, parentRef, inInteractive) => {
    for (const el of node.children) {
      if (out.length >= maxEls) return;
      if (seen.has(el)) continue;
      if (['SCRIPT','STYLE','NOSCRIPT','TEMPLATE','svg'].includes(el.tagName)) continue;
      if (!vis(el)) continue;
      seen.add(el);
      const tag = el.tagName.toLowerCase();
      const interactive = el.matches(INTERACTIVE);
      const own = [...el.childNodes].filter(n => n.nodeType === 3)
                    .map(n => n.textContent).join(' ').replace(/\s+/g, ' ').trim();
      let myRef = parentRef;
      const label = el.getAttribute('aria-label') || el.getAttribute('placeholder')
                    || el.getAttribute('title') || el.getAttribute('alt') || '';
      if (interactive || (!inInteractive && (own || label) && (own || label).length < 200)) {
        myRef = next++;
        el.setAttribute('data-agent-ref', String(myRef));
        const r = el.getBoundingClientRect();
        const type = (el.getAttribute('type') || '').toLowerCase();
        const editable = (tag === 'input' && (NONCLICK_INPUT.includes(type) || type === ''))
                         || tag === 'textarea' || el.isContentEditable
                         || el.getAttribute('role') === 'textbox';
        let text = interactive ? (el.innerText || el.value || '') : own;
        const dlg = el.closest('[role=dialog],[role=alertdialog],dialog[open]');
        out.push({
          ref: myRef, depth, parent: parentRef,
          role: el.getAttribute('role') || (type ? `${tag}:${type}` : tag),
          text: String(text).replace(/\s+/g, ' ').trim().slice(0, 120),
          desc: ((dlg ? 'IN OPEN DIALOG: ' : '') + label).slice(0, 120),
          resource_id: el.id || el.getAttribute('name') || '',
          clickable: interactive && !editable,
          editable,
          scrollable: false,
          checked: (type === 'checkbox' || type === 'radio') ? !!el.checked
                   : (el.getAttribute('aria-checked') === 'true' ? true : null),
          enabled: !el.disabled && el.getAttribute('aria-disabled') !== 'true',
          bounds: [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)],
        });
      }
      walk(el, depth + 1, myRef, inInteractive || interactive);
    }
  };
  for (const root of roots) if (root) walk(root, 0, -1, false);
  const ae = document.activeElement;
  const focused = ae && ae.getAttribute ? ae.getAttribute('data-agent-ref') : null;
  return { title: document.title, url: location.href, elements: out, focused,
           w: innerWidth, h: innerHeight };
}
"""


def chrome_exe(apps: dict) -> str:
    """The installed Chrome binary (from Zoro's app list, else the usual places)."""
    cmd = (apps or {}).get("chrome", "")
    m = re.match(r'^"([^"]+chrome\.exe)"', cmd)
    if m and Path(m.group(1)).is_file():
        return m.group(1)
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                 os.environ.get("LOCALAPPDATA", "")):
        p = Path(base) / r"Google\Chrome\Application\chrome.exe"
        if base and p.is_file():
            return str(p)
    return ""


class ZoroBrowser:
    def __init__(self, home: Path, apps: dict, max_elements: int = 220,
                 own_desktop: bool = False):
        self.profile = home / "chrome"
        self.apps = apps
        self.max_elements = max_elements
        self._pw = self._ctx = self.page = None
        self._meta: dict[int, dict] = {}
        # Work on Zoro's own virtual desktop: everything here is DevTools (no real mouse or
        # keyboard), so the window keeps working there while the user has their screen.
        self.own_desktop = own_desktop
        self.vdesk = None
        self._placed = False

    # ------------------------------------------------------------------ lifecycle
    @property
    def alive(self) -> bool:
        try:
            return self._ctx is not None and bool(self._ctx.pages)
        except Exception:
            return False

    def start(self) -> None:
        if self.alive:
            return
        self.close()
        from playwright.sync_api import sync_playwright
        exe = chrome_exe(self.apps)
        if not exe:
            raise RuntimeError("Google Chrome is not installed")
        self.profile.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        self._ctx = self._pw.chromium.launch_persistent_context(
            str(self.profile), executable_path=exe, headless=False, no_viewport=True,
            accept_downloads=False, args=ARGS)
        self._ctx.on("page", self._on_new_page)
        for p in self._ctx.pages:
            self._wire(p)
        self.page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        self._placed = False
        self._keep_away()

    # ------------------------------------------------------------------ own desktop
    def _desk(self):
        if self.vdesk is None:
            from .vdesk import ZoroDesktop
            self.vdesk = ZoroDesktop()
        return self.vdesk if self.vdesk.available() else None

    def _windows(self) -> list[int]:
        from .vdesk import browser_pids, top_windows
        return top_windows(browser_pids(os.getpid()))

    def _keep_away(self) -> None:
        """Keep Zoro's Chrome windows (popups included) on Zoro's desktop."""
        if not self.own_desktop or self._ctx is None:
            return
        try:
            d = self._desk()
            if d is None:
                return
            for h in self._windows():
                d.move(h)
            if not self._placed:
                # A normal, on-screen size there (it may have been minimized or off-screen).
                self._placed = True
                cdp = self._ctx.new_cdp_session(self._current())
                win = cdp.send("Browser.getWindowForTarget")
                cdp.send("Browser.setWindowBounds", {"windowId": win["windowId"],
                                                     "bounds": {"windowState": "normal"}})
                cdp.send("Browser.setWindowBounds", {"windowId": win["windowId"], "bounds": {
                    "left": 40, "top": 30, "width": 1280, "height": 860}})
                cdp.detach()
        except Exception as e:
            log.info("own desktop: %s", e)

    def set_own_desktop(self, on: bool) -> None:
        """Turn it on/off now; off brings Zoro's Chrome back to the user's screen."""
        self.own_desktop = on
        if on:
            self._placed = False
            self._keep_away()
            return
        d = self._desk() if self.vdesk is not None else None
        if d is None or self._ctx is None:
            return
        try:
            d.bring_here(self._windows())
        except Exception as e:
            log.info("own desktop off: %s", e)

    def show_desktop(self, show: bool) -> dict:
        """Let the user watch: switch the screen to Zoro's desktop, or back to theirs."""
        d = self._desk()
        if d is None:
            return {"ok": False, "error": (self.vdesk.error if self.vdesk else "") or
                    "virtual desktops are not available on this Windows version"}
        if show:
            self._keep_away()
            d.show()
        else:
            d.back()
        return {"ok": True, "watching": d.watching()}

    def close(self) -> None:
        if self.vdesk is not None and self.vdesk.available():
            try:
                self.vdesk.back()                 # never leave the user on an empty desktop
            except Exception:
                pass
        for obj, how in ((self._ctx, "close"), (self._pw, "stop")):
            try:
                if obj is not None:
                    getattr(obj, how)()
            except Exception:
                pass
        self._ctx = self._pw = self.page = None

    def _wire(self, page) -> None:
        if getattr(page, "_zoro_wired", False):
            return
        page._zoro_wired = True
        page.on("dialog", lambda d: _safe(d.dismiss))     # never accept "Confirm …?"

    def _on_new_page(self, page) -> None:
        self._wire(page)
        self.page = page                                   # follow target=_blank / popups

    def _current(self):
        pages = [p for p in (self._ctx.pages if self._ctx else []) if not p.is_closed()]
        if self.page is None or self.page.is_closed():
            self.page = pages[-1] if pages else (self._ctx.new_page() if self._ctx else None)
        return self.page

    def _unminimize(self) -> None:
        """A minimized window has no size: nothing on the page is 'visible' to click or type.
        Restore Zoro's OWN window via DevTools (it doesn't take keyboard focus)."""
        try:
            page = self._current()
            cdp = self._ctx.new_cdp_session(page)
            win = cdp.send("Browser.getWindowForTarget")
            if (win.get("bounds") or {}).get("windowState") == "minimized":
                cdp.send("Browser.setWindowBounds", {"windowId": win["windowId"],
                                                     "bounds": {"windowState": "normal"}})
                time.sleep(0.4)
            cdp.detach()
        except Exception as e:
            log.debug("unminimize: %s", e)

    def _settle(self) -> None:
        page = self._current()
        try:
            page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Exception:
            pass
        # freefall's settle check: wait for the DOM to go quiet (no mutations for 250 ms,
        # max 1.5 s) instead of a fixed pause — SPAs render after domcontentloaded.
        try:
            page.evaluate(_QUIET_JS)
        except Exception:
            time.sleep(0.5)

    # ------------------------------------------------------------------ observe
    def observe(self) -> dict:
        self.start()
        self._unminimize()
        page = self._current()
        self._settle()
        try:
            dom = page.evaluate(_SERIALIZE_JS, self.max_elements)
        except Exception as e:                             # navigating mid-evaluate
            log.debug("serialize retry: %s", e)
            time.sleep(0.8)
            dom = page.evaluate(_SERIALIZE_JS, self.max_elements)
        els = dom.get("elements") or []
        focused = dom.get("focused")
        self._meta = {}
        for e in els:
            if focused is not None and str(e["ref"]) == str(focused):
                e["desc"] = ("focused " + e.get("desc", "")).strip()[:120]
            self._meta[e["ref"]] = {"role": e["role"], "label": e.get("text") or e.get("desc", ""),
                                    "password": e["role"] == "input:password", "web": True}
        try:
            # Password fields are blacked out before the picture leaves the PC.
            shot = base64.b64encode(page.screenshot(
                type="jpeg", quality=55, mask=[page.locator("input[type=password]")],
                mask_color="#000000")).decode()
        except Exception:
            shot = None
        return {"app_package": "chrome.exe",
                "activity": f"{dom.get('title', '')} - Zoro Chrome | {dom.get('url', '')}"[:300],
                "elements": els, "screenshot_b64": shot, "is_keyboard_open": False}

    # ------------------------------------------------------------------ act
    def open(self, target: str) -> dict:
        self.start()
        page = self._current()
        url = target if re.match(r"^https?://", target or "") else "about:blank"
        try:
            if url != "about:blank":
                page.goto(url, wait_until="domcontentloaded", timeout=25000)
            page.bring_to_front()
        except Exception as e:
            return {"ok": False, "error": f"couldn't open {url}: {str(e)[:120]}"}
        self._settle()
        self._keep_away()
        return {"ok": True}

    def act(self, a: dict) -> dict:
        self.start()
        self._unminimize()
        page = self._current()
        t, ref = a.get("type"), a.get("ref")
        loc = page.locator(f'[data-agent-ref="{ref}"]').first if ref is not None else None
        meta = self._meta.get(ref, {}) if ref is not None else {}
        if loc is not None and t in ("tap", "double_tap", "type", "enter"):
            stale = self._stale(loc, meta, ref, names=t in ("tap", "double_tap"))
            if stale:
                return {"ok": False, "error": stale}
        try:
            if t == "tap" and loc is not None:
                loc.click(timeout=8000)
            elif t == "double_tap" and loc is not None:
                loc.dblclick(timeout=8000)
            elif t in ("tap_xy", "double_tap") and a.get("x") is not None:
                vp = page.evaluate("() => [innerWidth, innerHeight]")
                x, y = float(a["x"]) * vp[0], float(a["y"]) * vp[1]
                (page.mouse.dblclick if t == "double_tap" else page.mouse.click)(x, y)
            elif t == "type":
                text = a.get("text") or ""
                if meta.get("password"):
                    return {"ok": False, "error": "refused: the user must type secrets themselves"}
                if loc is not None:
                    try:
                        loc.fill(text, timeout=6000)          # replaces the field's content
                    except Exception:
                        loc.click(timeout=6000)
                        page.keyboard.press("Control+A")
                        page.keyboard.insert_text(text)
                else:
                    page.keyboard.insert_text(text)          # into the focused element
                have = _field_value(loc if loc is not None else page.locator(":focus").first)
                if not _typed_ok(text, have):
                    self._settle()
                    return {"ok": False, "error": "typed text didn't stick: the field now shows "
                            f"{(have or '')[:60]!r}. Observe, then fix it (don't type again "
                            "blindly — that can add the text twice)"}
            elif t == "enter":
                (loc.press("Enter", timeout=6000) if loc is not None
                 else page.keyboard.press("Enter"))
            elif t in ("scroll", "swipe"):
                vh = page.evaluate("() => innerHeight")
                page.mouse.wheel(0, vh * 0.8 * (-1 if a.get("direction") == "up" else 1))
            elif t == "back":
                page.go_back(timeout=15000)
            elif t == "wait":
                time.sleep(min(float(a.get("seconds") or 1.5), 10))
            elif t == "open_app":
                return self.open(a.get("text") or "")
            else:
                return {"ok": False, "error": f"unsupported in the browser: {t}"}
        except Exception as e:
            return {"ok": False, "error": f"{t} failed: {str(e).splitlines()[0][:160]}"}
        self._settle()
        self._keep_away()                          # a click may have opened a popup window
        return {"ok": True}

    @staticmethod
    def _stale(loc, meta: dict, ref, names: bool = True) -> str:
        """freefall's stale-target check: is #ref still the element the model chose?"""
        try:
            if loc.count() == 0:
                return f"stale_target: #{ref} is no longer on the page — observe again"
            if names and meta.get("label"):
                now = loc.evaluate(_LABEL_JS) or ""
                if _squash(now) and _squash(meta["label"]) not in _squash(now) \
                        and _squash(now) not in _squash(meta["label"]):
                    return (f"stale_target: #{ref} now reads {now[:40]!r}, not "
                            f"{meta['label'][:40]!r} — the page changed; observe again")
        except Exception:
            return ""                    # can't tell: let the action itself report
        return ""

    def close_tabs(self) -> int:
        """Close every tab in Zoro's browser (leaves one empty tab, so the window stays)."""
        if not self.alive:
            return 0
        pages = [p for p in self._ctx.pages if not p.is_closed()]
        keep = pages[0]
        for p in pages[1:]:
            _safe(p.close)
        _safe(lambda: keep.goto("about:blank"))
        self.page = keep
        return len(pages)

    def title(self) -> str:
        try:
            return self._current().title()[:120]
        except Exception:
            return ""


_QUIET_JS = """() => new Promise(done => {
  let last = performance.now();
  const start = last;
  const mo = new MutationObserver(() => { last = performance.now(); });
  mo.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
  const tick = () => {
    const now = performance.now();
    if (now - last >= 250 || now - start >= 1500) { mo.disconnect(); done(true); }
    else setTimeout(tick, 50);
  };
  setTimeout(tick, 100);
})"""

_LABEL_JS = """el => (el.innerText || el.value || el.getAttribute('aria-label') ||
  el.getAttribute('title') || el.getAttribute('placeholder') || el.getAttribute('alt') || '').trim()"""


def _squash(s: str) -> str:
    return re.sub(r"[\W_]+", "", s or "").lower()


def _typed_ok(want: str, have: str | None) -> bool:
    if have is None:
        return True
    w = _squash(want)
    return not w or w in _squash(have)


def _field_value(loc) -> str | None:
    try:
        return loc.evaluate("el => ('value' in el && el.tagName !== 'BUTTON') ? el.value "
                            ": (el.isContentEditable ? el.innerText : null)", timeout=2000)
    except Exception:
        return None


def _safe(fn) -> Any:
    try:
        return fn()
    except Exception:
        return None
