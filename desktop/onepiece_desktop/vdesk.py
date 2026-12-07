"""
Zoro's own virtual desktop ("Zoro" in Task View) — Zoro works there, the user keeps theirs.

Web tasks run in Zoro's Chrome over DevTools (no real mouse/keyboard), so that window can
live on another virtual desktop and keep working while the user uses their screen. Music
still plays; the user can look in with Win+Tab (or "Show Zoro's desktop").

Windows has no public API to create desktops or move OTHER programs' windows, so this uses
the shell's internal interfaces (the ones the well-known VirtualDesktop tools use). Each
Windows release changes them under NEW interface IDs: asking the shell for an ID this build
doesn't have fails cleanly (E_NOINTERFACE), so a wrong layout is never called. Anything
unsupported -> `available()` is False and Zoro works on the user's desktop as before.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
from ctypes import POINTER, c_int, c_void_p
from typing import Optional

log = logging.getLogger("onepiece.vdesk")

NAME = "Zoro"

# Windows 11 24H2+ (build 26100 and later) layouts.
_IIDS_24H2 = {
    "manager": "{53F5CA0B-158F-4124-900C-057158060B27}",
    "desktop": "{3F07F4BE-B107-441A-AF0F-39D82529072C}",
    "views": "{1841C6D7-4F9D-42C0-AF41-8747538F10E5}",
    "view": "{372E1D3B-38D3-42E4-A15B-8AB2B178F513}",
}
_CLSID_SHELL = "{C2F03A33-21F5-47FA-B4BB-156362A2F239}"
_SID_MANAGER = "{C5E0CDCA-7B6E-41B2-9FC4-D93975CC467B}"
_CLSID_PUBLIC = "{AA509086-5CA9-4C25-8F95-589D3C07B48A}"


def _build():
    """comtypes interface classes (built lazily: comtypes is Windows-only)."""
    import comtypes
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    HSTRING = c_void_p
    ids = _IIDS_24H2

    class IApplicationView(IUnknown):
        _iid_ = GUID(ids["view"])
        _methods_ = []                     # only passed around, never called

    class IObjectArray(IUnknown):
        _iid_ = GUID("{92CA9DCD-5622-4BBA-A805-5E9F541BD8C9}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(wt.UINT), "n")),
            COMMETHOD([], HRESULT, "GetAt", (["in"], wt.UINT, "i"),
                      (["in"], POINTER(GUID), "riid"), (["out"], POINTER(c_void_p), "obj")),
        ]

    class IVirtualDesktop(IUnknown):
        _iid_ = GUID(ids["desktop"])
        _methods_ = [
            COMMETHOD([], HRESULT, "IsViewVisible", (["in"], POINTER(IApplicationView), "v"),
                      (["out"], POINTER(c_int), "vis")),
            COMMETHOD([], HRESULT, "GetId", (["out"], POINTER(GUID), "id")),
            COMMETHOD([], HRESULT, "GetName", (["out"], POINTER(HSTRING), "name")),
            COMMETHOD([], HRESULT, "GetWallpaperPath", (["out"], POINTER(HSTRING), "p")),
            COMMETHOD([], HRESULT, "IsRemote", (["out"], POINTER(c_int), "r")),
        ]

    class IVirtualDesktopManagerInternal(IUnknown):
        _iid_ = GUID(ids["manager"])
        _methods_ = [
            COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_int), "n")),
            COMMETHOD([], HRESULT, "MoveViewToDesktop",
                      (["in"], POINTER(IApplicationView), "v"),
                      (["in"], POINTER(IVirtualDesktop), "d")),
            COMMETHOD([], HRESULT, "CanViewMoveDesktops",
                      (["in"], POINTER(IApplicationView), "v"), (["out"], POINTER(c_int), "ok")),
            COMMETHOD([], HRESULT, "GetCurrentDesktop",
                      (["out"], POINTER(POINTER(IVirtualDesktop)), "d")),
            COMMETHOD([], HRESULT, "GetDesktops", (["out"], POINTER(POINTER(IObjectArray)), "a")),
            COMMETHOD([], HRESULT, "GetAdjacentDesktop", (["in"], POINTER(IVirtualDesktop), "f"),
                      (["in"], c_int, "dir"), (["out"], POINTER(POINTER(IVirtualDesktop)), "d")),
            COMMETHOD([], HRESULT, "SwitchDesktop", (["in"], POINTER(IVirtualDesktop), "d")),
            COMMETHOD([], HRESULT, "SwitchDesktopAndMoveForegroundView",
                      (["in"], POINTER(IVirtualDesktop), "d")),
            COMMETHOD([], HRESULT, "CreateDesktop",
                      (["out"], POINTER(POINTER(IVirtualDesktop)), "d")),
            COMMETHOD([], HRESULT, "MoveDesktop", (["in"], POINTER(IVirtualDesktop), "d"),
                      (["in"], c_int, "i")),
            COMMETHOD([], HRESULT, "RemoveDesktop", (["in"], POINTER(IVirtualDesktop), "d"),
                      (["in"], POINTER(IVirtualDesktop), "fallback")),
            COMMETHOD([], HRESULT, "FindDesktop", (["in"], POINTER(GUID), "id"),
                      (["out"], POINTER(POINTER(IVirtualDesktop)), "d")),
            COMMETHOD([], HRESULT, "GetDesktopSwitchIncludeExcludeViews",
                      (["in"], POINTER(IVirtualDesktop), "d"),
                      (["out"], POINTER(POINTER(IObjectArray)), "a"),
                      (["out"], POINTER(POINTER(IObjectArray)), "b")),
            COMMETHOD([], HRESULT, "SetDesktopName", (["in"], POINTER(IVirtualDesktop), "d"),
                      (["in"], HSTRING, "name")),
        ]

    class IApplicationViewCollection(IUnknown):
        _iid_ = GUID(ids["views"])
        _methods_ = [
            COMMETHOD([], HRESULT, "GetViews", (["out"], POINTER(POINTER(IObjectArray)), "a")),
            COMMETHOD([], HRESULT, "GetViewsByZOrder",
                      (["out"], POINTER(POINTER(IObjectArray)), "a")),
            COMMETHOD([], HRESULT, "GetViewsByAppUserModelId", (["in"], wt.LPCWSTR, "id"),
                      (["out"], POINTER(POINTER(IObjectArray)), "a")),
            COMMETHOD([], HRESULT, "GetViewForHwnd", (["in"], wt.HWND, "hwnd"),
                      (["out"], POINTER(POINTER(IApplicationView)), "v")),
        ]

    class IServiceProvider(IUnknown):
        _iid_ = GUID("{6D5140C1-7436-11CE-8034-00AA006009FA}")
        _methods_ = [
            COMMETHOD([], HRESULT, "QueryService", (["in"], POINTER(GUID), "sid"),
                      (["in"], POINTER(GUID), "iid"), (["out"], POINTER(c_void_p), "obj")),
        ]

    class IVirtualDesktopManager(IUnknown):          # the public, documented one
        _iid_ = GUID("{A5CD92FF-29BE-454C-8D04-D82879FB3F1B}")
        _methods_ = [
            COMMETHOD([], HRESULT, "IsWindowOnCurrentVirtualDesktop", (["in"], wt.HWND, "w"),
                      (["out"], POINTER(c_int), "on")),
            COMMETHOD([], HRESULT, "GetWindowDesktopId", (["in"], wt.HWND, "w"),
                      (["out"], POINTER(GUID), "id")),
        ]

    return dict(comtypes=comtypes, GUID=GUID, IVirtualDesktop=IVirtualDesktop,
                IObjectArray=IObjectArray, Manager=IVirtualDesktopManagerInternal,
                Views=IApplicationViewCollection, IServiceProvider=IServiceProvider,
                Public=IVirtualDesktopManager)


_combase = None


def _hstr_get(h) -> str:
    if not h:
        return ""
    n = wt.UINT()
    _combase.WindowsGetStringRawBuffer.restype = wt.LPCWSTR
    s = _combase.WindowsGetStringRawBuffer(c_void_p(h), ctypes.byref(n))
    _combase.WindowsDeleteString(c_void_p(h))
    return s or ""


class ZoroDesktop:
    """All calls on ONE thread (COM apartment): the UIA worker thread."""

    def __init__(self):
        self._t = None
        self._mgr = self._views = self._public = None
        self._ok: Optional[bool] = None
        self._home_id = None                      # the user's desktop when Zoro last peeked
        self.error = ""

    # ------------------------------------------------------------------ setup
    def available(self) -> bool:
        if self._ok is None:
            self._ok = self._connect()
        return bool(self._ok)

    def _connect(self) -> bool:
        global _combase
        try:
            import sys
            if sys.platform != "win32":
                raise OSError("Windows only")
            t = _build()
            comtypes, GUID = t["comtypes"], t["GUID"]
            comtypes.CoInitialize()
            _combase = ctypes.windll.combase
            shell = comtypes.CoCreateInstance(GUID(_CLSID_SHELL), interface=t["IServiceProvider"],
                                              clsctx=comtypes.CLSCTX_LOCAL_SERVER)
            raw = shell.QueryService(ctypes.byref(GUID(_SID_MANAGER)),
                                     ctypes.byref(t["Manager"]._iid_))
            self._mgr = ctypes.cast(raw, POINTER(t["Manager"]))
            raw = shell.QueryService(ctypes.byref(t["Views"]._iid_), ctypes.byref(t["Views"]._iid_))
            self._views = ctypes.cast(raw, POINTER(t["Views"]))
            self._public = comtypes.CoCreateInstance(GUID(_CLSID_PUBLIC), interface=t["Public"])
            self._t = t
            self._mgr.GetCount()                  # a real call: the layout answers
            return True
        except Exception as e:                    # E_NOINTERFACE on other Windows builds
            self.error = f"virtual desktops unavailable: {e}"
            log.info(self.error)
            return False

    # ------------------------------------------------------------------ desktops
    def _desktops(self) -> list:
        arr = self._mgr.GetDesktops()
        out = []
        for i in range(arr.GetCount()):
            p = arr.GetAt(i, ctypes.byref(self._t["IVirtualDesktop"]._iid_))
            out.append(ctypes.cast(p, POINTER(self._t["IVirtualDesktop"])))
        return out

    def names(self) -> list[str]:
        return [_hstr_get(d.GetName()) for d in self._desktops()] if self.available() else []

    def _zoro(self, create: bool = True):
        for d in self._desktops():
            if _hstr_get(d.GetName()) == NAME:
                return d
        if not create:
            return None
        d = self._mgr.CreateDesktop()             # created in the background: no switch
        h = c_void_p()
        _combase.WindowsCreateString(NAME, len(NAME), ctypes.byref(h))
        try:
            self._mgr.SetDesktopName(d, h)
        finally:
            _combase.WindowsDeleteString(h)
        return d

    @staticmethod
    def _same(a, b) -> bool:
        return str(a.GetId()) == str(b.GetId())

    def on_zoro(self, hwnd: int) -> bool:
        if not self.available():
            return False
        d = self._zoro(create=False)
        try:
            return d is not None and str(self._public.GetWindowDesktopId(hwnd)) == str(d.GetId())
        except Exception:
            return False

    def move(self, hwnd: int) -> bool:
        """Put a window on Zoro's desktop (no-op if it's already there)."""
        if not self.available() or not hwnd:
            return False
        try:
            d = self._zoro()
            if str(self._public.GetWindowDesktopId(hwnd)) == str(d.GetId()):
                return True
            view = self._views.GetViewForHwnd(hwnd)
            self._mgr.MoveViewToDesktop(view, d)
            return True
        except Exception as e:
            log.info("move to Zoro's desktop failed: %s", e)
            return False

    def show(self) -> bool:
        """Switch the screen to Zoro's desktop (the user asked to watch)."""
        if not self.available():
            return False
        d = self._zoro()
        cur = self._mgr.GetCurrentDesktop()
        if not self._same(cur, d):
            self._home_id = cur.GetId()
        self._mgr.SwitchDesktop(d)
        return True

    def back(self) -> bool:
        """Switch back to the user's own desktop."""
        if not self.available():
            return False
        d = self._zoro(create=False)
        cur = self._mgr.GetCurrentDesktop()
        if d is None or not self._same(cur, d):
            return True
        home = None
        if self._home_id is not None:
            try:
                home = self._mgr.FindDesktop(ctypes.byref(self._home_id))
            except Exception:
                home = None
        if home is None:
            home = next((x for x in self._desktops() if not self._same(x, d)), None)
        if home is not None:
            self._mgr.SwitchDesktop(home)
        return True

    def bring_here(self, hwnds: list[int]) -> None:
        """Move windows back to the user's desktop (the feature was turned off)."""
        if not self.available():
            return
        self.back()
        cur = self._mgr.GetCurrentDesktop()
        for h in hwnds:
            try:
                self._mgr.MoveViewToDesktop(self._views.GetViewForHwnd(h), cur)
            except Exception as e:
                log.info("bring back failed: %s", e)

    def watching(self) -> bool:
        """Is the user looking at Zoro's desktop right now?"""
        if not self.available():
            return False
        d = self._zoro(create=False)
        return d is not None and self._same(self._mgr.GetCurrentDesktop(), d)


# --------------------------------------------------------------------------- windows
_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None


class _PE(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
                ("szExeFile", ctypes.c_wchar * 260)]


def _processes() -> list[tuple[int, int, str]]:
    k = ctypes.windll.kernel32
    k.CreateToolhelp32Snapshot.restype = wt.HANDLE
    snap = k.CreateToolhelp32Snapshot(0x2, 0)
    out = []
    pe = _PE()
    pe.dwSize = ctypes.sizeof(_PE)
    ok = k.Process32FirstW(snap, ctypes.byref(pe))
    while ok:
        out.append((pe.th32ProcessID, pe.th32ParentProcessID, pe.szExeFile.lower()))
        ok = k.Process32NextW(snap, ctypes.byref(pe))
    k.CloseHandle(snap)
    return out


def browser_pids(root_pid: int) -> set[int]:
    """Chrome processes WE started (descendants of this engine, via Playwright's driver) —
    never the user's own Chrome."""
    procs = _processes()
    kids: dict[int, list[tuple[int, str]]] = {}
    for pid, ppid, exe in procs:
        kids.setdefault(ppid, []).append((pid, exe))
    out, stack, seen = set(), [root_pid], set()
    while stack:
        p = stack.pop()
        for c, exe in kids.get(p, []):
            if c in seen:
                continue
            seen.add(c)
            if exe == "chrome.exe":
                out.add(c)
            stack.append(c)
    return out


def top_windows(pids: set[int]) -> list[int]:
    """Visible top-level windows of these processes (Chrome's browser windows)."""
    found: list[int] = []
    proto = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def cb(h, _):
        pid = wt.DWORD()
        _user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        if pid.value in pids and _user32.IsWindowVisible(h) and \
                _user32.GetWindow(h, 4) == 0:              # GW_OWNER: no owner = main window
            cls = ctypes.create_unicode_buffer(64)
            _user32.GetClassNameW(h, cls, 64)
            if cls.value == "Chrome_WidgetWin_1":
                found.append(h)
        return True
    _user32.EnumWindows(proto(cb), 0)
    return found

