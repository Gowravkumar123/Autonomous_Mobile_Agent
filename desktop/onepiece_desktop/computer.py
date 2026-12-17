"""
Computer use on this PC: the actions of Claude's computer-use toolset
(`computer_toolset_20260801`) carried out with the real mouse and keyboard, plus the
screenshots Claude works from.

The server runs the Claude conversation; this module only executes one action at a time
and enforces the PC-side safety rules, whatever the model asks for:
  * only allowlisted apps (the engine asks the user on this PC for a new one), never
    Zoro's own window;
  * clicking a button like Send / Pay / Delete needs the user's approval for that step;
  * no typing into password fields; password fields are blacked out in screenshots;
  * paths typed must be inside the workspace (same rule as the classic agent);
  * if the user grabs the mouse, Zoro stops and asks.

Coordinates: Claude sees screenshots scaled down to `max_width`; its coordinates are in
that pixel space and are scaled back to physical screen pixels here.
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import io
import logging
import math
import re
import time

log = logging.getLogger("onepiece.computer")

user32 = ctypes.WinDLL("user32", use_last_error=True)

try:                                     # physical pixels for capture + cursor (per-monitor v2)
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:                        # noqa: BLE001 — already set, or an older Windows
    pass

# ---------------------------------------------------------------- SendInput plumbing
INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, KEYEVENTF_EXTENDEDKEY = 0x2, 0x4, 0x1
MOUSEEVENTF_MOVE, MOUSEEVENTF_ABSOLUTE = 0x1, 0x8000
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x2, 0x4
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x8, 0x10
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x20, 0x40
MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x800, 0x1000
ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _U(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _U)]


def _send(*inputs: INPUT) -> None:
    arr = (INPUT * len(inputs))(*inputs)
    user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


def _mouse(flags: int, data: int = 0) -> INPUT:
    i = INPUT(type=INPUT_MOUSE)
    i.u.mi = MOUSEINPUT(0, 0, ctypes.c_ulong(data & 0xFFFFFFFF).value, flags, 0, 0)
    return i


def _key(vk: int, up: bool = False, ext: bool = False) -> INPUT:
    i = INPUT(type=INPUT_KEYBOARD)
    i.u.ki = KEYBDINPUT(vk, 0, (KEYEVENTF_KEYUP if up else 0) | (KEYEVENTF_EXTENDEDKEY if ext else 0), 0, 0)
    return i


def _uni(ch: int, up: bool = False) -> INPUT:
    i = INPUT(type=INPUT_KEYBOARD)
    i.u.ki = KEYBDINPUT(0, ch, KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0), 0, 0)
    return i


# ---------------------------------------------------------------- key names
# Claude names keys xdotool-style ("Return", "ctrl+s", "Page_Down", "super"); accept the
# common spellings of each.
_VK = {
    "return": 0x0D, "enter": 0x0D, "kp_enter": 0x0D, "tab": 0x09, "escape": 0x1B, "esc": 0x1B,
    "backspace": 0x08, "back_space": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D,
    "space": 0x20, "home": 0x24, "end": 0x23, "page_up": 0x21, "pageup": 0x21, "prior": 0x21,
    "page_down": 0x22, "pagedown": 0x22, "next": 0x22, "left": 0x25, "up": 0x26, "right": 0x27,
    "down": 0x28, "ctrl": 0x11, "control": 0x11, "control_l": 0x11, "control_r": 0x11,
    "alt": 0x12, "alt_l": 0x12, "alt_r": 0x12, "shift": 0x10, "shift_l": 0x10, "shift_r": 0x10,
    "super": 0x5B, "super_l": 0x5B, "win": 0x5B, "windows": 0x5B, "meta": 0x5B, "cmd": 0x5B,
    "menu": 0x5D, "apps": 0x5D, "caps_lock": 0x14, "capslock": 0x14, "print": 0x2C,
    "minus": 0xBD, "plus": 0xBB, "equal": 0xBB, "comma": 0xBC, "period": 0xBE, "slash": 0xBF,
    "semicolon": 0xBA, "apostrophe": 0xDE, "bracketleft": 0xDB, "bracketright": 0xDD,
    "backslash": 0xDC, "grave": 0xC0,
}
_CHAR_VK = {"-": 0xBD, "=": 0xBB, ",": 0xBC, ".": 0xBE, "/": 0xBF, ";": 0xBA, "'": 0xDE,
            "[": 0xDB, "]": 0xDD, "\\": 0xDC, "`": 0xC0, " ": 0x20, "+": 0xBB}
_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5D}
MODIFIERS = {0x10, 0x11, 0x12, 0x5B}


def vk_of(name: str) -> int | None:
    n = name.strip()
    if not n:
        return None
    low = n.lower()
    if low in _VK:
        return _VK[low]
    if len(n) == 1:
        if n.isalnum():
            return ord(n.upper())
        return _CHAR_VK.get(n)
    m = re.fullmatch(r"f([1-9]|1[0-9]|2[0-4])", low)
    if m:
        return 0x6F + int(m.group(1))                 # F1 = 0x70
    return None


def parse_combo(text: str) -> list[int]:
    """'ctrl+shift+t' -> [VK_CONTROL, VK_SHIFT, 'T']; ValueError on an unknown key."""
    parts = [p for p in re.split(r"\s*\+\s*", (text or "").strip()) if p]
    if not parts and (text or "").strip() == "+":
        parts = ["+"]
    vks = []
    for p in parts:
        vk = vk_of(p)
        if vk is None:
            raise ValueError(f"unknown key {p!r}")
        vks.append(vk)
    if not vks:
        raise ValueError("no key given")
    return vks


def press_combo(vks: list[int], repeat: int = 1) -> None:
    for _ in range(max(1, min(int(repeat or 1), 100))):
        downs = [_key(v, ext=v in _EXTENDED) for v in vks]
        ups = [_key(v, up=True, ext=v in _EXTENDED) for v in reversed(vks)]
        _send(*downs, *ups)
        time.sleep(0.03)


def type_text(text: str) -> None:
    """Any text, any language: Unicode key events (newline = Enter)."""
    for ch in text:
        if ch == "\n":
            _send(_key(0x0D), _key(0x0D, up=True))
        elif ch == "\r":
            continue
        else:
            units = ch.encode("utf-16-le")
            codes = [int.from_bytes(units[i:i + 2], "little") for i in range(0, len(units), 2)]
            _send(*[_uni(c) for c in codes], *[_uni(c, up=True) for c in codes])
        time.sleep(0.004)


# ---------------------------------------------------------------- screen helpers
def screen_size() -> tuple[int, int]:
    return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def fit_size(w: int, h: int, max_width: int, max_tokens: int = 4784, max_edge: int = 2576) -> tuple[int, int]:
    """The size we send screenshots at: at most `max_width` wide and inside Claude's image
    limits (long edge, visual tokens = ceil(w/28)*ceil(h/28)) — the computer-use toolset
    rejects oversized images instead of shrinking them."""
    scale = min(1.0, max_width / w, max_edge / max(w, h))
    nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
    while math.ceil(nw / 28) * math.ceil(nh / 28) > max_tokens:
        nw, nh = int(nw * 0.95), int(nh * 0.95)
    return nw, nh


def _root_at(x: int, y: int) -> int:
    hw = user32.WindowFromPoint(wt.POINT(x, y))
    return user32.GetAncestor(ctypes.c_void_p(hw), 2) if hw else 0      # GA_ROOT


RISKY = re.compile(
    r"^\s*(send|send now|pay|pay now|buy|buy now|place (your )?order|order now|purchase|checkout|"
    r"check out|delete|delete forever|permanently delete|remove|post|publish|share|submit|"
    r"confirm( payment| purchase| order)?|transfer|book now|subscribe|unsubscribe|reply all|"
    r"empty (recycle bin|trash)|sign out|log out|uninstall|format)\b", re.I)
RISKY_ROLES = {"ButtonControl", "MenuItemControl", "HyperlinkControl", "SplitButtonControl",
               "ListItemControl"}


class Computer:
    """One PC's screen for computer use. Thread-bound like the UIA adapter: the engine
    calls it from its worker thread (WindowsDesktop.run)."""

    def __init__(self, safety, own_exes: tuple = (), max_width: int = 1440, user_moved_px: int = 40):
        self.safety = safety
        self.own_exes = tuple(e.lower() for e in own_exes)
        self.max_width = max_width
        self.user_moved_px = user_moved_px
        self.scale = 1.0                  # physical px per screenshot px
        self.shot = (0, 0)               # size of the screenshots Claude sees
        self._last_cursor = None          # where WE left the cursor (detects the user's hand)

    # ---- coordinates -------------------------------------------------------
    def _ensure_scale(self) -> None:
        if not self.shot[0]:
            w, h = screen_size()
            nw, nh = fit_size(w, h, self.max_width)
            self.shot, self.scale = (nw, nh), w / nw

    def to_screen(self, xy) -> tuple[int, int]:
        self._ensure_scale()
        try:
            x, y = float(xy[0]), float(xy[1])
        except (TypeError, ValueError, IndexError):
            raise ValueError("coordinate must be [x, y]")
        w, h = screen_size()
        return (min(max(int(round(x * self.scale)), 0), w - 1),
                min(max(int(round(y * self.scale)), 0), h - 1))

    # ---- screenshots -------------------------------------------------------
    def _password_rects(self) -> list[list[int]]:
        """Screen rects of password fields in the foreground window (blacked out before the
        picture leaves the PC). One native FindAll — fast even on big web pages."""
        try:
            import uiautomation as auto
            fg = user32.GetForegroundWindow()
            if not fg:
                return []
            root = auto.ControlFromHandle(fg)
            ia = auto._AutomationClient.instance().IUIAutomation
            cond = ia.CreatePropertyCondition(auto.PropertyId.IsPasswordProperty, True)
            arr = root.Element.FindAll(auto.TreeScope.Descendants, cond)
            out = []
            for i in range(arr.Length if arr else 0):
                r = arr.GetElement(i).CurrentBoundingRectangle
                out.append([r.left, r.top, r.right, r.bottom])
            return out
        except Exception as e:                       # noqa: BLE001 — never block a screenshot
            log.debug("password scan failed: %s", e)
            return []

    def _grab(self, box=None):
        from PIL import ImageGrab
        w, h = screen_size()
        img = ImageGrab.grab(bbox=(0, 0, w, h))
        secret = self._password_rects()
        if secret:
            from .uia import black_out
            img = black_out(img, secret)
        return img.crop(box) if box else img

    def _encode(self, img) -> str:
        out = io.BytesIO()
        img.convert("RGB").save(out, "JPEG", quality=72)
        return base64.b64encode(out.getvalue()).decode()

    def screenshot(self) -> dict:
        w, h = screen_size()
        nw, nh = fit_size(w, h, self.max_width)
        self.shot, self.scale = (nw, nh), w / nw
        img = self._grab().resize((nw, nh))
        return {"ok": True, "image": self._encode(img), "media_type": "image/jpeg",
                "width": nw, "height": nh}

    def zoom(self, region) -> dict:
        try:
            x0, y0 = self.to_screen(region[0:2])
            x1, y1 = self.to_screen(region[2:4])
        except (ValueError, TypeError):
            return {"ok": False, "error": "region must be [x0, y0, x1, y1]"}
        if x1 - x0 < 4 or y1 - y0 < 4:
            return {"ok": False, "error": "zoom region is too small"}
        img = self._grab((x0, y0, x1, y1))
        ratio = min(self.shot[0] / img.width, self.shot[1] / img.height) if self.shot[0] else 1
        nw, nh = max(1, int(img.width * ratio)), max(1, int(img.height * ratio))
        return {"ok": True, "image": self._encode(img.resize((nw, nh))), "media_type": "image/jpeg"}

    # ---- targets (for the engine's permission check) -------------------------
    def target_exe(self, name: str, inp: dict) -> tuple[str, str]:
        """(exe, title) of the window an action would touch; ('', '') if none."""
        from .uia import hwnd_exe
        if name in ("screenshot", "zoom", "cursor_position", "wait"):
            return "", ""
        hwnd = 0
        xy = inp.get("coordinate") or inp.get("start_coordinate")
        if xy is not None and name not in ("type", "key", "hold_key"):
            try:
                x, y = self.to_screen(xy)
                hwnd = _root_at(x, y)
            except ValueError:
                return "", ""
        else:
            hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return "", ""
        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, buf, 256)
        return hwnd_exe(hwnd), buf.value

    # ---- the user's hand ------------------------------------------------------
    def user_moved(self) -> bool:
        if self._last_cursor is None:
            return False
        p = wt.POINT()
        user32.GetCursorPos(ctypes.byref(p))
        lx, ly = self._last_cursor
        return abs(p.x - lx) > self.user_moved_px or abs(p.y - ly) > self.user_moved_px

    def _move(self, x: int, y: int) -> None:
        user32.SetCursorPos(x, y)
        self._last_cursor = (x, y)

    # ---- one action -----------------------------------------------------------
    def run(self, name: str, inp: dict, approved: bool = False) -> dict:
        inp = inp if isinstance(inp, dict) else {}
        try:
            if name == "screenshot":
                return self.screenshot()
            if name == "zoom":
                return self.zoom(inp.get("region") or [])
            if name == "cursor_position":
                p = wt.POINT()
                user32.GetCursorPos(ctypes.byref(p))
                self._ensure_scale()
                return {"ok": True, "text": f"X={int(p.x / self.scale)}, Y={int(p.y / self.scale)}"}
            if name == "wait":
                time.sleep(min(float(inp.get("duration") or 1), 10.0))
                return {"ok": True}
            if self.user_moved():
                self._last_cursor = None
                return {"ok": False, "error": "user_active: the user just moved the mouse — they may "
                                              "be using the PC. Stop and use ask_user to ask whether "
                                              "to continue.", "user_active": True}
            if name in ("left_click", "right_click", "middle_click", "double_click", "triple_click"):
                return self._click(name, inp, approved)
            if name == "left_click_drag":
                return self._drag(inp)
            if name == "mouse_move":
                x, y = self.to_screen(inp.get("coordinate"))
                self._move(x, y)
                return {"ok": True, "point": [x, y]}
            if name in ("left_mouse_down", "left_mouse_up"):
                _send(_mouse(MOUSEEVENTF_LEFTDOWN if name.endswith("down") else MOUSEEVENTF_LEFTUP))
                return {"ok": True}
            if name == "scroll":
                return self._scroll(inp)
            if name == "type":
                return self._type(str(inp.get("text") or ""))
            if name == "key":
                vks = parse_combo(str(inp.get("text") or ""))
                press_combo(vks, int(inp.get("repeat") or 1))
                return {"ok": True}
            if name == "hold_key":
                vks = parse_combo(str(inp.get("text") or ""))
                _send(*[_key(v, ext=v in _EXTENDED) for v in vks])
                try:
                    time.sleep(min(float(inp.get("duration") or 1), 10.0))
                finally:
                    _send(*[_key(v, up=True, ext=v in _EXTENDED) for v in reversed(vks)])
                return {"ok": True}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": False, "error": f"unsupported action {name!r}"}

    def risky_target(self, x: int, y: int) -> str:
        """Name of a Send/Pay/Delete-like control under the point ('' if none)."""
        try:
            import uiautomation as auto
            c = auto.ControlFromPoint(x, y)
            for _ in range(3):                      # the label may sit inside the button
                if c is None:
                    break
                name = (c.Name or "").strip()
                if c.ControlTypeName in RISKY_ROLES and RISKY.match(name or ""):
                    return name[:60]
                c = c.GetParentControl()
        except Exception as e:                       # noqa: BLE001
            log.debug("risky check failed: %s", e)
        return ""

    def _modifiers(self, text) -> list[int]:
        if not text:
            return []
        vks = parse_combo(str(text))
        bad = [v for v in vks if v not in MODIFIERS]
        if bad:
            raise ValueError("click `text` may only hold modifier keys (shift, ctrl, alt, super)")
        return vks

    def _click(self, name: str, inp: dict, approved: bool) -> dict:
        mods = self._modifiers(inp.get("text"))
        if inp.get("coordinate") is not None:
            x, y = self.to_screen(inp["coordinate"])
        else:
            p = wt.POINT()
            user32.GetCursorPos(ctypes.byref(p))
            x, y = p.x, p.y
        if name == "left_click" and not approved:
            risky = self.risky_target(x, y)
            if risky:
                return {"ok": False, "needs_approval": risky,
                        "error": f"needs_approval: clicking '{risky}' sends, pays, deletes or "
                                 "publishes something. Call request_approval first, describing "
                                 "exactly what will happen; click it after the user approves."}
        self._move(x, y)
        time.sleep(0.04)
        down, up = {"right_click": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
                    "middle_click": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP)}.get(
            name, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))
        n = {"double_click": 2, "triple_click": 3}.get(name, 1)
        if mods:
            _send(*[_key(v, ext=v in _EXTENDED) for v in mods])
        try:
            for _ in range(n):
                _send(_mouse(down), _mouse(up))
                time.sleep(0.05)
        finally:
            if mods:
                _send(*[_key(v, up=True, ext=v in _EXTENDED) for v in reversed(mods)])
        return {"ok": True, "point": [x, y]}

    def _drag(self, inp: dict) -> dict:
        x0, y0 = self.to_screen(inp.get("start_coordinate"))
        x1, y1 = self.to_screen(inp.get("coordinate"))
        mods = self._modifiers(inp.get("text"))
        if mods:
            _send(*[_key(v, ext=v in _EXTENDED) for v in mods])
        try:
            self._move(x0, y0)
            time.sleep(0.05)
            _send(_mouse(MOUSEEVENTF_LEFTDOWN))
            steps = 12
            for i in range(1, steps + 1):
                self._move(int(x0 + (x1 - x0) * i / steps), int(y0 + (y1 - y0) * i / steps))
                time.sleep(0.02)
            _send(_mouse(MOUSEEVENTF_LEFTUP))
        finally:
            if mods:
                _send(*[_key(v, up=True, ext=v in _EXTENDED) for v in reversed(mods)])
        return {"ok": True, "point": [x1, y1]}

    def _scroll(self, inp: dict) -> dict:
        d = str(inp.get("scroll_direction") or "down").lower()
        if d not in ("up", "down", "left", "right"):
            return {"ok": False, "error": "scroll_direction must be up, down, left or right"}
        amount = max(1, min(int(inp.get("scroll_amount") or 3), 30))
        point = None
        if inp.get("coordinate") is not None:
            x, y = self.to_screen(inp["coordinate"])
            self._move(x, y)
            point = [x, y]
        mods = self._modifiers(inp.get("text"))
        if mods:
            _send(*[_key(v, ext=v in _EXTENDED) for v in mods])
        try:
            for _ in range(amount):
                if d in ("up", "down"):
                    _send(_mouse(MOUSEEVENTF_WHEEL, 120 if d == "up" else -120))
                else:
                    _send(_mouse(MOUSEEVENTF_HWHEEL, 120 if d == "right" else -120))
                time.sleep(0.02)
        finally:
            if mods:
                _send(*[_key(v, up=True, ext=v in _EXTENDED) for v in reversed(mods)])
        return {"ok": True, "point": point}

    def _type(self, text: str) -> dict:
        if not text:
            return {"ok": False, "error": "type needs text"}
        if self._focus_is_password():
            return {"ok": False, "error": "refused: the focused field is a password field. Never "
                                          "type secrets — use ask_user so the user signs in themselves."}
        if not self.safety.path_allowed(text):
            return {"ok": False, "error": "refused: that path is outside the user's workspace folder"}
        type_text(text)
        return {"ok": True}

    def _focus_is_password(self) -> bool:
        try:
            import uiautomation as auto
            c = auto.GetFocusedControl()
            return bool(c is not None and c.IsPassword)
        except Exception:                            # noqa: BLE001
            return False
