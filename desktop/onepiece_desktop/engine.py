"""
Zoro desktop ENGINE — the local brain-side of the Zoro desktop app (Electron UI).

It is the desktop companion plus everything a ChatGPT/Claude-style desktop agent needs:
  - a LOCAL control link for the app (WebSocket on 127.0.0.1, secret token);
  - start tasks from the PC ("search the web for ..."), run them through the server's
    agent (same ReAct loop, policy gate and approvals as the phone);
  - PER-APP PERMISSION: the first time Zoro would touch an app, the app asks
    "Allow Zoro to use Chrome?"  Allow once (this task) / Always / Deny;
  - approval cards for sensitive steps, questions, payment hand-over, a STOP button and
    the local kill switch; live steps + screenshots of the app Zoro is using.

Nothing here can approve anything by itself: approvals and permissions only ever come
from the user's click in the app (or time out as "not allowed").

Local protocol (JSON over ws://127.0.0.1:<port>/?token=<token>):
  engine -> app : hello, server, task, step, screen, permission_request, approval_request,
                  question, handoff, result, permissions, error
  app -> engine : pair, start_task, stop, permission, approval, answer, resume,
                  kill, reset_kill, permissions_list, permission_revoke
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from .safety import HOME, Safety

log = logging.getLogger("onepiece.engine")

# Spoken names for the apps Zoro asks about ("May I use Google Chrome?").
APP_NAMES = {"chrome.exe": "Google Chrome", "msedge.exe": "Microsoft Edge",
             "firefox.exe": "Firefox", "code.exe": "VS Code", "notepad.exe": "Notepad",
             "explorer.exe": "File Explorer", "winword.exe": "Word", "excel.exe": "Excel",
             "powershell.exe": "Windows PowerShell", "whatsapp.exe": "WhatsApp"}

OWN_EXES = ("zoro.exe", "electron.exe", "zoro desktop.exe")
PERMISSION_TIMEOUT_S = 50.0      # < the server's 60 s act/observe timeout
SCREEN_MIN_INTERVAL_S = 0.8
TERMINAL = ("COMPLETED", "FAILED", "CANCELLED")
FOLLOW_QUIET_S = 30.0             # no task event this long -> re-check the state


_PROFILE_DIR = re.compile(r"^(Default|Profile \d{1,3})$")


def chrome_profiles() -> list[dict]:
    """Chrome's profiles (directory, display name, account) from its Local State file."""
    path = Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "User Data" / "Local State"
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))["profile"]["info_cache"]
    except Exception:
        return []
    return [{"dir": d, "name": v.get("name", d), "email": v.get("user_name", "")}
            for d, v in sorted(cache.items()) if _PROFILE_DIR.match(d)]


def default_apps(chrome_profile: str = "") -> dict[str, str]:
    """Apps Zoro can open by name. Browsers open a NEW window (never the user's tabs).
    chrome_profile ('Profile 1'): live, Chrome opened in the last-used profile and the user
    wanted their own one; Zoro then tried switching via the avatar menu."""
    apps = {"notepad": r"C:\Windows\System32\notepad.exe",
            "paint": r"C:\Windows\System32\mspaint.exe",
            # Store app: its window is an ApplicationFrameHost frame (see uia.hwnd_exe).
            "calculator": r"C:\Windows\System32\calc.exe"}
    for name, rel in (("chrome", r"Google\Chrome\Application\chrome.exe"),
                      ("edge", r"Microsoft\Edge\Application\msedge.exe")):
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                     os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                     os.environ.get("LOCALAPPDATA", "")):
            path = Path(base) / rel
            if base and path.is_file():
                prof = (f' --profile-directory="{chrome_profile}"'
                        if name == "chrome" and _PROFILE_DIR.match(chrome_profile or "") else "")
                apps[name] = f'"{path}"{prof} --new-window about:blank'
                break
    return apps


TABS_SPEC = {
    "name": "pc.tabs",
    "description": "Close all the tabs in Zoro's own browser (instantly, no approval). Use for "
                   "'close/clear all the tabs'. The user's own Chrome is never touched.",
    "input_schema": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["close_all"]}},
        "required": ["action"], "additionalProperties": False},
    "read_only": False,
}


# Computer use (Claude's computer-use toolset, driven by the server): one action per call.
# Internal: the server runs its own loop with it; it is never offered as an agent tool.
COMPUTER_SPEC = {
    "name": "pc.computer",
    "description": "Internal: one computer-use action on this PC (screenshot, click, type, key, ...).",
    "input_schema": {"type": "object", "properties": {
        "action": {"type": "string"}, "input": {"type": "object"},
        "approved": {"type": "boolean"}, "task_id": {"type": "string"},
        "remote": {"type": "boolean"}, "note": {"type": "string"}},
        "required": ["action"]},
    "read_only": False,
    "internal": True,
}

CAMERA_SPEC = {
    "name": "camera.capture",
    "description": "Take a photo or record a video with this device's camera, after a visible "
                   "countdown (the user sees the preview). Only when the user asks for a "
                   "photo/selfie/video.",
    "input_schema": {"type": "object", "properties": {
        "mode": {"type": "string", "enum": ["photo", "video"]},
        "delay_s": {"type": "integer", "minimum": 0, "maximum": 30},
        "duration_s": {"type": "integer", "minimum": 1, "maximum": 60},
        "camera": {"type": "string", "enum": ["front", "back"]}},
        "required": ["mode"], "additionalProperties": False},
    "read_only": False,
}


class LocalTools:
    """Tools that run on this PC: the Canva connector (its sign-in stays here) and pc.run
    (approved PowerShell/Python, run in the Zoro workspace)."""

    def __init__(self, canva, workspace: Path | None = None, desktop=None, camera=None,
                 progress=None, fetch=None, computer=None):
        self.canva = canva
        self.workspace = workspace or (HOME / "workspace")
        self.desktop = desktop            # () -> WindowsDesktop (Zoro's browser lives there)
        self.camera = camera              # async (args) -> result: the app's webcam capture
        self.progress = progress          # async (text) -> None: a line in the app's timeline
        self.fetch = fetch                # (upload id, folder) -> Path: a file sent from the phone
        self.computer = computer          # async (args) -> result: one computer-use action
        self._claude = None               # ClaudeCode while pc.claude / pc.deploy runs (Stop cancels it)
        self.stopped = None               # (task_id) -> True if the user pressed Stop for it

    def cancel(self) -> None:
        if self._claude is not None:
            self._claude.cancel()

    async def list(self) -> list[dict]:
        from .pccontrol import LOCK_SPEC, MEDIA_SPEC, VOLUME_SPEC
        from .pcrun import SPEC
        from .claudecode import SPEC as CLAUDE_SPEC
        from .deploy import SPEC as DEPLOY_SPEC
        specs = [SPEC, CLAUDE_SPEC, DEPLOY_SPEC, VOLUME_SPEC, MEDIA_SPEC, LOCK_SPEC, TABS_SPEC] + ([CAMERA_SPEC] if self.camera else []) \
            + ([COMPUTER_SPEC] if self.computer else [])
        try:
            specs += await self.canva.tools()
        except Exception as e:                       # noqa: BLE001 — never break the link
            log.info("listing Canva tools failed: %s", e)
        return specs

    async def call(self, name: str, args: dict) -> dict:
        if name == "pc.computer":
            if self.computer is None:
                return {"ok": False, "error": "computer use isn't available on this PC"}
            return await self.computer(args)
        if name.startswith("canva."):
            return await self.canva.call(name, args)
        if name == "camera.capture":
            if self.camera is None:
                return {"ok": False, "error": "no camera on this PC"}
            return await self.camera(args)
        if name in ("pc.volume", "pc.media"):
            from . import pccontrol
            loop = asyncio.get_running_loop()
            if name == "pc.media":
                return await loop.run_in_executor(None, pccontrol.media, str(args.get("action")))
            return await loop.run_in_executor(None, lambda: pccontrol.volume(
                str(args.get("action")), args.get("level"), args.get("step")))
        if name == "pc.lock":
            from . import pccontrol
            return await asyncio.get_running_loop().run_in_executor(None, pccontrol.lock)
        if name == "pc.tabs":
            d = self.desktop() if self.desktop else None
            if d is None or d.web is None:
                return {"ok": False, "error": "Zoro's browser isn't running"}
            n = await d.run(d.web.close_tabs)
            d.web_active = False
            return {"ok": True, "text": f"Closed {n} tab(s) in Zoro's browser."}
        if name in ("pc.claude", "pc.deploy"):
            from .claudecode import ClaudeCode
            from .deploy import Deployer
            if self._claude is not None:
                return {"ok": False, "error": "Claude Code is already working on a project here "
                                              "— wait for it to finish (or Stop it)"}
            loop = asyncio.get_running_loop()

            def progress(text: str) -> None:
                if self.progress is not None:
                    asyncio.run_coroutine_threadsafe(self.progress(text), loop)
            self._claude = cc = ClaudeCode(self.workspace, progress=progress, fetch=self.fetch)
            try:
                job = cc.run if name == "pc.claude" else \
                    Deployer(self.workspace, progress=progress, cc=cc).run
                return await loop.run_in_executor(None, job, dict(args))
            finally:
                self._claude = None
        if name == "pc.run":
            if self.stopped is not None and self.stopped(str(args.get("task_id") or "")):
                return {"ok": False, "error": "stopped by the user"}
            from . import pcrun
            return await asyncio.get_running_loop().run_in_executor(
                None, pcrun.run, str(args.get("language") or ""), str(args.get("code") or ""),
                self.workspace, int(args.get("timeout_s") or 60))
        return {"ok": False, "error": f"unknown local tool {name}"}


class PermissionStore:
    """Per-app permissions. 'always' persists in permissions.json; 'once' lasts for the
    current task only. Denials are never persisted — Zoro asks again next time."""

    def __init__(self, path: Path):
        self.path = path
        self.always: set[str] = set()
        self.once: set[str] = set()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.always = {e.lower() for e, v in data.items() if v == "always"}
        except (FileNotFoundError, ValueError):
            pass

    def allowed(self) -> set[str]:
        return self.always | self.once

    def grant(self, exe: str, decision: str) -> None:
        exe = exe.lower()
        if decision == "always":
            self.always.add(exe)
            self._save()
        elif decision == "once":
            self.once.add(exe)

    def revoke(self, exe: str) -> None:
        self.always.discard(exe.lower())
        self.once.discard(exe.lower())
        self._save()

    def new_task(self) -> None:
        self.once.clear()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({e: "always" for e in sorted(self.always)}, indent=2),
                             encoding="utf-8")


class Engine:
    def __init__(self, home: Path = HOME, port: int = 0, token: str = "",
                 input_mode: str = "mouse"):
        self.home = Path(home)
        self.port = port
        self.token = token or secrets.token_urlsafe(24)
        self.input_mode = input_mode
        self.cfg_path = self.home / "desktop.json"
        self.cfg: dict = self._load_cfg()
        self.perms = PermissionStore(self.home / "permissions.json")
        self.safety = Safety(allowed_processes=set(), workspaces=[self.home / "workspace"],
                             log_path=self.home / "desktop-actions.jsonl",
                             stop_file=self.home / "STOP")
        self._sync_allowed()
        self.desktop = None
        self.agent = None
        self._agent_task: asyncio.Task | None = None
        self._events_task: asyncio.Task | None = None
        self.clients: set = set()
        from .canva import CanvaConnector
        self.canva = CanvaConnector(self.home)
        self.local_tools = LocalTools(self.canva, self.home / "workspace",
                                      desktop=lambda: self.desktop,
                                      camera=self.camera_capture,
                                      progress=self._tool_progress,
                                      fetch=self.download_upload,
                                      computer=self.computer_action)
        self.local_tools.stopped = lambda tid: bool(tid) and tid in self._stopped
        self._camera_pending: dict[str, asyncio.Future] = {}
        self.camera_dir = Path.home() / "Pictures" / "Zoro"      # where captures are saved
        self.voice = None                  # VoiceRelay while a voice conversation streams
        self._voice_ws = None              # the window that owns that stream
        self.task_id = ""
        self.task_state = ""
        self._job = ""                     # the task whose Claude Code job runs here now
        self._elsewhere = ""               # … started on another device (the phone)
        self._stopped: set[str] = set()     # tasks the user stopped here: no more actions
        self._perm_pending: dict[str, asyncio.Future] = {}
        self._perm_requests: dict[str, tuple[str, asyncio.Future]] = {}
        self._denied: set[str] = set()
        self._last_screen = 0.0
        self.server_ws = None

    # ------------------------------------------------------------------ #
    # config / pairing
    # ------------------------------------------------------------------ #
    def _load_cfg(self) -> dict:
        try:
            return json.loads(self.cfg_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}

    def _save_cfg(self) -> None:
        self.cfg_path.parent.mkdir(parents=True, exist_ok=True)
        self.cfg_path.write_text(json.dumps(self.cfg, indent=2), encoding="utf-8")

    @property
    def paired(self) -> bool:
        return bool(self.cfg.get("token") and self.cfg.get("server"))

    def _sync_allowed(self) -> None:
        self.safety.allowed_processes = self.perms.allowed()

    async def pair(self, server: str, code: str, device_id: str = "") -> None:
        import httpx

        from .__main__ import default_device_id
        server = server.strip().rstrip("/")
        device_id = device_id or self.cfg.get("device_id") or default_device_id()
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(server + "/v1/devices/pair",
                             json={"code": code.strip(), "device_id": device_id})
        if r.status_code != 200:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            raise RuntimeError(f"pairing failed: {detail}")
        self.cfg.update({"server": server, "device_id": device_id, "token": r.json()["token"]})
        self._save_cfg()
        await self._start_agent()

    async def login(self, server: str, username: str, password: str) -> None:
        """Owner sign-in. The password goes to the server once and is never stored here —
        only the session token the server returns (it expires; Sign out revokes it)."""
        import httpx

        from .__main__ import default_device_id
        server = server.strip().rstrip("/")
        device_id = self.cfg.get("device_id") or default_device_id()
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(server + "/v1/auth/login",
                             json={"username": username.strip(), "password": password,
                                   "device_id": device_id})
        if r.status_code != 200:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            raise RuntimeError(f"sign-in failed: {detail}")
        self.cfg.update({"server": server, "device_id": device_id, "token": r.json()["token"],
                         "username": username.strip()})
        self._save_cfg()
        await self._start_agent()

    async def logout(self) -> None:
        """Sign out: the server revokes this PC's token, and it's deleted here."""
        if self.cfg.get("token") and self.cfg.get("server"):
            try:
                await self._api("POST", "/v1/auth/logout")
            except Exception as e:                      # offline: still forget it locally
                log.warning("sign-out request failed: %s", e)
        await self._voice_stop()
        if self.agent is not None:
            await self.agent.close()
            if self._agent_task:
                self._agent_task.cancel()
            self.agent = None
        self.cfg.pop("token", None)
        self._save_cfg()

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def start(self) -> int:
        import websockets
        for w in self.safety.workspaces:
            w.mkdir(parents=True, exist_ok=True)
        self.server_ws = await websockets.serve(self._ui_handler, "127.0.0.1", self.port,
                                                # room for a 60 s camera clip (base64)
                                                max_size=48 * 1024 * 1024)
        self.port = self.server_ws.sockets[0].getsockname()[1]
        if self.paired:
            await self._start_agent()
        return self.port

    async def stop(self) -> None:
        await self._voice_stop()
        if self.agent is not None:
            await self.agent.close()
        for t in (self._agent_task, self._events_task):
            if t is not None:
                t.cancel()
        if self.desktop is not None:
            self.desktop.close()
        if self.server_ws is not None:
            self.server_ws.close()

    async def _start_agent(self) -> None:
        from .agent import DesktopAgent
        from .uia import WindowsDesktop
        if self.agent is not None:
            await self.agent.close()
            if self._agent_task:
                self._agent_task.cancel()
        if self.desktop is None:
            self.desktop = WindowsDesktop(
                self.safety, input_mode=self.input_mode,
                apps=self.cfg.get("apps") or default_apps(self.cfg.get("chrome_profile", "")),
                overview=True,
                own_exes=OWN_EXES + tuple(self.cfg.get("own_exes") or ()))
            if self.cfg.get("web_mode", True) and self.input_mode == "mouse":
                # Web tasks run in Zoro's own Chrome over DevTools (not the user's mouse).
                from .webdrive import ZoroBrowser
                self.desktop.web = ZoroBrowser(self.home, self.desktop.apps,
                                               own_desktop=self.cfg.get("own_desktop", True))
        self.agent = DesktopAgent(self.cfg["server"], self.cfg["device_id"], self.cfg["token"],
                                  self.desktop, self.safety, on_push=self._on_push,
                                  gate=self._gate, on_screen=self._on_screen,
                                  tools=self.local_tools)
        self.agent.on_job = self._run_job
        self._agent_task = asyncio.create_task(self._run_agent())

    async def _run_agent(self) -> None:
        connected = asyncio.create_task(self._watch_connection())
        try:
            await self.agent.run_forever()
        finally:
            connected.cancel()
            await self.emit({"type": "server", "connected": False,
                             "auth_rejected": self.agent.auth_rejected})

    async def _watch_connection(self) -> None:
        last = None
        while True:
            now = self.agent.connected.is_set()
            if now != last:
                last = now
                await self.emit({"type": "server", "connected": now})
            await asyncio.sleep(0.5)

    # ------------------------------------------------------------------ #
    # local UI link
    # ------------------------------------------------------------------ #
    def hello(self) -> dict:
        return {"type": "hello", "paired": self.paired, "device_id": self.cfg.get("device_id", ""),
                "server": self.cfg.get("server", ""),
                "connected": bool(self.agent and self.agent.connected.is_set()),
                "task_id": self.task_id, "task_state": self.task_state,
                "permissions": sorted(self.perms.always),
                "canva_connected": self.canva.connected,
                "own_desktop": bool(self.cfg.get("own_desktop", True)),
                # The mouse-corner kill only latches in memory (no STOP file) — live, the
                # app showed "Kill switch off" while every action was being refused.
                "kill_switch": self.safety.engaged or
                (self.safety.check_kill() if self.safety.stop_file.exists() else "")}

    async def emit(self, event: dict) -> None:
        dead = []
        data = json.dumps(event, default=str)
        for ws in list(self.clients):
            try:
                await ws.send(data)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    async def _ui_handler(self, ws) -> None:
        from urllib.parse import parse_qs, urlparse
        path = getattr(getattr(ws, "request", None), "path", "") or ""
        tok = parse_qs(urlparse(path).query).get("token", [""])[0]
        if not secrets.compare_digest(tok, self.token):
            await ws.close(code=1008, reason="bad token")
            return
        self.clients.add(ws)
        await ws.send(json.dumps(self.hello(), default=str))
        # Re-show anything still waiting for the user (the window was reopened).
        for rid, (exe, _fut) in list(self._perm_requests.items()):
            await ws.send(json.dumps({"type": "permission_request", "id": rid, "exe": exe,
                                      "title": ""}))
        try:
            async for raw in ws:
                if isinstance(raw, (bytes, bytearray)):
                    # Mic audio for the voice stream (only the window that opened it).
                    if self.voice is not None and self._voice_ws is ws:
                        await self.voice.audio(bytes(raw))
                    continue
                try:
                    m = json.loads(raw)
                    if str(m.get("type", "")).startswith("voice_"):
                        await self._voice_command(ws, m)
                    else:
                        await self._command(m)
                except Exception as e:                     # never kill the link
                    log.exception("command failed")
                    await self.emit({"type": "error", "message": str(e)[:300]})
        finally:
            self.clients.discard(ws)
            if self._voice_ws is ws:
                await self._voice_stop()

    # ------------------------------------------------------------------ voice
    async def _voice_command(self, ws, m: dict) -> None:
        t = m.get("type")
        if t == "voice_start":
            if not self.cfg.get("token"):
                await ws.send(json.dumps({"type": "voice", "event": {
                    "type": "error", "message": "pair Zoro with the server first"}}))
                return
            if self.voice is not None and self._voice_ws is not ws:
                await self._voice_stop()
            if self.voice is None:
                from .voice_relay import VoiceRelay

                async def to_ui(data) -> None:
                    try:
                        await ws.send(data if isinstance(data, bytes) else
                                      json.dumps(data, default=str))
                    except Exception:
                        pass
                self.voice = VoiceRelay(self.cfg["server"], self.cfg["token"],
                                        self.cfg.get("device_id", ""), to_ui,
                                        on_event=self._voice_event)
                self._voice_ws = ws
            try:
                await self.voice.start()
                await self._voice_sync()
            except Exception as e:
                self.voice, self._voice_ws = None, None
                await ws.send(json.dumps({"type": "voice", "event": {
                    "type": "error", "message": f"voice connection failed: {e}"[:200]}}))
        elif t == "voice_stop":
            await self._voice_stop()
        elif t == "voice_ctl" and self.voice is not None:
            await self.voice.control(m.get("msg") or {})

    async def _voice_sync(self) -> None:
        """Let voice control what the APP is doing: stop / pause / status on a typed task,
        and answer an open permission prompt by voice."""
        if self.voice is None:
            return
        # The window streams only after "Hey Zoro" / Talk: everything said is for Zoro.
        await self.voice.control({"type": "engaged", "on": True})
        if self.task_id and self.task_state not in TERMINAL:
            await self.voice.control({"type": "follow", "task_id": self.task_id})
        await self._voice_prompt()

    async def _voice_prompt(self) -> None:
        if self.voice is None:
            return
        exe = next((x for x, _f in self._perm_requests.values()), "")
        if exe:
            name = APP_NAMES.get(exe.lower(), exe.rsplit(".", 1)[0])
            await self.voice.control({"type": "local_prompt", "active": True,
                                      "text": f"May I use {name}? Say yes, always, or no."})
        else:
            await self.voice.control({"type": "local_prompt", "active": False})

    async def _voice_stop(self) -> None:
        v, self.voice, self._voice_ws = self.voice, None, None
        if v is not None:
            await v.stop()

    async def _voice_event(self, ev: dict) -> None:
        """A task the user started BY VOICE runs on this desktop: show it in the app like a
        typed one (steps, approvals, result, Stop). A spoken answer to the app's permission
        prompt is applied here (the server only recognised the words)."""
        if ev.get("type") == "local_answer":
            rid = next(iter(self._perm_requests), "")
            if rid:
                self._decide_permission(rid, str(ev.get("decision", "deny")))
                await self.emit({"type": "permission_decided", "id": rid,
                                 "decision": ev.get("decision"), "via": "voice"})
            return
        tid = ""
        if ev.get("type") == "task_event":
            tid = str((ev.get("event") or {}).get("task_id") or "")
        elif ev.get("type") == "ready":
            tid = str(ev.get("task_id") or "")
        if tid and tid != self.task_id and (not self.task_id or self.task_state in TERMINAL):
            await self.adopt_task(tid)

    async def converse(self, text: str, mid_task: bool = False) -> None:
        """Typed input goes into the SAME conversation as speech (the server's session for
        this PC): its brain decides — chat, start, correct, answer, replace … — with the
        conversation so far. An older server without it: start a task as before."""
        if not text:
            return
        if not self.paired:
            raise RuntimeError("not paired with a server yet")
        from .voice_relay import session_id
        reason = ""
        if not mid_task:
            # A new message from the user is a fresh start — reset BEFORE the server can
            # start a task (it acts at once; resetting after would wipe a Deny the user
            # gave meanwhile). Same as start_task.
            reason = self.safety.engaged or (self.safety.check_kill()
                                             if self.safety.stop_file.exists() else "")
            if reason:
                self.safety.reset_kill()
                self.safety.log({"event": "kill_switch_reset", "reason": "new message"})
                await self.emit(self.hello())
            self.perms.new_task()
            self._denied.clear()
            self._sync_allowed()
            if self.desktop is not None:
                self.desktop.target_hwnd = 0
                self.desktop.web_active = False
        try:
            r = await self._api("POST", f"/v1/voice/{session_id(self.cfg['device_id'])}/turns",
                                {"text": text[:2000], "device_id": self.cfg["device_id"]})
        except RuntimeError as e:
            if not mid_task and any(c in str(e) for c in ("404", "405", "422")):
                return await self.start_task(text)
            raise
        tid, intent = str(r.get("task_id") or ""), str(r.get("intent") or "")
        new = intent in ("new_task", "replace") and tid and (
            tid != self.task_id or self.task_state in TERMINAL)
        if new:
            await self.adopt_task(tid, shown=text, reset=mid_task)
            if reason:
                await self.emit({"type": "step", "task_id": tid, "kind": "note",
                                 "text": f"Kill switch was on ({reason}); released because you "
                                         "started a new task."})
        await self.emit({"type": "reply", "you": text, "text": str(r.get("reply") or ""),
                         "intent": intent, "task_id": tid, "new_task": bool(new),
                         "mid_task": mid_task})

    async def adopt_task(self, task_id: str, shown: str | None = None,
                         reset: bool = True, via: str = "") -> None:
        try:
            t = await self._api("GET", f"/v1/tasks/{task_id}")
        except Exception as e:
            log.info("adopt %s failed: %s", task_id, e)
            return
        if t.get("state") in TERMINAL and shown is None:
            return
        # A NEW spoken request is the same "carry on" as a typed one: release a kill switch
        # left from the previous task (live: every voice task was stopped at its first
        # action by a STOP file from an earlier, cancelled task).
        if reset:
            reason = self.safety.engaged or (self.safety.check_kill()
                                             if self.safety.stop_file.exists() else "")
            if reason:
                self.safety.reset_kill()
                self.safety.log({"event": "kill_switch_reset", "reason": "new task by voice"})
                await self.emit(self.hello())
            self.perms.new_task()
            self._denied.clear()
            self._sync_allowed()
        # Typed and already done (the fast lane can finish in a second): follow it anyway —
        # the first catch-up shows the result.
        state = t.get("state", "RUNNING")
        self.task_id, self.task_state = task_id, ("RUNNING" if state in TERMINAL else state)
        self._elsewhere = ""
        if reset and self.desktop is not None:
            self.desktop.target_hwnd = 0         # start from the overview, not the foreground
            self.desktop.web_active = False
        prompt = t.get("prompt", "")
        await self.emit({"type": "task", "task_id": task_id, "state": self.task_state,
                         "prompt": shown or prompt, "understood": prompt if shown and
                         shown.strip() != prompt.strip() else "",
                         "via": via or ("typed" if shown is not None else "voice")})
        if self._events_task:
            self._events_task.cancel()
        self._events_task = asyncio.create_task(self._follow(task_id))

    async def _command(self, m: dict) -> None:
        t = m.get("type")
        if t == "pair":
            await self.pair(m.get("server", ""), m.get("code", ""))
            await self.emit(self.hello())
        elif t == "login":
            await self.login(m.get("server", ""), str(m.get("username", "")),
                             str(m.get("password", "")))
            await self.emit(self.hello())
        elif t == "logout":
            await self.logout()
            await self.emit(self.hello())
        elif t == "start_task":
            files = [str(f) for f in (m.get("files") or []) if f][:10]
            if files:
                await self.start_with_files(str(m.get("prompt", "")).strip(), files)
            else:
                await self.converse(str(m.get("prompt", "")).strip())
        elif t == "stop":
            await self.stop_task()
        elif t == "permission":
            self._decide_permission(m.get("id", ""), m.get("decision", "deny"))
        elif t == "camera_result":
            self._camera_result(m)
        elif t == "approval":
            await self.agent.approve(m.get("task_id") or self.task_id, bool(m.get("approved")),
                                     "decided in the Zoro desktop app")
        elif t == "answer":
            await self.agent.answer(m.get("task_id") or self.task_id, str(m.get("text", "")))
        elif t == "resume":
            self.agent.resume()
        elif t == "guide":
            # Typed while a task runs: the conversational brain decides (an instruction for
            # it, a different request, volume, a question…), same as when it's said.
            text = str(m.get("text") or "").strip()
            if text:
                await self.converse(text, mid_task=True)
        elif t in ("voiceprint_add", "voiceprint_clear", "voiceprint_status"):
            # "Only my voice": the server turns each clip into a voiceprint (keeps no audio).
            try:
                if t == "voiceprint_add":
                    r = await self._api("POST", "/v1/voice/voiceprint",
                                        {"pcm_b64": str(m.get("pcm_b64") or "")})
                elif t == "voiceprint_clear":
                    await self._api("DELETE", "/v1/voice/voiceprint")
                    r = {"clips": 0}
                else:
                    r = await self._api("GET", "/v1/voice/voiceprint")
                await self.emit({"type": "voiceprint", "clips": int(r.get("clips") or 0)})
            except Exception as ex:
                await self.emit({"type": "error", "message": f"voice training: {ex}"[:200]})
        elif t == "canva_connect":
            await self.emit({"type": "canva", "state": "signing_in"})
            err = await self.canva.connect()
            await self.emit({"type": "canva", "state": "error" if err else "connected",
                             "message": err})
            await self.emit(self.hello())
        elif t == "canva_disconnect":
            self.canva.disconnect()
            await self.emit(self.hello())
        elif t == "kill":
            self.safety.stop_file.parent.mkdir(parents=True, exist_ok=True)
            self.safety.stop_file.touch()
            self.safety.check_kill()
            await self.stop_task()
            await self.emit(self.hello())
        elif t == "reset_kill":
            self.safety.reset_kill()
            await self.emit(self.hello())
        elif t == "feedback":
            tid = str(m.get("task_id") or self.task_id)
            if tid:
                r = await self._api("POST", f"/v1/tasks/{tid}/feedback",
                                    {"worked": bool(m.get("worked"))})
                await self.emit({"type": "feedback_ack", "task_id": tid,
                                 "note": r.get("note", "")})
        elif t == "set_own_desktop":
            # Web tasks on Zoro's own virtual desktop (on) or on the user's screen (off).
            on = bool(m.get("on"))
            self.cfg["own_desktop"] = on
            self._save_cfg()
            web = self.desktop.web if self.desktop is not None else None
            if web is not None:
                await self.desktop.run(web.set_own_desktop, on)
            await self.emit(self.hello())
        elif t == "zoro_desktop":
            # "Show Zoro's desktop" / "Back to my desktop" (watch what it's doing).
            web = self.desktop.web if self.desktop is not None else None
            if web is None:
                raise RuntimeError("Zoro's browser isn't set up (web mode is off)")
            r = await self.desktop.run(web.show_desktop, bool(m.get("show")))
            if not r.get("ok"):
                raise RuntimeError(r.get("error") or "couldn't switch desktops")
            await self.emit({"type": "zoro_desktop", "watching": r.get("watching", False)})
        elif t == "chrome_profiles":
            await self.emit({"type": "chrome_profiles", "profiles": chrome_profiles(),
                             "current": self.cfg.get("chrome_profile", "")})
        elif t == "set_chrome_profile":
            d = str(m.get("dir", ""))
            if d and d not in {p["dir"] for p in chrome_profiles()}:
                raise RuntimeError(f"unknown Chrome profile {d!r}")
            self.cfg["chrome_profile"] = d
            self._save_cfg()
            if self.desktop is not None:
                cmd = default_apps(d).get("chrome")
                if cmd:
                    self.desktop.apps["chrome"] = cmd
                self.desktop._launched.pop("chrome", None)   # that window is the old profile
            await self.emit({"type": "chrome_profiles", "profiles": chrome_profiles(),
                             "current": d})
        elif t == "permissions_list":
            await self.emit({"type": "permissions", "always": sorted(self.perms.always)})
        elif t == "permission_revoke":
            self.perms.revoke(str(m.get("exe", "")))
            self._sync_allowed()
            await self.emit({"type": "permissions", "always": sorted(self.perms.always)})

    # ------------------------------------------------------------------ #
    # tasks
    # ------------------------------------------------------------------ #
    async def _api(self, method: str, path: str, body: dict | None = None) -> dict:
        import httpx
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.request(method, self.cfg["server"] + path, json=body,
                                headers={"Authorization": f"Bearer {self.cfg['token']}"})
        if r.status_code >= 400:
            raise RuntimeError(f"server said {r.status_code}: {r.text[:200]}")
        return r.json()

    def download_upload(self, fid: str, folder: Path) -> Path:
        """Fetch a document the user sent from their phone (runs in a worker thread)."""
        import re as _re

        import httpx
        if not _re.match(r"^[A-Za-z0-9_-]{16,64}$", fid or ""):
            raise ValueError("bad file id")
        with httpx.Client(timeout=60, follow_redirects=False) as c:
            r = c.get(f"{self.cfg['server'].rstrip('/')}/v1/files/{fid}",
                      headers={"Authorization": f"Bearer {self.cfg['token']}"})
        if r.status_code != 200:
            raise RuntimeError(f"server said {r.status_code}")
        if len(r.content) > 25 * 1024 * 1024:
            raise RuntimeError("file too large")
        m = _re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', r.headers.get("content-disposition", ""))
        from urllib.parse import unquote
        from .claudecode import _safe_name
        name = _safe_name(unquote(m.group(1)) if m else "attachment")
        folder.mkdir(parents=True, exist_ok=True)
        dst = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{name}"
        dst.write_bytes(r.content)
        return dst

    async def _tool_progress(self, text: str) -> None:
        job = self._job or self.task_id
        cc = getattr(self.local_tools, "_claude", None)
        track = cc.track.snapshot() if cc is not None and cc.track.stages else None
        if job and job == self.task_id:
            await self.emit({"type": "step", "task_id": job, "kind": "note",
                             "text": text[:300]})
            if track:
                await self.emit({"type": "track", "task_id": job, **track, "kind": "job"})
        if self._job and self.agent is not None:
            try:                           # the phone (or whoever started it) sees it too
                await self.agent.send({"type": "tool_progress", "task_id": self._job,
                                       "text": text[:300], "track": track})
            except Exception as e:         # noqa: BLE001 — the link dropped; the job goes on
                log.info("progress not sent: %s", e)

    async def _run_job(self, msg: dict, run) -> dict:
        """Claude Code building/deploying for a task. One started elsewhere (the phone) shows
        in this window too: live, the user could not see where a build was running."""
        tid = str(msg.get("task_id") or "")
        if self._job:                      # LocalTools refuses a second job; keep the first's
            return await run()
        self._job = tid
        if tid != self.task_id and (not self.task_id or self.task_state in TERMINAL):
            self._elsewhere = tid
            self.task_id, self.task_state = tid, "RUNNING"
            await self.emit({"type": "task", "task_id": tid, "state": "RUNNING",
                             "prompt": str(msg.get("prompt") or "A project for you"),
                             "understood": "", "via": "elsewhere"})
        elif tid == self._elsewhere == self.task_id:      # its next job: build, then deploy
            self.task_state = "RUNNING"
            await self.emit({"type": "task", "task_id": tid, "state": "RUNNING"})
        res: dict = {"ok": False, "error": "stopped"}
        try:
            res = await run()
            return res
        finally:
            self._job = ""
            if tid == self._elsewhere == self.task_id:
                self.task_state = "COMPLETED" if res.get("ok") else "FAILED"
                await self.emit({"type": "step", "task_id": tid, "kind": "note",
                                 "text": str(res.get("text") or res.get("error") or "")[:1500]})
                await self.emit({"type": "task", "task_id": tid, "state": self.task_state})

    async def start_with_files(self, prompt: str, files: list[str]) -> None:
        """Attached requirement documents (PDF, Word, text): copy them into Zoro's inbox, put
        their text in the task, and start it directly (the conversation turn API takes
        short text only)."""
        from .claudecode import attach
        loop = asyncio.get_running_loop()
        inbox = self.home / "workspace" / "inbox"
        parts, names, budget = [], [], 20000
        for f in files:
            a = await loop.run_in_executor(None, attach, f, inbox)
            if a.get("error"):
                await self.emit({"type": "error", "message": a["error"]})
                continue
            names.append(a["name"])
            text = (a.get("text") or "").strip()
            body = text[:min(12000, budget)]
            budget -= len(body)
            cut = " (cut here — the full file is attached)" if len(body) < len(text) else ""
            parts.append(f"ATTACHED FILE {a['name']} — saved at {a['path']}\n" +
                         (f"CONTENT:\n{body}{cut}" if body else
                          "(its text couldn't be read here; pass the file on to pc.claude)"))
        if not parts:
            return
        ask = prompt or "Analyse the attached requirements and build the project."
        full = (f"{ask}\n\nThe user attached {len(parts)} file(s). For building or reviewing "
                "software, pass the saved paths to pc.claude in `files`.\n\n" +
                "\n\n".join(parts))
        await self.start_task(full, shown=f"{ask}  📎 {', '.join(names)}")

    async def start_task(self, prompt: str, shown: str = "") -> None:
        if not prompt:
            return
        if not self.paired:
            raise RuntimeError("not paired with a server yet")
        reason = self.safety.engaged or (self.safety.check_kill()
                                         if self.safety.stop_file.exists() else "")
        if reason:
            # The user starting a new task from the app is a clear "carry on": release the
            # kill switch (it stopped the PREVIOUS task) and say so, instead of refusing
            # every action of the new one.
            self.safety.reset_kill()
            self.safety.log({"event": "kill_switch_reset", "reason": "new task from the app"})
            await self.emit(self.hello())
        self.perms.new_task()                   # "Allow once" grants end with a task
        self._denied.clear()
        self._sync_allowed()
        if self.desktop is not None:
            self.desktop.target_hwnd = 0         # start from the overview, not the foreground
            self.desktop.web_active = False
        r = await self._api("POST", "/v1/tasks", {"prompt": prompt, "executor": "desktop"})
        self.task_id, self.task_state = r["task_id"], r.get("state", "CREATED")
        self._elsewhere = ""
        await self.emit({"type": "task", "task_id": self.task_id, "state": self.task_state,
                         "prompt": shown or prompt})
        if reason:
            await self.emit({"type": "step", "task_id": self.task_id, "kind": "note",
                             "text": f"Kill switch was on ({reason}); released because you "
                                     "started a new task."})
        if self._events_task:
            self._events_task.cancel()
        self._events_task = asyncio.create_task(self._follow(self.task_id))
        if self.voice is not None:
            await self.voice.control({"type": "follow", "task_id": self.task_id})

    async def stop_task(self) -> None:
        self.local_tools.cancel()               # a running Claude Code build stops too
        for fut in list(self._perm_pending.values()):
            if not fut.done():
                fut.set_result("deny")
        if not self.task_id or self.task_state in TERMINAL:
            return
        # Live: Stop did nothing on a task started elsewhere (the phone, the API) — this used
        # to return here without cancelling it on the server, and computer use carried on.
        # Whoever started it, Stop on the PC it drives stops it: on the server, and here
        # (any further screen action for it is refused at once, even mid-turn).
        self._stopped.add(self.task_id)
        try:
            await self._api("POST", f"/v1/tasks/{self.task_id}/cancel")
        except Exception as e:
            if self.task_id != self._elsewhere:
                await self.emit({"type": "error", "message": f"stop: {e}"})
                return
            log.info("stop: server cancel failed for %s: %s", self.task_id, e)
        # Live: Stop "did nothing" - the server cancelled the task, but the app only learns
        # states from the event stream, which had dropped, so it showed "working" forever.
        # The cancel was accepted: end the task in the app NOW.
        if self._events_task:
            self._events_task.cancel()
        await self._task_event({"kind": "state", "detail": "CANCELLED",
                                "data": {"summary": "Stopped by you."}})

    async def _catch_up(self, task_id: str) -> None:
        """Re-read the task's state from the server (events may have been missed)."""
        try:
            t = await self._api("GET", f"/v1/tasks/{task_id}")
        except Exception as e:
            log.info("catch-up failed: %s", e)
            return
        state = t.get("state", "")
        if state and state != self.task_state and self.task_id == task_id:
            await self._task_event({"kind": "state", "detail": state,
                                    "data": {"summary": t.get("summary") or "",
                                             "error": t.get("error") or ""}})

    async def _follow(self, task_id: str) -> None:
        """Stream the server's events for this task into the app — reconnecting if the
        stream drops, and re-checking the state when it goes quiet, so the app can never
        be left showing a finished/cancelled task as still running."""
        import websockets
        url = self.cfg["server"].replace("https://", "wss://").replace("http://", "ws://")
        delay = 1.0
        while self.task_id == task_id and self.task_state not in TERMINAL:
            try:
                async with websockets.connect(
                        f"{url}/v1/tasks/{task_id}/events",
                        additional_headers={"Authorization": f"Bearer {self.cfg['token']}"}) as ws:
                    delay = 1.0
                    await self._catch_up(task_id)
                    while self.task_state not in TERMINAL:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), FOLLOW_QUIET_S)
                        except asyncio.TimeoutError:
                            await self._catch_up(task_id)       # quiet: did it end?
                            continue
                        ev = json.loads(raw)
                        if ev.get("task_id") == task_id:
                            await self._task_event(ev)
                    return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("task event stream dropped (%s); reconnecting", e)
            if self.task_id != task_id:
                return
            await self._catch_up(task_id)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15.0)

    async def _task_event(self, ev: dict) -> None:
        kind, detail, data = ev.get("kind"), ev.get("detail", ""), ev.get("data") or {}
        if kind == "state":
            is_result = detail in TERMINAL or (
                detail == "WAITING_FOR_USER" and bool(data.get("summary")))
            text = data.get("summary") or data.get("error") or detail.lower()
            key = (self.task_id, detail, text)
            if is_result and key == getattr(self, "_last_result", None):
                # Live: the server re-sent the same result (e.g. after saving a playbook).
                # Re-announcing "WAITING_FOR_USER" made the app show Stop again.
                return
            self.task_state = detail
            await self.emit({"type": "task", "task_id": self.task_id, "state": detail})
            if is_result:
                self._last_result = key
                await self.emit({"type": "result", "task_id": self.task_id, "state": detail,
                                 "text": _clean(text)})
                if detail == "WAITING_FOR_USER":
                    # "Done, please confirm": the answer is delivered and nothing runs any
                    # more. Finished for the app (stop following; Worked/Didn't work still
                    # reach the server by task id).
                    self.task_state = "COMPLETED"
        elif kind == "note" and detail:
            await self.emit({"type": "step", "task_id": self.task_id, "kind": "note",
                             "text": detail})
        elif kind == "tool":
            await self.emit({"type": "step", "task_id": self.task_id, "kind": "tool",
                             "text": detail})
        elif kind == "track" and data.get("stages"):
            await self.emit({"type": "track", "task_id": self.task_id,
                             "stages": data["stages"], "at": data.get("at", 0), "kind": "plan"})

    # ------------------------------------------------------------------ #
    # agent hooks
    # ------------------------------------------------------------------ #
    async def _on_push(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "tool_cancel":                  # Stop pressed on another device
            if self._job and msg.get("task_id") == self._job:
                self.local_tools.cancel()
        elif t == "approval_request":
            await self.emit({"type": "approval_request", "task_id": msg.get("task_id"),
                             "approval_id": msg.get("approval_id"), "title": msg.get("title"),
                             "summary": msg.get("summary"), "reason": msg.get("reason"),
                             "risk_level": msg.get("risk_level", 0), "amount": msg.get("amount"),
                             "code": msg.get("code") or ""})
        elif t == "ask_user":
            await self.emit({"type": "question", "task_id": msg.get("task_id"),
                             "questions": msg.get("questions") or [],
                             "choices": msg.get("choices") or []})
        elif t == "handoff":
            await self.emit({"type": "handoff", "task_id": self.task_id,
                             "summary": msg.get("summary", ""), "reason": msg.get("reason", "")})

    async def _on_screen(self, screen: dict) -> None:
        now = time.monotonic()
        if now - self._last_screen < SCREEN_MIN_INTERVAL_S:
            return
        self._last_screen = now
        await self.emit({"type": "screen", "app": screen.get("app_package", ""),
                         "title": screen.get("activity", ""),
                         "image": screen.get("screenshot_b64")})

    async def _gate(self, action: dict | None) -> str:
        """Before Zoro observes/acts: is the app it would touch allowed? If not, ask."""
        tid = str((action or {}).get("task_id") or "")
        if tid and tid != self.task_id and (not self.task_id or self.task_state in TERMINAL):
            # A task started elsewhere (the phone, the API) is acting on this PC: show and
            # follow it like one typed here (live: its pointer stayed "working" forever,
            # because the app never learned that the task had ended).
            await self.adopt_task(tid, reset=False, via="elsewhere")
        if action is not None:
            ev = {"type": "step", "task_id": self.task_id, "kind": "action",
                  "action": action.get("type"),
                  "text": (action.get("thought") or action.get("type") or "")[:300]}
            try:      # where it lands on screen: the app flies Zoro's pointer there
                point = await self.desktop.run(self.desktop.pointer_target, action)
            except Exception:
                point = None
            if point:
                ev["point"] = point
            await self.emit(ev)
        if action is not None and action.get("type") == "open_app":
            exe = await self.desktop.run(self.desktop.app_for_open, action.get("text") or "")
            title = action.get("text") or exe
        elif action is not None and action.get("type") in ("wait",):
            return ""
        else:
            exe, title = await self.desktop.run(self.desktop.target_app)
        return await self._allow_app(exe, title, getattr(self.agent, "remote_task", False))

    async def _allow_app(self, exe: str, title: str, remote: bool) -> str:
        """'' if Zoro may use this app now, else why not (asks the user on this PC)."""
        if not exe or exe in OWN_EXES:
            return ""
        if self.safety.process_allowed(exe):
            return ""
        if exe in self._denied:
            return f"refused: the user did not allow Zoro to use {exe}"
        if remote:
            # A task from the phone: the user isn't at this PC to answer. App access stays
            # a decision made ON this PC (the server can't grant it), so stop and say how.
            self.safety.log({"event": "remote_needs_permission", "exe": exe})
            return (f"refused: {exe} isn't allowed on this PC yet, and the user is on their "
                    f"phone. Tell them: open the Zoro app on the PC once and allow {exe} "
                    "('Always'), or ask for it when they're at the PC. Don't retry.")
        decision = await self.ask_permission(exe, title)
        if decision in ("once", "always"):
            self.perms.grant(exe, decision)
            self._sync_allowed()
            return ""
        self._denied.add(exe)
        return (f"refused: the user did not allow Zoro to use {exe}"
                if decision == "deny" else
                f"waiting: the user has not answered the permission request for {exe} yet")

    async def ask_permission(self, exe: str, title: str) -> str:
        if not self.clients:
            return "deny"                        # nobody to ask -> not allowed
        if exe in self._perm_pending and not self._perm_pending[exe].done():
            fut = self._perm_pending[exe]        # one prompt per app at a time
        else:
            fut = asyncio.get_running_loop().create_future()
            self._perm_pending[exe] = fut
            rid = uuid.uuid4().hex[:12]
            self._perm_requests[rid] = (exe, fut)
            self.safety.log({"event": "permission_request", "exe": exe})
            await self.emit({"type": "permission_request", "id": rid, "exe": exe,
                             "title": title[:120]})
            await self._voice_prompt()
        try:
            return await asyncio.wait_for(asyncio.shield(fut), PERMISSION_TIMEOUT_S)
        except asyncio.TimeoutError:
            return "timeout"

    # ------------------------------------------------------------------ camera
    # ------------------------------------------------------------------ computer use
    async def computer_action(self, args: dict) -> dict:
        """One action of Claude's computer-use toolset on this PC (the server runs the
        conversation). Same rules as the classic agent: allowlisted apps only (asked here),
        never Zoro's own window, the kill switch, plus approval for payment clicks. Per-app
        permission prompts only if the config sets computer_ask_apps."""
        reason = self.safety.check_kill()
        if reason:
            return {"ok": False, "error": f"kill switch engaged: {reason}", "halt": True}
        if self.desktop is None:
            return {"ok": False, "error": "the desktop isn't ready"}
        from .computer import Computer
        if getattr(self, "_computer", None) is None:
            self._computer = Computer(self.safety, OWN_EXES + tuple(self.cfg.get("own_exes") or ()),
                                      max_width=int(self.cfg.get("computer_width") or 1440))
        c = self._computer
        name = str(args.get("action") or "")
        inp = args.get("input") if isinstance(args.get("input"), dict) else {}
        tid = str(args.get("task_id") or "")
        if tid and tid in self._stopped:
            # Stopped here: never act for it again, and don't re-adopt it as running.
            return {"ok": False, "error": "stopped by the user", "halt": True}
        if tid and tid != self.task_id and (not self.task_id or self.task_state in TERMINAL):
            await self.adopt_task(tid, reset=False, via="elsewhere")
        if tid and getattr(self, "_controlling", "") != tid:
            self._controlling = tid
            await self.emit({"type": "control", "task_id": tid, "on": True})   # app steps aside
        exe, title = await self.desktop.run(c.target_exe, name, inp)
        if exe and exe in OWN_EXES + tuple(self.cfg.get("own_exes") or ()):
            return {"ok": False, "error": "refused: that is Zoro's own window. Switch to the app "
                                          "you need (taskbar, alt+Tab or the Start menu)."}
        if self.cfg.get("computer_ask_apps"):
            # Off by default: the user wants Zoro unrestricted on this PC (payments aside).
            refused = await self._allow_app(exe, title or exe, bool(args.get("remote")))
            if refused:
                return {"ok": False, "error": refused}
        res = await self.desktop.run(c.run, name, inp, bool(args.get("approved")))
        verb = {"left_click": "tap", "double_click": "double_tap", "triple_click": "tap",
                "right_click": "tap", "middle_click": "tap", "type": "type", "key": "key",
                "scroll": "scroll", "left_click_drag": "drag", "mouse_move": "move",
                "hold_key": "key"}.get(name)
        if verb:                                      # the app's timeline + Zoro's pointer
            what = str(args.get("note") or "") or (
                f"'{str(inp.get('text') or '')[:60]}'" if name in ("type", "key", "hold_key") else "")
            ev = {"type": "step", "task_id": self.task_id, "kind": "action", "action": verb,
                  "text": what[:300]}
            if res.get("point"):
                ev["point"] = res["point"]
            await self.emit(ev)
        res.pop("point", None)
        return res

    async def camera_capture(self, args: dict) -> dict:
        """Photo/video from this PC's webcam. The Zoro window opens the camera only for this
        request, shows the live preview and a countdown, and hands back the file; it's saved
        under Pictures\\Zoro. Nothing leaves the PC."""
        mode = "video" if str(args.get("mode", "photo")).lower() == "video" else "photo"
        delay = max(0, min(30, int(args.get("delay_s", 3) or 0)))
        duration = max(1, min(60, int(args.get("duration_s", 10) or 10))) if mode == "video" else 0
        if not self.clients:
            return {"ok": False, "error": "the Zoro window isn't open, so the camera can't be used"}
        if self._camera_pending:
            return {"ok": False, "error": "the camera is already taking a capture"}
        rid = uuid.uuid4().hex[:12]
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._camera_pending[rid] = fut
        self.safety.log({"event": "camera_capture", "mode": mode, "delay_s": delay,
                         "duration_s": duration})
        try:
            await self.emit({"type": "camera_capture", "id": rid, "mode": mode,
                             "delay_s": delay, "duration_s": duration})
            res = await asyncio.wait_for(fut, delay + duration + 45)
        except asyncio.TimeoutError:
            await self.emit({"type": "camera_cancel", "id": rid})
            return {"ok": False, "error": "the camera didn't respond"}
        finally:
            self._camera_pending.pop(rid, None)
        if not res.get("ok"):
            return {"ok": False, "error": str(res.get("error") or "capture failed")[:200]}
        try:
            data = base64.b64decode(str(res.get("data", "")), validate=True)
        except (ValueError, TypeError):
            return {"ok": False, "error": "the capture came back unreadable"}
        if not data:
            return {"ok": False, "error": "the capture was empty"}
        ext = {"image/jpeg": "jpg", "image/png": "png", "video/webm": "webm",
               "video/mp4": "mp4"}.get(str(res.get("mime", "")).split(";")[0],
                                       "jpg" if mode == "photo" else "webm")
        folder = self.camera_dir
        folder.mkdir(parents=True, exist_ok=True)
        stem = f"zoro-{time.strftime('%Y%m%d-%H%M%S')}"
        path, n = folder / f"{stem}.{ext}", 1
        while path.exists():                       # two captures in the same second
            n += 1
            path = folder / f"{stem}-{n}.{ext}"
        path.write_bytes(data)
        what = "photo" if mode == "photo" else f"{duration}-second video"
        # The short name only: the full path carries the Windows user name to the server.
        return {"ok": True, "text": f"Took a {what}; saved to Pictures\\Zoro\\{path.name}"}

    def _camera_result(self, m: dict) -> None:
        fut = self._camera_pending.get(str(m.get("id", "")))
        if fut is not None and not fut.done():
            fut.set_result(m)

    def _decide_permission(self, rid: str, decision: str) -> None:
        entry = self._perm_requests.pop(rid, None)
        if entry is None:
            return
        exe, fut = entry
        decision = decision if decision in ("once", "always", "deny") else "deny"
        self.safety.log({"event": "permission_decision", "exe": exe, "decision": decision})
        if decision in ("once", "always"):
            self.perms.grant(exe, decision)
            self._sync_allowed()
            self._denied.discard(exe)
        if not fut.done():
            fut.set_result(decision)
        self._perm_pending.pop(exe, None)
        if self.voice is not None:
            asyncio.ensure_future(self._voice_prompt())


def _clean(s: str) -> str:
    import re
    s = re.sub(r"^\[(OK|PAUSED|UNVERIFIED)\]\s*", "", s or "")
    return s.replace("Completed and verified: ", "").replace(
        "Reached the boundary (unverified): ", "")


async def serve(port: int, token: str, home: Path, input_mode: str = "mouse") -> None:
    eng = Engine(home=home, port=port, token=token, input_mode=input_mode)
    real_port = await eng.start()
    print(f"ENGINE_READY {real_port}", flush=True)     # the Electron app waits for this
    try:
        await asyncio.Future()
    finally:
        await eng.stop()
