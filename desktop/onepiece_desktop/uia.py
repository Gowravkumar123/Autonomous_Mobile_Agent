"""
Windows adapter: UI Automation tree -> the platform's UiElement shape, and actions back.

Design choices:
- Actions go through UIA *patterns* (Invoke / Value / Toggle / SelectionItem / Scroll /
  ExpandCollapse) by default. They work on minimized or background windows and never move
  the user's real mouse or keyboard, so the agent can work while the user does too.
  `input_mode="mouse"` additionally allows real clicks/keystrokes (focuses the window).
- Enter is delivered as posted key messages to the control's own window handle — again no
  focus change.
- Screenshots use PrintWindow on the TARGET window only: other windows on top of it (or
  the rest of the desktop) are never captured.
- All COM calls run on ONE dedicated thread (UIA objects are apartment-bound).
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import io
import logging
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .safety import Safety

log = logging.getLogger("onepiece.desktop")

# PRIVATE DLL instances: argtypes/restype set below must not leak into other libraries
# (uiautomation shares ctypes.windll.user32 — a global GetAncestor prototype broke it).
user32 = ctypes.WinDLL("user32", use_last_error=True)

SW_SHOWNOACTIVATE = 4
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010


def _real_page(url: str) -> bool:
    """A loaded web page (not a blank/new tab, which is legitimately empty)."""
    u = (url or "").strip().lower()
    return bool(u) and not u.startswith(("about:", "chrome://", "edge://", "chrome-search:"))


def _topmost(h: int) -> bool:
    """Always-on-top windows (taskbar, overlays): nothing can go above them anyway."""
    return bool(user32.GetWindowLongW(h, -20) & 0x8)        # GWL_EXSTYLE & WS_EX_TOPMOST


def _cloaked(h: int) -> bool:
    """'Visible' but not drawn (suspended UWP apps, other virtual desktops)."""
    try:
        v = ctypes.c_int(0)
        ctypes.windll.dwmapi.DwmGetWindowAttribute(h, 14, ctypes.byref(v), 4)  # DWMWA_CLOAKED
        return bool(v.value)
    except Exception:
        return False


def _covered(hwnd: int) -> bool:
    """Is any visible window above `hwnd` overlapping it (or is it minimized)?"""
    if user32.IsIconic(hwnd):
        return True
    r = wt.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return False
    h = user32.GetWindow(hwnd, 3)                   # GW_HWNDPREV: next window ABOVE
    seen = 0
    while h and seen < 200:
        seen += 1
        if (user32.IsWindowVisible(h) and not user32.IsIconic(h) and not _topmost(h)
                and not _cloaked(h)):
            o = wt.RECT()
            if user32.GetWindowRect(h, ctypes.byref(o)):
                w = min(r.right, o.right) - max(r.left, o.left)
                ht = min(r.bottom, o.bottom) - max(r.top, o.top)
                if w > 50 and ht > 50:
                    return True
        h = user32.GetWindow(h, 3)
    return False


def _uncover(hwnd: int) -> bool:
    """Bring a covered window to the top WITHOUT activating it (keyboard focus stays with
    the user). Chrome stops rendering fully covered windows. True if it was covered."""
    if not hwnd or not _covered(hwnd):
        return False
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
    except Exception as e:                           # never break observe over this
        log.info("uncover failed: %s", e)
        return False
    return True
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WM_KEYDOWN, WM_KEYUP, WM_CHAR, VK_RETURN = 0x0100, 0x0101, 0x0102, 0x0D
VK_DELETE = 0x2E


UIA_ARIA_ROLE = 30101          # UIA_AriaRolePropertyId
TREESCOPE_DESCENDANTS = 4


def _open_dialogs(doc, limit: int = 2) -> list:
    """Visible role=dialog/alertdialog nodes in a web page — one native FindAll (fast),
    not a Python tree walk."""
    import uiautomation as auto
    try:
        from uiautomation import uiautomation as _core
        uia = _core._AutomationClient.instance().IUIAutomation
        cond = uia.CreateOrCondition(uia.CreatePropertyCondition(UIA_ARIA_ROLE, "dialog"),
                                     uia.CreatePropertyCondition(UIA_ARIA_ROLE, "alertdialog"))
        arr = doc.Element.FindAll(TREESCOPE_DESCENDANTS, cond)
        out = []
        for i in range(arr.Length if arr else 0):
            c = auto.Control.CreateControlFromElement(arr.GetElement(i))
            try:
                r = c.BoundingRectangle
                if c is not None and r.width() > 0 and r.height() > 0 and not c.IsOffscreen:
                    out.append(c)
            except Exception:
                continue
        return out[-limit:]          # the most recently added are on top
    except Exception as e:
        log.debug("dialog search failed: %s", e)
        return []


def _doc_text(c) -> str | None:
    """The whole text of a document / multi-line field (None if it can't be read)."""
    try:
        vp = _pattern(c, "ValuePattern")
        if vp is not None:
            return vp.Value or ""
        tp = _pattern(c, "TextPattern")
        if tp is not None:
            return tp.DocumentRange.GetText(-1) or ""
    except Exception:
        pass
    return None


def _norm(s: str) -> str:
    return (s or "").replace("\r", "").strip()


def _is_document(c, role: str) -> bool:
    """A document the user may have written in (Notepad, WordPad...): a Document, or a
    native edit that already holds several lines. Typing replaces ALL of its text."""
    if role == "Document":
        return True
    if role == "Edit":
        text = _doc_text(c) or ""
        return "\n" in text or "\r" in text
    return False


def _is_password(c) -> bool:
    try:
        return bool(c.IsPassword)
    except Exception:
        return False


def _is_address_bar(meta: dict) -> bool:
    """The browser's own URL box (Chrome 'Address and search bar', Edge 'Search or enter...')."""
    label = (meta.get("label") or "").lower()
    return (not meta.get("web") and meta.get("role") == "Edit"
            and ("address" in label or label.startswith("search or enter")))

# 64-bit handles: without explicit types ctypes truncates them to C int.
_H = ctypes.c_void_p
for _fn, _res, _args in (
        (user32.GetWindowDC, _H, [_H]), (user32.ReleaseDC, ctypes.c_int, [_H, _H]),
        (user32.WindowFromPoint, _H, [wt.POINT]), (user32.GetAncestor, _H, [_H, wt.UINT]),
        (user32.GetForegroundWindow, _H, []),
        (user32.PrintWindow, wt.BOOL, [_H, _H, wt.UINT]),
        (user32.PostMessageW, wt.BOOL, [_H, wt.UINT, wt.WPARAM, wt.LPARAM]),
        (gdi32.CreateCompatibleDC, _H, [_H]),
        (gdi32.CreateCompatibleBitmap, _H, [_H, ctypes.c_int, ctypes.c_int]),
        (gdi32.SelectObject, _H, [_H, _H]), (gdi32.DeleteObject, wt.BOOL, [_H]),
        (gdi32.DeleteDC, wt.BOOL, [_H]),
        (gdi32.GetDIBits, ctypes.c_int, [_H, _H, wt.UINT, wt.UINT, ctypes.c_void_p,
                                         ctypes.c_void_p, wt.UINT]),
        (kernel32.OpenProcess, _H, [wt.DWORD, wt.BOOL, wt.DWORD]),
        (kernel32.CloseHandle, wt.BOOL, [_H]),
        (kernel32.QueryFullProcessImageNameW, wt.BOOL, [_H, wt.DWORD, wt.LPWSTR,
                                                        ctypes.POINTER(wt.DWORD)])):
    _fn.restype, _fn.argtypes = _res, _args

CLICKABLE = {"Button", "CheckBox", "RadioButton", "Hyperlink", "MenuItem", "ListItem",
             "TabItem", "ComboBox", "TreeItem", "SplitButton", "DataItem", "MenuBarItem"}
EDITABLE = {"Edit", "Document"}
SKIP_SUBTREE = {"TitleBar", "ScrollBar", "Thumb"}
BROWSERS = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe"}
# Browser controls worth keeping above the page (everything else in the toolbar is noise).
BROWSER_KEEP = ("address and search bar", "back", "forward", "reload", "search or enter")
CONTAINERS = {"Pane", "Group", "Custom", "Window", "ToolBar", "MenuBar", "StatusBar", "List",
              "Tree", "Table", "DataGrid", "Tab", "Header", "Menu"}


def exe_of_pid(pid: int) -> str:
    h = kernel32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value.replace("/", "\\").rsplit("\\", 1)[-1].lower()
        return ""
    finally:
        kernel32.CloseHandle(h)


def capture_window(hwnd: int, max_width: int = 1024, quality: int = 55,
                   mask: list | None = None) -> str | None:
    """JPEG (base64) of ONE window's own content via PrintWindow; None if minimized/hidden.
    `mask`: screen rects [l, t, r, b] painted black first (password fields)."""
    if not hwnd or user32.IsIconic(hwnd) or not user32.IsWindowVisible(hwnd):
        return None
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    if w <= 0 or h <= 0 or w * h > 16_000_000:
        return None
    from PIL import Image
    hdc = user32.GetWindowDC(hwnd)
    mdc = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    old = gdi32.SelectObject(mdc, bmp)
    try:
        if not user32.PrintWindow(hwnd, mdc, 2):         # PW_RENDERFULLCONTENT
            return None

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD),
                        ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                        ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
                        ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]
        bi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        buf = ctypes.create_string_buffer(w * h * 4)
        if not gdi32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0):
            return None
        img = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1)
    finally:
        gdi32.SelectObject(mdc, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mdc)
        user32.ReleaseDC(hwnd, hdc)
    if mask:
        img = black_out(img, mask, r.left, r.top)
    if img.width > max_width:
        img = img.resize((max_width, round(img.height * max_width / img.width)))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=quality)
    return base64.b64encode(out.getvalue()).decode()


def black_out(img, rects: list, ox: int = 0, oy: int = 0):
    """Paint screen rects (offset by the window origin ox, oy) solid black on a copy."""
    from PIL import ImageDraw
    img = img.copy()
    d = ImageDraw.Draw(img)
    for b in rects:
        try:
            l, t, r_, bt = (int(v) for v in b)
        except (TypeError, ValueError):
            continue
        if r_ > l and bt > t:
            d.rectangle([l - ox - 2, t - oy - 2, r_ - ox + 2, bt - oy + 2], fill="black")
    return img


def stale_reason(c, meta: dict, ref, names: bool = True) -> str:
    """freefall's stale-target check: re-read the element right before acting. '' when it is
    still the element the model chose; else why not (gone, renamed, replaced, hidden)."""
    if not meta or "name" not in meta:
        return ""                     # page/dialog/focus pseudo-elements: nothing recorded
    try:
        role = (c.ControlTypeName or "").removesuffix("Control")
        name = (c.Name or "").strip()
        r = c.BoundingRectangle
    except Exception:
        return f"stale_target: #{ref} is no longer on screen — observe again"
    if role != meta.get("role"):
        return f"stale_target: #{ref} changed (now a {role}) — the screen moved; observe again"
    if names and _norm(name) != _norm(meta.get("name", "")):
        return (f"stale_target: #{ref} now reads {name[:40]!r}, not {meta.get('name', '')[:40]!r} "
                "— the screen changed; observe again")
    if r.width() <= 0 or r.height() <= 0:
        return f"stale_target: #{ref} is no longer visible — observe again"
    return ""


def wait_settled(frame, first: float = 0.15, step: float = 0.15, limit: float = 1.5,
                 sleep=time.sleep, clock=time.monotonic) -> bool:
    """Poll `frame()` until two consecutive frames match (True) or `limit` s pass (False).
    A frame of None (window hidden) falls back to a short fixed pause."""
    start = clock()
    sleep(first)
    prev = frame()
    if prev is None:
        sleep(0.15)
        return False
    while clock() - start < limit:
        sleep(step)
        cur = frame()
        if cur == prev:
            return True
        prev = cur
    return False


def typed_ok(want: str, have: str | None) -> bool:
    """Did the field end up holding what was typed? Lenient about formatting (1,000 vs
    1000, spaces, case); None = unreadable, which counts as ok (nothing to compare)."""
    if have is None:
        return True
    squash = lambda s: re.sub(r"[\W_]+", "", s or "").lower()       # noqa: E731
    w = squash(want)
    return not w or w in squash(have)


class WindowsDesktop:
    """observe()/act() over one target top-level window, behind the local Safety checks."""

    def __init__(self, safety: Safety, *, title_re: str = "", input_mode: str = "patterns",
                 apps: dict[str, str] | None = None, max_elements: int = 150,
                 max_depth: int = 14, screenshots: bool = True, overview: bool = False,
                 own_exes: tuple[str, ...] = ()):
        self.safety = safety
        # overview=True (desktop app mode): with no target chosen, observe lists the open
        # APPS instead of reading whatever is in the foreground, so nothing is read before
        # the user has allowed that app.
        self.overview = overview
        # The Zoro app's own processes: never observed or driven.
        self.own_exes = {e.lower() for e in own_exes}
        self.title_re = re.compile(title_re, re.I) if title_re else None
        self.input_mode = input_mode
        self.apps = {k.lower(): v for k, v in (apps or {}).items()}
        self.max_elements = max_elements
        self.max_depth = max_depth
        self.screenshots = screenshots
        self.target_hwnd = 0
        self._launched: dict[str, int] = {}     # app key -> window this companion opened
        self._wrote: set[str] = set()           # text Zoro typed (it may replace only that)
        # Zoro's own browser over DevTools (webdrive.ZoroBrowser), set by the engine. While
        # `web_active`, observe/act go to it instead of UI Automation + the real mouse.
        self.web = None
        self.web_active = False
        self._refs: dict[int, Any] = {}
        self._meta: dict[int, dict] = {}
        self._pool = ThreadPoolExecutor(1, thread_name_prefix="uia", initializer=self._init_com)

    @staticmethod
    def _init_com() -> None:
        import uiautomation as auto
        auto.InitializeUIAutomationInCurrentThread()

    # ---- thread hop --------------------------------------------------------
    async def run(self, fn, *args):
        import asyncio
        return await asyncio.get_running_loop().run_in_executor(self._pool, fn, *args)

    def close(self) -> None:
        if self.web is not None:                 # Playwright's sync API: its own thread
            try:
                self._pool.submit(self.web.close).result(timeout=10)
            except Exception:
                pass
        self._pool.shutdown(wait=False, cancel_futures=True)

    # ---- window targeting --------------------------------------------------
    def _windows(self) -> list:
        import uiautomation as auto
        return [w for w in auto.GetRootControl().GetChildren()
                if w.NativeWindowHandle and user32.IsWindowVisible(w.NativeWindowHandle)]

    def _target(self):
        import uiautomation as auto
        if self.target_hwnd and user32.IsWindow(self.target_hwnd):
            return auto.ControlFromHandle(self.target_hwnd)
        if self.title_re is not None:
            for w in self._windows():
                if self.title_re.search(w.Name or ""):
                    self.target_hwnd = w.NativeWindowHandle
                    return w
            return None
        if self.overview:
            return None
        fg = auto.GetForegroundControl()
        top = fg.GetTopLevelControl() if fg else None
        if top is not None and exe_of_pid(top.ProcessId) in self.own_exes:
            return None
        return top

    # ---- what would an action touch? (for per-app permission prompts) ---------
    def target_app(self) -> tuple[str, str]:
        """(exe, window title) of the window the next observe/act would use."""
        if self.web_active and self.web is not None:
            return "chrome.exe", self.web.title()
        win = self._target()
        if win is None:
            return "", ""
        return window_exe(win), (win.Name or "")[:120]

    def _browser_key(self) -> str | None:
        return next((k for k in ("chrome", "edge") if k in self.apps), None)

    def app_for_open(self, name: str) -> str:
        """The exe an open_app(name) would end up in ("" if unknown)."""
        q = name.strip().lower()
        if _web_url(name):                       # a URL opens in the browser
            q = self._browser_key() or q
        key = self._app_key(q)
        if key is not None:
            hw = self._launched.get(key)
            if hw and user32.IsWindow(hw):
                return hwnd_exe(hw)
            cmd = self.apps[key]
            first = cmd.strip()
            exe = first[1:first.index('"', 1)] if first.startswith('"') else first.split()[0]
            exe = exe.replace("/", "\\").rsplit("\\", 1)[-1].lower()
            exe = exe if exe.endswith(".exe") else exe + ".exe"
            # A launcher stub starts a different program whose window Zoro then works in
            # (live: permission was asked for calc.exe, the window was calculatorapp.exe
            # and got refused). Ask for the program the user will actually see.
            return LAUNCHER_STUBS.get(exe, exe)
        for w in self._windows():
            if len(q) >= 4 and q in (w.Name or "").lower():
                exe = window_exe(w)
                if exe not in self.own_exes:
                    return exe
        return ""

    def _overview(self) -> dict:
        """Which apps are open — titles only for apps the user already allowed."""
        seen: dict[str, list[str]] = {}
        for w in self._windows():
            exe = window_exe(w)
            if not exe or exe in self.own_exes:
                continue
            titles = seen.setdefault(exe, [])
            if self.safety.process_allowed(exe) and w.Name:
                titles.append(w.Name[:80])
        els = [{"ref": 0, "role": "Text",
                "text": "No app is selected. Use open_app with an app name (e.g. 'chrome', "
                        "'notepad') or the exact title of a window listed below. The user is "
                        "asked to allow each app the first time."}]
        for i, (exe, titles) in enumerate(sorted(seen.items()), start=1):
            els.append({"ref": i, "role": "App", "text": exe,
                        "desc": ("windows: " + " | ".join(titles[:4])) if titles
                        else "(not allowed yet: content hidden)"})
        return {"app_package": "desktop", "activity": "Open apps (overview)",
                "elements": els[:60], "screenshot_b64": None}

    # ---- observe -----------------------------------------------------------
    def _web_ok(self) -> str:
        """'' if the web driver may act now, else why not."""
        if not self.safety.process_allowed("chrome.exe"):
            return "refused: chrome.exe is not allowed (the user hasn't allowed Chrome)"
        return ""

    def observe(self) -> dict:
        if self.web_active and self.web is not None:
            try:
                o = self.web.observe()
                self._refs, self._meta = {}, dict(self.web._meta)
                return o
            except Exception as e:                       # browser closed/crashed
                log.info("web observe failed (%s) — back to the desktop view", e)
                self.web_active = False
        return self._observe_uia()

    def _observe_uia(self) -> dict:
        lost = bool(self.target_hwnd) and not user32.IsWindow(self.target_hwnd)
        win = self._target()
        self._refs, self._meta = {}, {}
        if win is None and lost:
            # Live: the user closed the Chrome window Zoro was working in, and the agent
            # kept reopening browsers (even asked for Edge). Never take another window as a
            # replacement (it could be the user's) — tell the model and let it ask.
            gone = self.target_hwnd
            self.target_hwnd = 0
            self._launched = {k: h for k, h in self._launched.items() if h != gone}
            o = self._overview() if self.overview else {
                "app_package": "desktop", "activity": "no target window",
                "elements": [], "screenshot_b64": None}
            o["activity"] = "WINDOW CLOSED"
            o["elements"].insert(0, {
                "ref": len(o["elements"]), "role": "Text",
                "text": "The window you were working in was CLOSED — most likely by the user. "
                        "Do NOT reopen apps on your own: use ask_user to ask whether to "
                        "continue (and how), or `fail` if the user wants to stop."})
            return o
        if win is None:
            if self.overview:
                return self._overview()
            return {"app_package": "desktop", "activity": "no target window",
                    "elements": [], "screenshot_b64": None}
        exe = window_exe(win)
        if exe in self.own_exes:
            self.target_hwnd = 0
            return self._overview() if self.overview else {
                "app_package": "desktop", "activity": "no target window",
                "elements": [], "screenshot_b64": None}
        title = win.Name or ""
        if not self.safety.process_allowed(exe):
            # Privacy: report only THAT it's blocked — no tree, no screenshot.
            return {"app_package": exe or "unknown", "activity": "BLOCKED",
                    "elements": [{"ref": 0, "role": "Text",
                                  "text": f"This window ({exe}) is not on the desktop "
                                          f"agent's allowlist. Switch to an allowed app "
                                          f"with open_app, or stop."}],
                    "screenshot_b64": None}
        elements: list[dict] = []
        activity = title[:240]
        hwnd = win.NativeWindowHandle
        if exe in BROWSERS:
            url = self._walk_browser(win, elements)
            if len(elements) <= 8 and _real_page(url) and _uncover(win.NativeWindowHandle):
                # Live (Canva): the Chrome window sat behind VS Code; Chrome treats a fully
                # covered window as hidden and Canva didn't render — the agent waited on a
                # "blank" page and gave up. Brought up (without focus): read it again.
                time.sleep(1.5)
                self._refs, self._meta, elements = {}, {}, []
                url = self._walk_browser(win, elements)
            if url:
                activity = f"{title[:160]} | {url[:200]}"
        else:
            self._walk(win, 0, -1, elements)
            if len(elements) <= 8 and _uncover(hwnd):
                # Live (Teams): a minimized or covered WebView app shows an empty tree and
                # no screenshot — the agent "waited for the UI to load" until the loop guard
                # stopped it. Native apps that read fine stay minimized (they work in the
                # background); an unreadable one is brought up without focus and re-read.
                time.sleep(1.0)
                self._refs, self._meta, elements = {}, {}, []
                self._walk(win, 0, -1, elements)
        self._mark_focus(win, elements, exe in BROWSERS)
        # freefall: password fields are blacked out before the picture leaves the PC.
        secret = [m["bounds"] for m in self._meta.values() if m.get("password") and m.get("bounds")]
        shot = capture_window(win.NativeWindowHandle, mask=secret) if self.screenshots else None
        return {"app_package": exe, "activity": activity, "elements": elements,
                "screenshot_b64": shot, "is_keyboard_open": False}

    def _walk_browser(self, win, out: list[dict]) -> str:
        """Browsers: the web PAGE is what matters. Live, Chrome's 150-element budget was
        spent entirely on tabs/toolbar/bookmarks and the page (deeper than the depth cap)
        never reached the model, so it clicked blind. Keep only the address bar + nav
        buttons, then read the page Document deeper, with a bigger budget."""
        url = ""
        docs: list = []
        stack = [(win, 0)]
        chrome_els: list = []
        while stack:
            node, depth = stack.pop(0)
            try:
                child = node.GetFirstChildControl()
            except Exception:
                continue
            while child is not None:
                try:
                    role = child.ControlTypeName.removesuffix("Control")
                    if role == "Document":
                        docs.append(child)          # don't descend: the page is walked below
                    elif role not in SKIP_SUBTREE and depth < 12:
                        name = (child.Name or "").strip().lower()
                        if role == "Edit" and ("address" in name or "search" in name):
                            chrome_els.append((child, role))
                            vp = _pattern(child, "ValuePattern")
                            url = (vp.Value if vp is not None else "") or url
                        elif role == "Button" and name in BROWSER_KEEP:
                            chrome_els.append((child, role))
                        stack.append((child, depth + 1))
                except Exception:
                    pass
                child = child.GetNextSiblingControl()
        # Chrome has several Document nodes (hidden side panels are empty); the visible page
        # is the one named like the window title, else the first that has content.
        page_title = (win.Name or "").rsplit(" - ", 1)[0].strip().lower()
        doc = next((d for d in docs if (d.Name or "").strip()
                    and page_title.startswith((d.Name or "").strip().lower()[:40])), None)
        if doc is None:
            doc = next((d for d in docs if d.GetFirstChildControl() is not None), None)
        for c, role in chrome_els[:6]:
            el = self._element(c, role, 0, -1, len(out))
            if el is not None:
                out.append(el)
        if doc is not None:
            page_ref = len(out)
            out.append({"ref": page_ref, "depth": 0, "parent": -1, "role": "WebPage",
                        "text": (doc.Name or "")[:120], "desc": "page content below",
                        "resource_id": "", "clickable": False, "editable": False,
                        "scrollable": True, "checked": None, "enabled": True,
                        "bounds": _rect(doc)})
            self._refs[page_ref] = doc
            self._meta[page_ref] = {"role": "Document", "password": False,
                                    "hwnd": doc.NativeWindowHandle or 0, "label": "page"}
            saved = (self.max_depth, self.max_elements)
            try:
                # Open dialogs FIRST. Live (Canva): popups ('Create a design', template
                # previews) sit at the END of a huge page, past the element budget, so the
                # agent never saw them and clicked the button behind them 13 times.
                for dlg in _open_dialogs(doc):
                    d_ref = len(out)
                    out.append({"ref": d_ref, "depth": 1, "parent": page_ref, "role": "Dialog",
                                "text": (dlg.Name or "")[:120],
                                "desc": "OPEN DIALOG on top of the page — use its controls "
                                        "(listed next) or close it",
                                "resource_id": "", "clickable": False, "editable": False,
                                "scrollable": False, "checked": None, "enabled": True,
                                "bounds": _rect(dlg)})
                    self._refs[d_ref] = dlg
                    self._meta[d_ref] = {"role": "Dialog", "password": False,
                                         "hwnd": 0, "label": dlg.Name or "dialog"}
                    self.max_depth, self.max_elements = 40, len(out) + 120
                    self._walk(dlg, 2, d_ref, out)
                self.max_depth, self.max_elements = 40, len(out) + 230
                self._walk(doc, 1, page_ref, out)
            finally:
                self.max_depth, self.max_elements = saved
            for r in range(page_ref + 1, len(out)):   # mark web-page elements
                if r in self._meta:
                    self._meta[r]["web"] = True
        return url

    def _mark_focus(self, win, out: list[dict], web: bool) -> None:
        """Mark the element with keyboard focus (desc 'focused'). Live (Canva): after 'Add a
        text box' the new box has focus but isn't otherwise visible to the agent, which
        then clicked the button 6 times. One UIA call, matched by bounds + role."""
        import uiautomation as auto
        try:
            f = auto.GetFocusedControl()
            if f is None or f.GetTopLevelControl().NativeWindowHandle != win.NativeWindowHandle:
                return
            r = f.BoundingRectangle
            box = [r.left, r.top, r.right, r.bottom]
            role = f.ControlTypeName.removesuffix("Control")
        except Exception:
            return
        for e in out:
            if e.get("bounds") == box and e.get("role") == role:
                e["desc"] = ("focused " + e.get("desc", "")).strip()[:120]
                if e["ref"] in self._meta:
                    self._meta[e["ref"]]["focused"] = True
                return
        if role in ("Pane", "Window", "Document") or r.width() <= 0:
            return                            # the window/page itself: nothing useful
        ref = len(self._refs) and max(self._refs) + 1
        self._refs[ref] = f
        self._meta[ref] = {"role": role, "password": _is_password(f),
                           "hwnd": f.NativeWindowHandle or 0, "bounds": box,
                           "label": (f.Name or "").strip(), "web": web, "focused": True}
        out.append({"ref": ref, "depth": 0, "parent": -1, "role": role,
                    "text": (f.Name or "").strip()[:120], "desc": "focused",
                    "resource_id": f.AutomationId or "", "clickable": False,
                    "editable": True, "scrollable": False, "checked": None, "enabled": True,
                    "bounds": box})

    def _walk(self, ctl, depth: int, parent: int, out: list[dict]) -> None:
        if depth > self.max_depth:
            return
        child = ctl.GetFirstChildControl()
        while child is not None and len(out) < self.max_elements:
            try:
                role = child.ControlTypeName.removesuffix("Control")
                if role in SKIP_SUBTREE:
                    child = child.GetNextSiblingControl()
                    continue
                my = parent
                el = self._element(child, role, depth, parent, len(out))
                if el is not None:
                    my = el["ref"]
                    out.append(el)
                self._walk(child, depth + 1, my, out)
            except Exception as e:                # control vanished mid-walk
                log.debug("walk skip: %s", e)
            child = child.GetNextSiblingControl()

    def _element(self, c, role: str, depth: int, parent: int, ref: int) -> dict | None:
        name = (c.Name or "").strip()
        # A label that just repeats its kept parent (Canva: TabItem 'Text' > Text 'Text')
        # is noise that eats the element budget.
        if role == "Text" and parent in self._meta and \
                self._meta[parent]["label"].strip().lower() == name.lower():
            return None
        aid = c.AutomationId or ""
        editable = False
        value = ""
        password = False
        if role in EDITABLE:
            try:
                password = bool(c.IsPassword)
            except Exception:
                password = False
            vp = _pattern(c, "ValuePattern")
            if vp is not None:
                try:
                    editable = not vp.IsReadOnly
                    value = "" if password else (vp.Value or "")
                except Exception:
                    editable = False
            elif self.input_mode == "mouse":
                # Rich-text documents (Windows 11 Notepad) have no ValuePattern; with real
                # keyboard input allowed they are still typeable (focus + keystrokes).
                editable = bool(getattr(c, "IsKeyboardFocusable", False))
        clickable = role in CLICKABLE
        checked = None
        if role in ("CheckBox", "RadioButton") or (role == "Button" and _has(c, "TogglePattern")):
            try:
                checked = _pattern(c, "TogglePattern").ToggleState == 1
            except Exception:
                try:
                    checked = bool(_pattern(c, "SelectionItemPattern").IsSelected)
                except Exception:
                    checked = None
        scrollable = _has(c, "ScrollPattern")
        keep = clickable or editable or scrollable or (name and role not in CONTAINERS)
        if not keep:
            return None
        r = c.BoundingRectangle
        self._refs[ref] = c
        self._meta[ref] = {"role": role, "password": password,
                           "hwnd": c.NativeWindowHandle or 0, "label": name or aid,
                           "name": name, "bounds": [r.left, r.top, r.right, r.bottom]}
        return {
            "ref": ref, "depth": depth, "parent": parent, "role": role,
            "text": (value if role in EDITABLE else name)[:120],
            "desc": ("password field" if password else name if role in EDITABLE else "")[:120],
            "resource_id": aid, "clickable": clickable and not editable,
            "editable": editable and not password, "scrollable": scrollable,
            "checked": checked, "enabled": bool(c.IsEnabled),
            "bounds": [r.left, r.top, r.right, r.bottom],
        }

    # ---- act ---------------------------------------------------------------
    def act(self, a: dict) -> dict:
        t = a.get("type")
        ref = a.get("ref")
        if t == "wait":
            time.sleep(min(float(a.get("seconds") or 1.0), 10))
            return {"ok": True}
        if t == "open_app":
            name = a.get("text") or ""
            if self.web is not None and (_web_url(name) or
                                         self._app_key(name.strip().lower()) in ("chrome", "edge")):
                # Web work goes to Zoro's browser (DevTools), not the user's mouse.
                why = self._web_ok()
                if why:
                    return {"ok": False, "error": why}
                self.web_active, self.target_hwnd = True, 0
                try:
                    return self.web.open(_web_url(name) or "about:blank")
                except Exception as e:
                    self.web_active = False
                    log.info("Zoro browser unavailable (%s) — using the desktop", e)
            else:
                self.web_active = False
            return self._open_app(name)
        if self.web_active and self.web is not None:
            why = self._web_ok()
            return {"ok": False, "error": why} if why else self.web.act(a)
        win = self._target()
        if win is None:
            return {"ok": False, "error": "no target window"}
        exe = window_exe(win)
        if exe in self.own_exes or not self.safety.process_allowed(exe):
            return {"ok": False, "error": f"refused: {exe} is not allowed (not on the allowlist and "
                                          "not allowed by the user)"}
        c = self._refs.get(ref) if ref is not None else None
        meta = self._meta.get(ref, {}) if ref is not None else {}
        if ref is not None and c is None:
            return {"ok": False, "error": f"unknown ref {ref} — observe again"}
        if c is not None and t in ("tap", "double_tap", "type"):
            # A field's accessible name can follow its contents; for typing only check that
            # the element still exists (the read-back below catches a wrong field).
            stale = stale_reason(c, meta, ref, names=t != "type")
            if stale:
                return {"ok": False, "error": stale}
        try:
            if t == "tap" and c is not None:
                return self._tap(c, meta)
            if t == "double_tap" and c is not None:
                # Web canvases (Canva) edit existing text only on a double-click.
                if self.input_mode != "mouse":
                    return {"ok": False, "error": "double_tap needs input_mode=mouse"}
                r = self._web_click(c, double=True)
                return r if r is not None else {
                    "ok": False, "error": "couldn't double-click it safely (not visible, or "
                                          "the window isn't in front)"}
            if t == "type":
                text = a.get("text") or ""
                if meta.get("password"):
                    return {"ok": False, "error": "refused: the user must type secrets themselves"}
                if not self.safety.path_allowed(text):
                    return {"ok": False, "error": "refused: path is outside the workspace "
                                                  f"({', '.join(map(str, self.safety.workspaces))})"}
                if (c is not None and meta.get("role") not in EDITABLE | {"ComboBox"}
                        and not meta.get("focused")):
                    # Live (ChatGPT): 'type' aimed at a 'Pin chat' BUTTON fell through to
                    # real keystrokes into whatever had focus. Only text fields take text.
                    fields = [f"#{r} {m.get('label', '')[:30]!r}" for r, m in self._meta.items()
                              if m["role"] in EDITABLE and not m.get("password")][:5]
                    return {"ok": False, "error": f"#{a.get('ref')} is a {meta.get('role')}, "
                            "not a text field. Text fields here: " + (", ".join(fields) or "none")}
                # No ref: type where the keyboard focus is (a text box just added on a web
                # canvas) — only if that is inside the target window; else the first field.
                target = c if c is not None else (self._focused_in(win) or self._first_editable())
                if target is None:
                    return {"ok": False, "error": "no editable field to type into"}
                if _is_password(target):
                    return {"ok": False, "error": "refused: the user must type secrets themselves"}
                # Typing REPLACES the field's text. Live: "open Notepad and type ..." landed
                # in a restored tab of the user's unsaved notes and wiped them. In a native
                # document, only replace text that is empty or that Zoro itself wrote.
                trole = (target.ControlTypeName or "").removesuffix("Control")
                if exe not in BROWSERS and _is_document(target, trole):
                    have = _norm(_doc_text(target) or "")
                    if have and have not in self._wrote:
                        return {"ok": False, "error": "refused: this document already has text "
                                "Zoro didn't write (likely the user's) and typing would replace "
                                "it — open a new, empty document instead (open_app the app again)"}
                    self._wrote.add(_norm(text))
                vp = _pattern(target, "ValuePattern")
                if vp is not None and not vp.IsReadOnly:
                    vp.SetValue(text)
                    if _is_address_bar(meta) and (target.NativeWindowHandle or win.NativeWindowHandle):
                        # Live: 'canva.com' was inline-autocompleted to an old design's
                        # editor URL and Enter opened that. Delete drops the completion so
                        # Enter goes exactly where we typed (posted: no real keyboard).
                        h = target.NativeWindowHandle or win.NativeWindowHandle   # omnibox has no own hwnd
                        user32.PostMessageW(h, WM_KEYDOWN, VK_DELETE, 0x01530001)
                        user32.PostMessageW(h, WM_KEYUP, VK_DELETE, 0xC1530001)
                        time.sleep(0.1)
                elif self.input_mode == "mouse":
                    # No ValuePattern (rich text, web editors): real keystrokes — but only
                    # into something that edits text. On a web canvas (Canva) stray keys
                    # are SHORTCUTS (T = new text box, R = rectangle...), not text.
                    role = (target.ControlTypeName or "").removesuffix("Control")
                    if role not in EDITABLE and not _has(target, "TextPattern"):
                        return {"ok": False, "error": f"the focused element ({role}) is not a "
                                "text field — double_tap the text you want to change first"}
                    win.SetActive()
                    target.SetFocus()
                    import uiautomation as auto
                    # Replace, like SetValue does: live, typing into a template's text box
                    # appended to its placeholder instead of replacing it.
                    auto.SendKeys("{Ctrl}a", waitTime=0.05)
                    auto.SendKeys(_escape_sendkeys(text), waitTime=0.05)
                else:
                    return {"ok": False, "error": "this field only accepts real keystrokes "
                                                  "(run the companion with --mouse)"}
                self._last_edit = target
                res = self._settled()
                # freefall: verified text replacement — read the field back. A write that
                # didn't stick is reported, never silently retried (a retry can APPEND).
                have = _field_text(target)
                if not typed_ok(text, have):
                    return {"ok": False, "error": "typed text didn't stick: the field now shows "
                            f"{(have or '')[:60]!r}. Observe, then fix it (don't type again "
                            "blindly — that can add the text twice)"}
                return res
            if t == "enter":
                target = c if c is not None else getattr(self, "_last_edit", None)
                hwnd = ((target.NativeWindowHandle or win.NativeWindowHandle)   # web/omnibox: the window routes it to focus
                        if target is not None else 0)
                if hwnd:
                    user32.PostMessageW(hwnd, WM_KEYDOWN, VK_RETURN, 0x001C0001)
                    user32.PostMessageW(hwnd, WM_CHAR, VK_RETURN, 0x001C0001)
                    user32.PostMessageW(hwnd, WM_KEYUP, VK_RETURN, 0xC01C0001)
                    return self._settled()
                if self.input_mode == "mouse" and target is not None:
                    target.SetFocus()
                    target.SendKeys("{Enter}")
                    return self._settled()
                return {"ok": False, "error": "enter needs a native field; tap the submit "
                                              "button instead"}
            if t in ("scroll", "swipe"):
                return self._scroll(c, a.get("direction") or "down")
            if t in ("tap_xy", "double_tap") and a.get("x") is not None and a.get("y") is not None:
                if self.input_mode != "mouse":
                    return {"ok": False, "error": f"{t} at a point needs input_mode=mouse; tap by ref"}
                return self._xy_click(win, float(a["x"]), float(a["y"]), double=t == "double_tap")
            return {"ok": False, "error": f"unsupported on desktop: {t} (tap controls by ref)"}
        except Exception as e:
            return {"ok": False, "error": f"{t} failed: {str(e)[:160]}"}

    def pointer_target(self, a: dict) -> list[int] | None:
        """Where on the screen this action lands (physical px), for Zoro's on-screen pointer
        — only when that spot is really visible to the user (the target window is the one
        under it: not covered, minimized, or on Zoro's own virtual desktop)."""
        t = a.get("type")
        if self.web_active or t not in ("tap", "double_tap", "type", "enter", "scroll", "tap_xy"):
            return None
        try:
            win = self._target()
            if win is None:
                return None
            hwnd = win.NativeWindowHandle
            if t in ("tap_xy", "double_tap") and a.get("x") is not None and a.get("y") is not None:
                r = win.BoundingRectangle
                x, y = r.left + float(a["x"]) * r.width(), r.top + float(a["y"]) * r.height()
            else:
                b = (self._meta.get(a.get("ref")) or {}).get("bounds")
                if not b and t in ("type", "enter") and getattr(self, "_last_edit", None) is not None:
                    lr = self._last_edit.BoundingRectangle
                    b = [lr.left, lr.top, lr.right, lr.bottom]
                if not b or b[2] <= b[0] or b[3] <= b[1]:
                    return None
                x, y = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
            x, y = int(x), int(y)
            if user32.IsIconic(hwnd):
                return None
            under = user32.GetAncestor(ctypes.c_void_p(user32.WindowFromPoint(wt.POINT(x, y))), 2)
            if under != hwnd and exe_of_pid(_pid_of(under)) not in self.own_exes:
                return None
            return [x, y]
        except Exception:
            return None

    def _settled(self) -> dict:
        """freefall's settle check: instead of a fixed pause, wait until the window stops
        changing (two identical thumbnails 150 ms apart), up to 1.5 s. Fast screens move
        on sooner; slow ones (a page loading, a dialog animating) aren't read half-drawn."""
        hwnd = self.target_hwnd
        if not hwnd:
            try:
                win = self._target()
                hwnd = win.NativeWindowHandle if win is not None else 0
            except Exception:
                hwnd = 0
        wait_settled(lambda: capture_window(hwnd, max_width=160, quality=30) if hwnd else None)
        return {"ok": True}

    def _in_front(self, win, cx: int, cy: int) -> bool:
        """Bring `win` forward; True only if it IS in front and is the window under the
        point — a real click must never land on another (the user's) window."""
        hwnd = win.NativeWindowHandle
        if user32.GetForegroundWindow() != hwnd:
            try:
                win.SetActive()
            except Exception as e:
                log.info("SetActive failed: %s", e)
            time.sleep(0.3)
        under = user32.GetAncestor(ctypes.c_void_p(user32.WindowFromPoint(wt.POINT(cx, cy))), 2)
        return user32.GetForegroundWindow() == hwnd and under == hwnd

    def _xy_click(self, win, x: float, y: float, double: bool = False) -> dict:
        """Click at window fractions (x, y). Live: the old tap_xy clicked without checking the
        window had come forward, so a click could land in whatever the user was using."""
        import uiautomation as auto
        r = win.BoundingRectangle
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            return {"ok": False, "error": "x and y must be fractions of the window (0-1)"}
        cx, cy = int(r.left + x * r.width()), int(r.top + y * r.height())
        if not self._in_front(win, cx, cy):
            return {"ok": False, "error": "couldn't click there: the window isn't in front "
                                          "(someone may be using the computer)"}
        auto.SetCursorPos(cx, cy)
        time.sleep(0.15)
        if double:
            auto.Click(cx, cy, waitTime=0.05)
            auto.Click(cx, cy, waitTime=0.3)
        else:
            auto.Click(cx, cy, waitTime=0.25)
        return self._settled()

    def _tap(self, c, meta: dict) -> dict:
        log.debug("tap: web=%s mode=%s", meta.get("web"), self.input_mode)
        if meta.get("web") and self.input_mode == "mouse":
            # Web apps (live: Canva) ignore UIA's Invoke / default action — they only react
            # to real pointer events. Scroll the element into view, then a real click.
            # Live (Canva 'Customise this template'): the first real click couldn't happen
            # and the automated-press fallback failed with a COM error. Retry the real
            # click once after a moment (the window/page may still be settling).
            for attempt in range(2):
                try:
                    r = self._web_click(c)
                except Exception as e:
                    log.info("web click error: %s", e)
                    r = None
                if r is not None:
                    return r
                if attempt == 0:
                    time.sleep(0.6)
        for pattern, call in (("InvokePattern", lambda p: p.Invoke()),
                              ("TogglePattern", lambda p: p.Toggle()),
                              ("SelectionItemPattern", lambda p: p.Select()),
                              ("ExpandCollapsePattern", lambda p: p.Expand())):
            p = _pattern(c, pattern)
            if p is not None:
                try:
                    call(p)
                except Exception as e:
                    if not meta.get("web"):
                        raise
                    # Live (Canva): the real click was impossible (window not in front) and
                    # Chrome rejected the automated press with a COM error. Say what it is
                    # — the environment, not a wrong method.
                    log.info("web press rejected: %s", e)
                    return {"ok": False, "error": "couldn't click it: the window isn't in front "
                                                  "(someone may be using the computer)"}
                return self._settled()
        legacy = _pattern(c, "LegacyIAccessiblePattern")
        if legacy is not None and legacy.DefaultAction:
            legacy.DoDefaultAction()
            return self._settled()
        if self.input_mode == "mouse":
            c.Click(simulateMove=False)
            return self._settled()
        return {"ok": False, "error": f"'{meta.get('label', '?')}' has no automation pattern "
                                      "(set input_mode=mouse to allow real clicks)"}

    def _web_click(self, c, double: bool = False) -> dict | None:
        """Real click at the centre of a web element (None = couldn't, use patterns)."""
        sip = _pattern(c, "ScrollItemPattern")
        if sip is not None:
            try:
                sip.ScrollIntoView()
                time.sleep(0.15)
            except Exception:
                pass
        win = self._target()
        try:
            r = c.BoundingRectangle
            wr = win.BoundingRectangle if win is not None else None
        except Exception as e:
            log.info("web click skipped: no bounds (%s)", e)
            return None
        if r.width() <= 0 or r.height() <= 0:
            log.info("web click skipped: element has no size")
            return None
        cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
        if wr is not None and not (wr.left <= cx <= wr.right and wr.top <= cy <= wr.bottom):
            log.info("web click skipped: (%s,%s) is outside the window", cx, cy)
            return None                                 # not on screen: don't click blind
        import uiautomation as auto
        if win is None:
            log.info("web click skipped: no target window")
            return None
        if user32.GetForegroundWindow() != win.NativeWindowHandle:
            win.SetActive()
            time.sleep(0.3)                     # let the window finish coming forward
        # Never let a real click land on ANOTHER window: the target must be in front and
        # be the window under that point (Windows can refuse to bring it forward).
        hwnd = win.NativeWindowHandle
        under = user32.GetAncestor(ctypes.c_void_p(user32.WindowFromPoint(wt.POINT(cx, cy))), 2)
        if user32.GetForegroundWindow() != hwnd or under != hwnd:
            log.info("web click skipped: target %s, foreground %s, under point %s",
                     hwnd, user32.GetForegroundWindow(), under)
            return None
        # Like a person: move onto the element first, then click. A click with no prior
        # pointer move was intermittently ignored by Chrome (no hover/pointer target yet).
        auto.SetCursorPos(cx, cy)
        time.sleep(0.15)
        if double:                              # two clicks inside the double-click time
            auto.Click(cx, cy, waitTime=0.05)
            auto.Click(cx, cy, waitTime=0.3)
        else:
            auto.Click(cx, cy, waitTime=0.25)
        return self._settled()

    def _scroll(self, c, direction: str) -> dict:
        cands = [c] if c is not None else [x for x in self._refs.values() if _has(x, "ScrollPattern")]
        import uiautomation as auto
        for x in cands:
            p = _pattern(x, "ScrollPattern")
            if p is None:
                continue
            big = auto.ScrollAmount.LargeIncrement
            small = auto.ScrollAmount.NoAmount
            try:
                if direction in ("up", "down"):
                    p.Scroll(small, big if direction == "down" else auto.ScrollAmount.LargeDecrement)
                else:
                    p.Scroll(big if direction == "right" else auto.ScrollAmount.LargeDecrement, small)
                return self._settled()
            except Exception:
                break      # e.g. Chrome's page refuses ScrollPattern (COM error, seen live)
        if self.input_mode == "mouse" and direction in ("up", "down"):
            # Real wheel over the window's centre (mouse mode only: it moves the pointer).
            win = self._target()
            if win is not None:
                r = win.BoundingRectangle
                win.SetActive()
                auto.SetCursorPos((r.left + r.right) // 2, (r.top + r.bottom) // 2)
                (auto.WheelDown if direction == "down" else auto.WheelUp)(wheelTimes=5)
                return self._settled()
        return {"ok": False, "error": "nothing scrollable here"}

    def _focused_in(self, win):
        if self.input_mode != "mouse":
            return None
        import uiautomation as auto
        try:
            f = auto.GetFocusedControl()
            if f is not None and f.GetTopLevelControl().NativeWindowHandle == win.NativeWindowHandle                     and f.ControlTypeName not in ("PaneControl", "WindowControl"):
                return f
        except Exception:
            pass
        return None

    def _first_editable(self):
        for ref, m in self._meta.items():
            if m["role"] in EDITABLE and not m["password"]:
                return self._refs[ref]
        return None

    def _app_key(self, q: str) -> str | None:
        """Is the query just an APP NAME ("chrome", "Google Chrome", "notepad")?"""
        q = re.sub(r"^(google|microsoft|windows)\s+", "", q.strip().lower())
        q = re.sub(r"\s+(app|browser|window)$", "", q)
        return q if q in self.apps else None

    def _open_app(self, name: str) -> dict:
        """Open an app or switch to a window. Never takes over the user's own windows just
        because they belong to the same app (live: "open Chrome" grabbed the user's own
        Chrome window): an APP NAME reuses a window this companion launched, or launches a
        new one; only a SPECIFIC window title switches to an existing window."""
        q = name.strip().lower()
        if not q:
            return {"ok": False, "error": "open_app needs an app or window name"}
        url = _web_url(name)
        if url:
            # Quick path: open a page directly (a YouTube video, a search, a site) instead
            # of clicking through the browser. Always a NEW Zoro browser window, in the
            # user's chosen profile — never one of the user's own windows.
            key = self._browser_key()
            if key is None:
                return {"ok": False, "error": "no browser (Chrome / Edge) is configured"}
            cmd = self.apps[key].replace(" about:blank", "")
            return self._launch(key, name, cmd=f'{cmd} "{url}"')
        key = self._app_key(q)
        if key is not None:
            hw = self._launched.get(key)
            if hw and user32.IsWindow(hw):
                self.target_hwnd = hw
                r = {"ok": True}
            else:
                r = self._launch(key, name)
            if r.get("ok") and key == "notepad":
                self._blank_tab(self.target_hwnd)
            return r
        if len(q) < 4:
            return {"ok": False, "error": f"'{name}' is too vague to pick a window"}
        matches = [w for w in self._windows()
                   if q in (w.Name or "").lower()
                   and window_exe(w) not in self.own_exes
                   and self.safety.process_allowed(window_exe(w))]
        # Prefer windows this companion opened over the user's own.
        mine = set(self._launched.values())
        matches.sort(key=lambda w: w.NativeWindowHandle not in mine)
        if matches:
            self.target_hwnd = matches[0].NativeWindowHandle
            return {"ok": True}
        return {"ok": False, "error": f"no open window matches '{name}', and it is not a "
                                      f"configured app ({', '.join(sorted(self.apps)) or 'none'})"}

    def _blank_tab(self, hwnd: int) -> None:
        """Windows 11 Notepad reopens the user's previous tabs (unsaved notes included)
        and shows one of them. Start a new, empty tab so Zoro writes there, not over them."""
        import uiautomation as auto
        try:
            win = auto.ControlFromHandle(hwnd)
            doc = win.DocumentControl(searchDepth=12)
            if not doc.Exists(1, 0.2):
                return
            have = _norm(_doc_text(doc) or "")
            if not have or have in self._wrote or self.input_mode != "mouse":
                return
            win.SetActive()
            time.sleep(0.2)
            if user32.GetForegroundWindow() != hwnd:
                return                      # never send keys to someone else's window
            auto.SendKeys("{Ctrl}n", waitTime=0.05)
            time.sleep(0.6)
        except Exception as e:
            log.debug("notepad new tab failed: %s", e)

    def _launch(self, key: str, name: str, cmd: str = "") -> dict:
        cmd = cmd or self.apps[key]
        before = {w.NativeWindowHandle for w in self._windows()}
        subprocess.Popen(cmd, shell=False)
        for _ in range(40):
            time.sleep(0.25)
            for w in self._windows():
                if w.NativeWindowHandle not in before and \
                        self.safety.process_allowed(window_exe(w)):
                    self.target_hwnd = w.NativeWindowHandle
                    self._launched[key] = w.NativeWindowHandle
                    return {"ok": True}
        return {"ok": False, "error": f"launched {name} but no allowlisted window appeared"}


_URL_RE = re.compile(r"^https?://[^\s\"'<>^|]{3,1900}$", re.I)


def _web_url(name: str) -> str:
    """An http(s) URL safe to hand to the browser's command line ('' otherwise): no spaces,
    quotes or shell metacharacters, so it can never become extra arguments."""
    u = (name or "").strip()
    return u if _URL_RE.match(u) else ""


def _rect(c) -> list[int]:
    try:
        r = c.BoundingRectangle
        return [r.left, r.top, r.right, r.bottom]
    except Exception:
        return []


LAUNCHER_STUBS = {"calc.exe": "calculatorapp.exe"}


def hwnd_exe(hwnd: int) -> str:
    """The app a top-level window belongs to. Store apps (Calculator, Photos, Settings) draw
    inside an ApplicationFrameHost.exe frame: report the hosted app's exe instead, so the
    allowlist sees 'calculatorapp.exe', not the shared frame process."""
    exe = exe_of_pid(_pid_of(hwnd))
    if exe == "applicationframehost.exe":
        child = user32.FindWindowExW(ctypes.c_void_p(hwnd), None, "Windows.UI.Core.CoreWindow", None)
        if child:
            inner = exe_of_pid(_pid_of(child))
            if inner:
                return inner
    return exe


def window_exe(w) -> str:
    """hwnd_exe for a uiautomation control."""
    try:
        return hwnd_exe(w.NativeWindowHandle) or exe_of_pid(w.ProcessId)
    except Exception:
        return exe_of_pid(w.ProcessId)


def _pid_of(hwnd: int) -> int:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
    return pid.value


def _field_text(c) -> str | None:
    """What a text control holds now (None = can't be read)."""
    try:
        vp = _pattern(c, "ValuePattern")
        if vp is not None:
            return vp.Value or ""
        tp = _pattern(c, "TextPattern")
        if tp is not None:
            return tp.DocumentRange.GetText(-1) or ""
    except Exception:
        pass
    return None


def _escape_sendkeys(text: str) -> str:
    """uiautomation.SendKeys treats {} as key names; send everything literally."""
    return "".join("{" + ch + "}" if ch in "{}" else ch for ch in text)


def _pattern(c, name: str):
    """Generic pattern lookup (the Get*Pattern helpers exist only on typed subclasses)."""
    import uiautomation as auto
    try:
        return c.GetPattern(getattr(auto.PatternId, name))
    except Exception:
        return None


def _has(c, name: str) -> bool:
    return _pattern(c, name) is not None
