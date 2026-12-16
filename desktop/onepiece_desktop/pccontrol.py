"""
Instant PC controls — the "Jarvis" basics that must never need code, approval or clicks:

  pc.volume  up / down / set N% / mute / unmute / get   (Windows Core Audio; media keys fallback)
  pc.media   play_pause / next / previous / stop        (the keyboard's media keys)
  pc.lock    lock the PC (Windows' own lock screen; unlocking stays with the user)

Live: "increase the volume" mid-song became approval cards for PowerShell that didn't work
(and still said "ok") and then 7 blind taps at the taskbar from inside the browser.
These are harmless and reversible, so they run immediately.
"""
from __future__ import annotations

import ctypes
import logging
from ctypes import POINTER, c_float, c_int, c_uint, c_void_p

log = logging.getLogger("onepiece.pccontrol")

VOLUME_SPEC = {
    "name": "pc.volume",
    "description": "Change or read the PC's sound volume instantly (no approval): action "
                   "up / down (by `step` %, default 10), set (to `level` %), mute, unmute, get. "
                   "ALWAYS use this for volume — never code or clicking the taskbar.",
    "input_schema": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["up", "down", "set", "mute", "unmute", "get"]},
        "level": {"type": "integer", "minimum": 0, "maximum": 100},
        "step": {"type": "integer", "minimum": 1, "maximum": 50}},
        "required": ["action"], "additionalProperties": False},
    "read_only": False,
}
MEDIA_SPEC = {
    "name": "pc.media",
    "description": "Media keys, instantly (no approval): play_pause, next, previous, stop — "
                   "controls whatever is playing (YouTube, Spotify…).",
    "input_schema": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["play_pause", "next", "previous", "stop"]}},
        "required": ["action"], "additionalProperties": False},
    "read_only": False,
}

LOCK_SPEC = {
    "name": "pc.lock",
    "description": "Lock this PC (the Windows lock screen), instantly. Only when the user "
                   "asks to lock the PC/computer/laptop. Zoro can't unlock it.",
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "read_only": False,
}

_VK = {"up": 0xAF, "down": 0xAE, "mute": 0xAD, "play_pause": 0xB3, "next": 0xB0,
       "previous": 0xB1, "stop": 0xB2}


def _key(vk: int, times: int = 1) -> None:
    u = ctypes.windll.user32
    for _ in range(times):
        u.keybd_event(vk, 0, 1, 0)                 # KEYEVENTF_EXTENDEDKEY
        u.keybd_event(vk, 0, 1 | 2, 0)             # | KEYEVENTF_KEYUP


def _endpoint():
    """IAudioEndpointVolume of the default speakers (None if Core Audio isn't reachable)."""
    try:
        import comtypes
        from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
    except ImportError:
        return None

    class IAudioEndpointVolume(IUnknown):
        _iid_ = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
        _methods_ = [
            COMMETHOD([], HRESULT, "RegisterControlChangeNotify", (["in"], c_void_p, "n")),
            COMMETHOD([], HRESULT, "UnregisterControlChangeNotify", (["in"], c_void_p, "n")),
            COMMETHOD([], HRESULT, "GetChannelCount", (["out"], POINTER(c_uint), "c")),
            COMMETHOD([], HRESULT, "SetMasterVolumeLevel", (["in"], c_float, "db"),
                      (["in"], c_void_p, "ctx")),
            COMMETHOD([], HRESULT, "SetMasterVolumeLevelScalar", (["in"], c_float, "v"),
                      (["in"], c_void_p, "ctx")),
            COMMETHOD([], HRESULT, "GetMasterVolumeLevel", (["out"], POINTER(c_float), "db")),
            COMMETHOD([], HRESULT, "GetMasterVolumeLevelScalar", (["out"], POINTER(c_float), "v")),
            COMMETHOD([], HRESULT, "SetChannelVolumeLevel", (["in"], c_uint, "i"),
                      (["in"], c_float, "db"), (["in"], c_void_p, "ctx")),
            COMMETHOD([], HRESULT, "SetChannelVolumeLevelScalar", (["in"], c_uint, "i"),
                      (["in"], c_float, "v"), (["in"], c_void_p, "ctx")),
            COMMETHOD([], HRESULT, "GetChannelVolumeLevel", (["in"], c_uint, "i"),
                      (["out"], POINTER(c_float), "db")),
            COMMETHOD([], HRESULT, "GetChannelVolumeLevelScalar", (["in"], c_uint, "i"),
                      (["out"], POINTER(c_float), "v")),
            COMMETHOD([], HRESULT, "SetMute", (["in"], c_int, "m"), (["in"], c_void_p, "ctx")),
            COMMETHOD([], HRESULT, "GetMute", (["out"], POINTER(c_int), "m")),
        ]

    class IMMDevice(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Activate", (["in"], POINTER(GUID), "iid"),
                      (["in"], c_uint, "ctx"), (["in"], c_void_p, "params"),
                      (["out"], POINTER(c_void_p), "obj")),
        ]

    class IMMDeviceEnumerator(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [
            COMMETHOD([], HRESULT, "EnumAudioEndpoints", (["in"], c_int, "flow"),
                      (["in"], c_uint, "mask"), (["out"], POINTER(c_void_p), "devs")),
            COMMETHOD([], HRESULT, "GetDefaultAudioEndpoint", (["in"], c_int, "flow"),
                      (["in"], c_int, "role"), (["out"], POINTER(POINTER(IMMDevice)), "dev")),
        ]
    try:
        comtypes.CoInitialize()
        en = comtypes.CoCreateInstance(GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"),
                                       interface=IMMDeviceEnumerator)
        dev = en.GetDefaultAudioEndpoint(0, 1)                 # speakers, multimedia
        raw = dev.Activate(ctypes.byref(IAudioEndpointVolume._iid_), 23, None)
        return ctypes.cast(raw, POINTER(IAudioEndpointVolume))
    except Exception as e:                                    # noqa: BLE001
        log.info("core audio unavailable: %s", e)
        return None


def _state(ep) -> tuple[int, bool]:
    return round(ep.GetMasterVolumeLevelScalar() * 100), bool(ep.GetMute())


def volume(action: str, level: int | None = None, step: int | None = None) -> dict:
    step = max(1, min(int(step or 10), 50))
    ep = _endpoint()
    if ep is None:                                            # media keys: 2% per press
        if action in ("up", "down"):
            _key(_VK[action], max(1, step // 2))
        elif action in ("mute", "unmute"):
            _key(_VK["mute"])
        elif action == "set" and level is not None:
            _key(_VK["down"], 50)
            _key(_VK["up"], int(level) // 2)
        else:
            return {"ok": False, "error": "can't read the volume on this PC"}
        return {"ok": True, "text": f"Volume {action} done."}
    cur, muted = _state(ep)
    if action == "get":
        return {"ok": True, "text": f"Volume is {cur}%" + (" (muted)." if muted else "."),
                "structured": {"level": cur, "muted": muted}}
    if action == "mute":
        ep.SetMute(1, None)
    elif action == "unmute":
        ep.SetMute(0, None)
    else:
        new = {"up": cur + step, "down": cur - step}.get(action, level)
        if new is None:
            return {"ok": False, "error": "set needs a level (0-100)"}
        new = max(0, min(100, int(new)))
        ep.SetMasterVolumeLevelScalar(new / 100.0, None)
        if muted and action != "down":
            ep.SetMute(0, None)                               # "louder" means hear it
    cur, muted = _state(ep)
    return {"ok": True, "text": f"Volume is now {cur}%" + (" (muted)." if muted else "."),
            "structured": {"level": cur, "muted": muted}}


def media(action: str) -> dict:
    if action not in ("play_pause", "next", "previous", "stop"):
        return {"ok": False, "error": f"unknown media action {action!r}"}
    _key(_VK[action])
    return {"ok": True, "text": {"play_pause": "Toggled play/pause.", "next": "Next track.",
                                 "previous": "Previous track.", "stop": "Stopped playback."}[action]}


def lock() -> dict:
    """Windows' own lock (like Win+L). Unlocking needs the user's PIN/password/Hello."""
    if not ctypes.windll.user32.LockWorkStation():
        return {"ok": False, "error": "Windows refused to lock the PC"}
    return {"ok": True, "text": "Locked your PC."}
