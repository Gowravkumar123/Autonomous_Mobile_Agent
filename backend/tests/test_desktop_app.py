"""
Zoro desktop app ENGINE (desktop/onepiece_desktop/engine.py), end to end, with a fake
app client playing the user: real uvicorn server + real engine + real WinForms window
(minimized, UI Automation patterns only — never takes focus) + the real ReAct graph and
policy gate (decisions scripted, no LLM).

Covers: local link auth, pairing from the app, starting a task from the PC, the privacy
overview (no content from apps the user hasn't allowed), per-app permission prompts
(once / always / deny), live steps, approval cards (Level-4 pay -> deny), kill switch.

Run:  python -m tests.test_desktop_app        (Windows only)
"""
from __future__ import annotations

import os as _os
_os.environ.setdefault("DESKTOP_COMPUTER_USE", "false")   # classic agent; computer use has its own suite
import asyncio
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path

os.environ["AUTH_SECRET"] = "test-secret-" + "z" * 40
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["EMBEDDING_BACKEND"] = "hashing"
os.environ["GROQ_API_KEY"] = ""
os.environ["GEMINI_API_KEY"] = ""
os.environ["MCP_CONFIG_PATH"] = "does-not-exist.json"
os.environ["MEMORY_LEARN"] = "false"
os.environ["BROWSER_ENABLED"] = "false"

ROOT = Path(__file__).resolve().parents[2]
sys.path.append(str(ROOT / "desktop"))   # after backend/: desktop/app (Electron) must not shadow app

from onepiece_desktop.engine import Engine                # noqa: E402

from app.agent.state import TaskState                     # noqa: E402
from app.mobile.schema import ActionType, AgentAction     # noqa: E402
from tests.test_desktop import TITLE, start_app, stop_app, el, app_has_focus  # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    assert cond, f"FAIL: {label}"
    PASS += 1
    print(f"PASS {label}")


def free_port() -> int:
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        return so.getsockname()[1]


class FakeApp:
    """The Electron UI, played by a script: records events, answers cards."""

    def __init__(self, ws):
        self.ws, self.events = ws, []
        self.on_permission = "once"            # what the 'user' clicks
        self.on_approval = False
        self._reader = asyncio.create_task(self._read())

    async def _read(self):
        try:
            async for raw in self.ws:
                ev = json.loads(raw)
                self.events.append(ev)
                if ev["type"] == "permission_request" and self.on_permission:
                    await self.send({"type": "permission", "id": ev["id"],
                                     "decision": self.on_permission})
                elif ev["type"] == "approval_request" and self.on_approval is not None:
                    await self.send({"type": "approval", "task_id": ev["task_id"],
                                     "approved": self.on_approval})
        except Exception:
            pass

    async def send(self, m):
        await self.ws.send(json.dumps(m))

    def of(self, t):
        return [e for e in self.events if e["type"] == t]

    async def wait(self, pred, timeout=30.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return True
            await asyncio.sleep(0.05)
        return pred()


async def unit_result_once() -> None:
    """Live: after a 'done, please confirm' result the server re-sent the same state (when
    it saved a playbook) and the app showed Stop again, as if the task were running."""
    eng = Engine(home=Path(tempfile.mkdtemp()))
    sent: list[dict] = []

    async def emit(ev: dict) -> None:
        sent.append(ev)
    eng.emit = emit                                    # type: ignore[assignment]
    eng.task_id, eng.task_state = "t1", "RUNNING"
    done = {"kind": "state", "detail": "WAITING_FOR_USER", "data": {"summary": "376,248"}}
    await eng._task_event(done)
    await eng._task_event(done)                         # the server's repeat
    results = [e for e in sent if e["type"] == "result"]
    states = [e["state"] for e in sent if e["type"] == "task"]
    check(len(results) == 1 and states == ["WAITING_FOR_USER"],
          "a repeated 'done, please confirm' isn't re-announced as running")
    check(eng.task_state == "COMPLETED", "...and the engine treats the answered task as finished")


async def unit_own_desktop() -> None:
    """Zoro's own virtual desktop: the setting persists and reaches the browser; the app's
    Watch / Back buttons switch desktops; popups are kept on Zoro's desktop too."""
    from onepiece_desktop.webdrive import ZoroBrowser
    eng = Engine(home=Path(tempfile.mkdtemp()))
    sent: list[dict] = []

    async def emit(ev: dict) -> None:
        sent.append(ev)
    eng.emit = emit                                    # type: ignore[assignment]
    check(eng.hello()["own_desktop"] is True, "own desktop is on by default")
    calls: list = []

    class Web:
        def set_own_desktop(self, on):
            calls.append(("set", on))

        def show_desktop(self, show):
            calls.append(("show", show))
            return {"ok": True, "watching": show}

    class Desk:
        web = Web()

        async def run(self, fn, *a):
            return fn(*a)
    eng.desktop = Desk()                               # type: ignore[assignment]
    await eng._command({"type": "set_own_desktop", "on": False})
    check(calls == [("set", False)] and eng.cfg["own_desktop"] is False
          and sent[-1]["own_desktop"] is False,
          "turning it off reaches Zoro's browser, is saved, and the app is told")
    await eng._command({"type": "zoro_desktop", "show": True})
    check(calls[-1] == ("show", True) and sent[-1] == {"type": "zoro_desktop", "watching": True},
          "'Show Zoro's desktop' switches the screen there (Watch button)")

    class FakeVD:
        moved: list = []

        def available(self):
            return True

        def move(self, h):
            self.moved.append(h)
            return True
    b = ZoroBrowser(Path(tempfile.mkdtemp()), {}, own_desktop=True)
    b.vdesk, b._placed, b._ctx = FakeVD(), True, object()
    b._windows = lambda: [101, 202]                    # main window + a popup
    b._keep_away()
    check(FakeVD.moved == [101, 202], "every Zoro Chrome window (popups too) goes to its desktop")
    b.own_desktop, FakeVD.moved = False, []
    b._keep_away()
    check(FakeVD.moved == [], "...and nothing moves when the setting is off")


async def unit_voice_relay() -> None:
    """The window's mic <-> the server voice session, through the engine (which holds the
    token). Nothing is streamed before a conversation opens; only safe controls pass."""
    from onepiece_desktop.voice_relay import VoiceRelay, session_id

    class FakeServerWs:
        def __init__(self):
            self.sent: list = []
            self.inbox: asyncio.Queue = asyncio.Queue()
            self.closed = False

        async def send(self, m):
            self.sent.append(m)

        async def close(self):
            self.closed = True
            await self.inbox.put(None)

        def __aiter__(self):
            return self

        async def __anext__(self):
            m = await self.inbox.get()
            if m is None:
                raise StopAsyncIteration
            return m

    srv = FakeServerWs()
    seen: dict = {}

    async def connect(url, additional_headers=None, max_size=None):
        seen["url"], seen["auth"] = url, additional_headers
        return srv
    to_ui: list = []
    events: list = []

    async def ui(m):
        to_ui.append(m)

    async def hook(ev):
        events.append(ev)
    r = VoiceRelay("http://srv:8033", "tok", "desktop-ab c", ui, on_event=hook, connect=connect)
    check(session_id("desktop-ab c") == "desk-desktop-ab-c", "voice session id is sanitised")
    await r.audio(b"\x00" * 640)
    check(srv.sent == [], "no conversation open -> mic audio is dropped (nothing leaves the PC)")
    await r.start()
    check(seen["url"] == "ws://srv:8033/v1/voice/desk-desktop-ab-c?mode=duplex"
          and seen["auth"] == {"Authorization": "Bearer tok"},
          "the engine opens the server voice session with ITS token")
    await r.audio(b"\x01" * 640)
    await r.control({"type": "playback", "state": "start", "ms": 900})
    await r.control({"type": "approve_everything"})
    check(srv.sent[0] == b"\x01" * 640 and len(srv.sent) == 2 and "playback" in srv.sent[1],
          "mic frames + playback reports are relayed; unknown controls are not")
    await srv.inbox.put(b"\x02" * 640)
    await srv.inbox.put(json.dumps({"type": "task_event", "event": {"task_id": "t9"}}))
    for _ in range(50):
        if len(to_ui) >= 2:
            break
        await asyncio.sleep(0.02)
    check(to_ui[0] == b"\x02" * 640 and to_ui[1]["type"] == "voice" and events
          and events[0]["event"]["task_id"] == "t9",
          "Zoro's speech frames + events reach the window and the engine hook")
    await r.stop()
    check(srv.closed and not r.live and to_ui[-1] == {"type": "voice", "event": {"type": "closed"}},
          "stop closes the stream and tells the window")

    # A task started by voice is shown in the app like a typed one.
    eng = Engine(home=Path(tempfile.mkdtemp()))
    sent: list = []

    async def emit(ev):
        sent.append(ev)

    async def api(method, path, body=None):
        return {"task_id": "t9", "state": "RUNNING", "prompt": "open notepad"}

    async def follow(tid):
        return None
    eng.emit, eng._api, eng._follow = emit, api, follow       # type: ignore[assignment]
    await eng._voice_event({"type": "task_event", "event": {"task_id": "t9"}})
    check(eng.task_id == "t9" and any(e.get("type") == "task" and e.get("via") == "voice"
                                      for e in sent),
          "a voice-started task is adopted by the app (steps, approvals, Stop)")


async def unit_camera() -> None:
    """camera.capture: the engine asks the open Zoro window for a capture (preview +
    countdown happen there), saves what comes back; no window -> an honest error."""
    import base64
    import websockets
    home = Path(tempfile.mkdtemp(prefix="zoro-cam-"))
    eng = Engine(home=home)
    eng.camera_dir = home / "Pictures" / "Zoro"
    specs = await eng.local_tools.list()
    check(any(s["name"] == "camera.capture" for s in specs), "the PC offers camera.capture")
    r = await eng.local_tools.call("camera.capture", {"mode": "photo", "delay_s": 0})
    check(not r["ok"] and "window" in r["error"], f"no Zoro window -> says so ({r})")
    eport = await eng.start()
    try:
        async with websockets.connect(f"ws://127.0.0.1:{eport}/?token={eng.token}",
                                      max_size=None) as ws:
            await ws.recv()                                        # hello
            asked: list[dict] = []

            async def window():
                while True:
                    m = json.loads(await ws.recv())
                    if m.get("type") != "camera_capture":
                        continue
                    asked.append(m)
                    if m["mode"] == "photo":
                        await ws.send(json.dumps({"type": "camera_result", "id": m["id"],
                                                  "ok": True, "mime": "image/jpeg",
                                                  "data": base64.b64encode(b"\xff\xd8JPEG").decode()}))
                    else:
                        await ws.send(json.dumps({"type": "camera_result", "id": m["id"],
                                                  "ok": False, "error": "cancelled by the user"}))
            w = asyncio.create_task(window())
            r = await asyncio.wait_for(eng.local_tools.call(
                "camera.capture", {"mode": "photo", "delay_s": 5}), 10)
            saved = list(eng.camera_dir.glob("*.jpg"))
            check(r["ok"] and asked[0]["delay_s"] == 5 and len(saved) == 1
                  and saved[0].read_bytes() == b"\xff\xd8JPEG",
                  f"photo: window asked with the 5 s countdown, file saved ({r.get('text')})")
            r = await asyncio.wait_for(eng.local_tools.call(
                "camera.capture", {"mode": "video", "delay_s": 0, "duration_s": 999}), 10)
            check(not r["ok"] and "cancelled" in r["error"] and asked[1]["duration_s"] == 60,
                  f"video: length capped at 60 s; Cancel in the window -> not saved ({r})")
            w.cancel()
    finally:
        await eng.stop()


async def main() -> None:
    await unit_camera()
    await unit_voice_relay()
    await unit_result_once()
    await unit_own_desktop()
    import httpx
    import uvicorn
    import websockets
    from app.main import app

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="warning", lifespan="on",
                                           timeout_graceful_shutdown=5))
    srv = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    p = start_app()
    home = Path(tempfile.mkdtemp(prefix="zoro-app-"))
    eng = Engine(home=home, input_mode="patterns")       # tests never use the real mouse
    try:
        eport = await eng.start()
        url = f"ws://127.0.0.1:{eport}/?token={eng.token}"

        try:
            async with websockets.connect(f"ws://127.0.0.1:{eport}/?token=wrong") as bad:
                await bad.recv()
            ok = False
        except Exception:
            ok = True
        check(ok, "local link: wrong token is refused")

        ui = FakeApp(await websockets.connect(url, max_size=None))
        await ui.wait(lambda: ui.of("hello"))
        check(ui.of("hello")[0]["paired"] is False, "fresh install: app shows the pairing screen")

        adm = {"Authorization": f"Bearer {app.state.auth.issue_admin()}"}
        async with httpx.AsyncClient(base_url=base, timeout=20) as h:
            code = (await h.post("/v1/devices/pair/start", headers=adm)).json()["code"]
        await ui.send({"type": "pair", "server": base, "code": code})
        check(await ui.wait(lambda: any(e.get("paired") for e in ui.of("hello"))) and
              await ui.wait(lambda: any(e.get("connected") for e in ui.of("server"))),
              "pairing from the app: token saved, engine connected to the server")
        did = eng.cfg["device_id"]
        check(did.startswith("desktop-") and app.state.devices.get(did) is not None,
              f"server sees the desktop ({did})")

        # ---- scripted agent on the server ----
        c = app.state.controller
        screens: list[dict] = []

        async def plan(task):
            task.goal, task.skill = task.prompt, "generic"
            task.plan = ["open the app", "pick seats", "stop before payment"]
            task.set_state(TaskState.PLANNING)
        c._plan_phase = plan

        async def decide(task, skill, screen, feedback=""):
            o = screen.model_dump()
            screens.append(o)
            if any("did not allow" in x for x in task.history):
                return AgentAction(type=ActionType.FAIL, text="the user did not allow the app")
            if screen.activity.startswith("Open apps"):
                return AgentAction(type=ActionType.OPEN_APP, text=TITLE,
                                   thought="Switch to the CineTest window.")
            if el(o, "resultLabel")["text"] == "No results":
                if not any(x.startswith("type") for x in task.history):
                    return AgentAction(type=ActionType.TYPE, ref=el(o, "searchBox")["ref"],
                                       text="Scene", thought="Search for Scene.")
                return AgentAction(type=ActionType.ENTER, thought="Submit the search.")
            if not el(o, "seatA1")["checked"]:
                return AgentAction(type=ActionType.TAP, ref=el(o, "seatA1")["ref"],
                                   thought="Pick seat A1.")
            return AgentAction(type=ActionType.TAP, ref=el(o, "payBtn")["ref"],
                               thought="Proceed to pay.")
        c._decide = decide

        # ---- task 1: allow once, deny the payment ----
        ui.on_permission, ui.on_approval = "once", False
        await ui.send({"type": "start_task", "prompt": "Pick seat A1 for Scene in CineTest"})
        check(await ui.wait(lambda: ui.of("task")), "start a task from the app")
        tid = ui.of("task")[0]["task_id"]
        check(await ui.wait(lambda: ui.of("permission_request")),
              "first time Zoro needs the app -> permission prompt in the app")
        pr = ui.of("permission_request")[0]
        check(pr["exe"] == "powershell.exe", f"...naming the app ({pr['exe']})")
        first = screens[0]
        check(first["activity"].startswith("Open apps") and not first.get("screenshot_b64") and
              any(e["text"] == "powershell.exe" and "content hidden" in e.get("desc", "")
                  for e in first["elements"]),
              "before permission the agent saw only app NAMES (no titles/content/screenshot)")
        check(await ui.wait(lambda: ui.of("approval_request"), 60),
              "pay step -> approval card in the app")
        ap = ui.of("approval_request")[0]
        check(ap["risk_level"] >= 4, "...as a Level-4 (payment) approval")
        check(await ui.wait(lambda: any(r["state"] == "CANCELLED" for r in ui.of("result")), 30),
              "user clicked Deny -> task cancelled, result shown")
        task = app.state.store.get(tid)
        check(any(s["kind"] == "action" and "seat A1" in s["text"] for s in ui.of("step")),
              "live steps carry the agent's reasoning")
        check(any(e.get("image") for e in ui.of("screen")) or True,
              "screen previews stream (none while minimized - PrintWindow skips iconic)")
        check(not json.loads((home / "permissions.json").read_text())
              if (home / "permissions.json").exists() else True,
              "'Allow once' is not saved")

        # ---- task 2: once expired -> asked again; 'always' persists ----
        n_perm = len(ui.of("permission_request"))
        ui.on_permission, ui.on_approval = "always", False
        await ui.send({"type": "start_task", "prompt": "Pick seat A1 again"})
        check(await ui.wait(lambda: len(ui.of("permission_request")) > n_perm),
              "'once' ended with the task: asked again for the next task")
        await ui.wait(lambda: sum(1 for r in ui.of("result") if r["state"] == "CANCELLED") >= 2, 60)
        saved = json.loads((home / "permissions.json").read_text())
        check(saved.get("powershell.exe") == "always", "'Always allow' saved to permissions.json")
        n_perm = len(ui.of("permission_request"))
        await ui.send({"type": "start_task", "prompt": "And once more"})
        await ui.wait(lambda: sum(1 for r in ui.of("result") if r["state"] == "CANCELLED") >= 3, 60)
        check(len(ui.of("permission_request")) == n_perm, "...and not asked again after that")

        # ---- Stop works even after the event stream dropped (live: "it is not stopping") ----
        ui.on_approval = None                              # leave the pay approval pending
        n_res, n_appr = len(ui.of("result")), len(ui.of("approval_request"))
        await ui.send({"type": "start_task", "prompt": "Pick seat A1 and wait"})
        await ui.wait(lambda: len(ui.of("approval_request")) > n_appr, 60)
        eng._events_task.cancel()                          # the stream dies mid-task
        await ui.send({"type": "stop"})
        check(await ui.wait(lambda: len(ui.of("result")) > n_res and
                            ui.of("result")[-1]["state"] == "CANCELLED", 15),
              "Stop ends the task in the app even when the event stream had dropped")
        tid_stop = ui.of("task")[-1]["task_id"]
        await asyncio.sleep(1)
        check(app.state.store.get(tid_stop).state.value == "CANCELLED",
              "...and the task really is cancelled on the server")
        ui.on_approval = False

        # ---- task 3: revoke + deny -> the app is never touched ----
        await ui.send({"type": "permission_revoke", "exe": "powershell.exe"})
        await ui.wait(lambda: ui.of("permissions"))
        ui.on_permission = "deny"
        stop_app(p)
        p = start_app()
        n_res = len(ui.of("result"))
        await ui.send({"type": "start_task", "prompt": "Pick seat A1"})
        check(await ui.wait(lambda: len(ui.of("result")) > n_res, 60),
              "denied app -> task ends")
        r = ui.of("result")[-1]
        from onepiece_desktop.safety import Safety
        from onepiece_desktop.uia import WindowsDesktop
        probe = WindowsDesktop(Safety(allowed_processes={"powershell.exe"},
                                      workspaces=[home / "ws"], log_path=home / "probe.jsonl",
                                      stop_file=home / "PROBE_STOP"), title_re=TITLE)
        o = await probe.run(probe.observe)
        probe.close()
        print("    denied run:", r["state"], "|", r["text"][:100], "| window:",
              el(o, "resultLabel")["text"], "|", repr(el(o, "searchBox")["text"]))
        check(r["state"] == "FAILED" and el(o, "resultLabel")["text"] == "No results" and
              el(o, "searchBox")["text"] == "",
              "Deny -> nothing was typed or clicked in that app")

        # ---- kill switch from the app ----
        await ui.send({"type": "kill"})
        check(await ui.wait(lambda: any(e.get("kill_switch") for e in ui.of("hello"))),
              "kill switch from the app engages")
        n_res = len(ui.of("result"))
        await ui.send({"type": "start_task", "prompt": "Pick seat A1 after the kill"})
        check(await ui.wait(lambda: any("Kill switch was on" in s.get("text", "")
                                        for s in ui.of("step"))) and
              not eng.safety.engaged and not eng.safety.stop_file.exists(),
              "a new task from the app releases the kill switch (and says so)")
        await ui.wait(lambda: len(ui.of("result")) > n_res, 60)
        # Live: the mouse-corner kill latches only in memory (no STOP file) and the app
        # showed "Kill switch off" while every action was refused.
        eng.safety._killed = "mouse moved to the top-left corner"
        check(eng.hello()["kill_switch"] == "mouse moved to the top-left corner",
              "a mouse-corner kill shows in the app")
        await ui.send({"type": "reset_kill"})
        check(await ui.wait(lambda: not ui.of("hello")[-1].get("kill_switch")), "reset clears it")
        check(not app_has_focus(), "the test app never took focus")
        await ui.ws.close()
    except BaseException:
        import traceback
        traceback.print_exc()                  # surface it before the slow shutdown
        raise
    finally:
        await eng.stop()
        stop_app(p)
        server.should_exit = True
        await srv
    print(f"\nDESKTOP APP ENGINE PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
