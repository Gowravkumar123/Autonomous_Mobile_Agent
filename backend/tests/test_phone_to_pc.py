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


if __name__ == "__main__":
    asyncio.run(server_side())
    desktop_side()
    print(f"\nPHONE TO PC PASS  ({PASS} checks)")
