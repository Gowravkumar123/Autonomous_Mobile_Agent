"""Phone -> PC: a task started on the phone runs on the PC; its questions/approvals reach
the phone; the PC knows nobody may be sitting at it. Run: python tests/test_phone_to_pc.py"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "desktop"))

from app.agent.controller import AgentController   # noqa: E402
from app.agent.state import Task                    # noqa: E402

PASS = 0


def check(cond: bool, what: str) -> None:
    global PASS
    if not cond:
        raise SystemExit(f"FAIL {what}")
    PASS += 1
    print(f"  PASS {what}")


class Dev:
    def __init__(self, did, kind):
        self.device_id, self.kind, self.pushed = did, kind, []

    async def push(self, type_, **data):
        self.pushed.append((type_, data))


class Devices:
    def __init__(self, *devs):
        self.d = {x.device_id: x for x in devs}

    def get(self, did):
        return self.d.get(did)


async def server_side() -> None:
    phone, pc = Dev("phone-me", "phone"), Dev("desktop-me", "desktop")
    c = AgentController.__new__(AgentController)
    c.devices = Devices(phone, pc)
    remote = Task(prompt="open notepad", owner="phone-me", device_id="desktop-me", executor="desktop")
    local = Task(prompt="open notepad", owner="desktop-me", device_id="desktop-me", executor="desktop")
    check(c._remote(remote) and not c._remote(local), "a phone-started PC task is 'remote'")
    check(not c._remote(Task(prompt="x", owner="admin", device_id="desktop-me")),
          "an admin/API task isn't")
    await c._notify_remote_owner(remote, "approval_request", {"task_id": remote.id})
    check(phone.pushed == [("approval_request", {"task_id": remote.id})],
          "its approval request reaches the phone")
    phone.pushed.clear()
    await c._notify_remote_owner(local, "ask_user", {"task_id": local.id})
    check(not phone.pushed and not pc.pushed, "a PC's own task isn't pushed twice")


def desktop_side() -> None:
    """The PC refuses an app it hasn't allowed at once for a remote task (nobody to ask)."""
    from onepiece_desktop.engine import Engine
    import tempfile
    e = Engine(home=Path(tempfile.mkdtemp()))

    class Ag:
        remote_task = True
    e.agent = Ag()

    class D:
        def run(self, fn, *a):
            async def r():
                return fn(*a)
            return r()

        def app_for_open(self, _t):
            return "code.exe"

        def target_app(self):
            return ("code.exe", "VS Code")
    e.desktop = D()
    asked = []

    async def ask(exe, title):
        asked.append(exe)
        return "deny"
    e.ask_permission = ask

    async def emit(_ev):
        return None
    e.emit = emit
    why = asyncio.run(e._gate({"type": "open_app", "text": "vs code"}))
    check(why.startswith("refused") and "phone" in why and not asked,
          "remote task + app not allowed -> refused at once with how to allow it (no PC prompt)")
    e.agent.remote_task = False
    asyncio.run(e._gate({"type": "open_app", "text": "vs code"}))
    check(asked == ["code.exe"], "at the PC, the usual permission prompt still appears")


async def long_job_server() -> None:
    """Claude Code on the PC for a phone's task: Stop on the phone must reach it."""
    class PC(Dev):
        def __init__(self):
            super().__init__("desktop-me", "desktop")
            self.req, self.end, self.fail = None, asyncio.Event(), 1

        async def request(self, type_, timeout=60.0, **data):
            self.req = (type_, timeout, data)
            await self.end.wait()
            return {"ok": False, "error": "stopped"}

        async def push(self, type_, **data):
            if self.fail:
                self.fail -= 1
                raise RuntimeError("link down")
            await super().push(type_, **data)
            self.end.set()
    pc = PC()
    c = AgentController.__new__(AgentController)
    c.devices, c._task_designs, c._task_txn = Devices(pc), {}, {}
    t = Task(prompt="build a site\n\nThe user attached 1 file(s). ATTACHED FILE cv.pdf — +91 99999",
             owner="phone-me", device_id="desktop-me", executor="desktop")
    job = asyncio.create_task(c._call_device_tool(t, "pc.claude", {"project": "x"}))
    await asyncio.sleep(0.1)
    d = pc.req[2]
    check(d["task_id"] == t.id and d["prompt"] == "build a site" and pc.req[1] > 3600,
          "the PC gets the task's id and the user's own words (not the document's text)")
    check(not pc.pushed, "nothing is cancelled while it runs")
    t.cancel_requested = True
    res = await asyncio.wait_for(job, 8)
    check(pc.pushed == [("tool_cancel", {"task_id": t.id})] and not res["ok"],
          "Stop reaches the build on the PC (tried again when the link was down)")


async def long_job_desktop() -> None:
    from onepiece_desktop.engine import Engine
    import tempfile

    def engine():
        e = Engine(home=Path(tempfile.mkdtemp()))
        e.ui, e.sent, e.api = [], [], []

        async def emit(ev):
            e.ui.append(ev)

        async def api(*a, **_k):
            e.api.append(a)
            return {}
        e.emit, e._api = emit, api

        class Ag:
            async def send(self, m):
                e.sent.append(m)
        e.agent = Ag()
        return e

    e = engine()
    cancelled = []
    e.local_tools.cancel = lambda: cancelled.append(1)

    async def build():
        await e._tool_progress("Writing app/page.tsx")
        await e._on_push({"type": "tool_cancel", "task_id": "other"})
        assert not cancelled
        await e._on_push({"type": "tool_cancel", "task_id": "T1"})
        return {"ok": True, "text": "VERIFIED built"}
    await e._run_job({"task_id": "T1", "prompt": "build a site"}, build)
    check(e.ui[0]["type"] == "task" and e.ui[0]["prompt"] == "build a site" and
          any(x.get("text") == "Writing app/page.tsx" for x in e.ui),
          "a build started on the phone shows in the PC app with its steps")
    check(e.sent == [{"type": "tool_progress", "task_id": "T1", "text": "Writing app/page.tsx",
                      "track": None}],
          "each step is sent on to the phone")
    check(cancelled == [1], "a Stop for this task stops the build; one for another task doesn't")
    check(e.ui[-1] == {"type": "task", "task_id": "T1", "state": "COMPLETED"} and not e._job,
          "and it ends in the PC app")

    async def deploy():
        await e.stop_task()
        return {"ok": False, "error": "stopped"}
    n = len(e.ui)
    await e._run_job({"task_id": "T1", "prompt": "build a site"}, deploy)
    check("prompt" not in e.ui[n] and e.task_state == "FAILED" and len(cancelled) == 2
          and any("/v1/tasks/T1/cancel" in str(a) for a in e.api),
          "its deploy continues in the same place; Stop on the PC stops it (and the task)")
    n = len(e.ui)
    why = await e._gate({"type": "tap", "task_id": "T1", "thought": "tap"})
    check(why == "stopped by the user" and not any(x.get("type") == "task" for x in e.ui[n:]),
          "after Stop: the task's next action is refused and it isn't re-adopted as running")

    e = engine()                                   # the user's own task is open in the app
    e.task_id, e.task_state = "MINE", "RUNNING"

    async def other():
        await e._tool_progress("step")
        return {"ok": True}
    await e._run_job({"task_id": "T2", "prompt": "x"}, other)
    check(not e.ui and e.task_id == "MINE" and e.sent[0]["task_id"] == "T2",
          "another task's build doesn't replace the user's own; the phone still gets its steps")


async def plan_tracker() -> None:
    """Every task: its plan and current step go out when they change (not on every event)."""
    from app.store import TaskStore
    c = AgentController.__new__(AgentController)
    c.store = TaskStore()
    q = c.store.subscribe()
    t = c.store.create(Task(prompt="p", plan=["Open the site", "Find the price"]))
    c._emit(t)
    c._emit(t)
    t.plan_step = 1
    c._track(t)
    ev = []
    while not q.empty():
        ev.append(q.get_nowait())
    tracks = [e["data"] for e in ev if e["kind"] == "track"]
    check(tracks == [{"stages": ["Open the site", "Find the price"], "at": 0, "source": "plan"},
                     {"stages": ["Open the site", "Find the price"], "at": 1, "source": "plan"}],
          "a task's plan is tracked step by step, sent only when it moves")

    from onepiece_desktop.engine import Engine
    import tempfile
    e = Engine(home=Path(tempfile.mkdtemp()))
    e.ui = []

    async def emit(x):
        e.ui.append(x)
    e.emit, e.task_id = emit, "T9"
    await e._task_event({"kind": "track", "data": tracks[1]})
    check(e.ui == [{"type": "track", "task_id": "T9", "stages": tracks[1]["stages"], "at": 1,
                    "kind": "plan"}], "the PC app gets it too")


if __name__ == "__main__":
    asyncio.run(server_side())
    desktop_side()
    asyncio.run(long_job_server())
    asyncio.run(long_job_desktop())
    asyncio.run(plan_tracker())
    print(f"\nPHONE TO PC PASS  ({PASS} checks)")
