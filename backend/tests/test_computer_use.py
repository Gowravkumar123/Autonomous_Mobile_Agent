"""Computer use: the server loop (fake Claude + fake PC), the PC executor (no real input:
SendInput and the cursor are faked) and the engine glue. No network, no real mouse.

    cd backend && PYTHONPATH=. python tests/test_computer_use.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "desktop"))
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.agent import computer_use as cu          # noqa: E402
from app.agent.state import Task, TaskState      # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    if not cond:
        print("FAIL", label)
        raise SystemExit(1)
    PASS += 1
    print("PASS", label)


# --------------------------------------------------------------------------- fakes
def tu(i, name, inp=None, pc=True):
    b = {"type": "tool_use", "id": f"t{i}", "name": name, "input": inp or {}}
    if pc:
        b["toolset_name"] = "computer"
    return b


def reply(*blocks, stop="tool_use", usage=None):
    return {"content": list(blocks), "stop_reason": stop,
            "usage": usage or {"input_tokens": 1000, "output_tokens": 100}}


class FakeClient:
    def __init__(self, script):
        self.script, self.calls = list(script), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(
            with_raw_response=SimpleNamespace(create=self._create)))

    async def _create(self, **kw):
        self.calls.append(json.loads(json.dumps(kw, default=str)))
        data = self.script.pop(0)
        return SimpleNamespace(http_response=SimpleNamespace(text=json.dumps(data)))


class FakeDevice:
    kind = "desktop"

    def __init__(self, answers=None):
        self.requests, self.answers = [], answers or {}

    async def request(self, type_, timeout=60.0, **data):
        assert type_ == "tool" and data["name"] in ("pc.computer", "pc.run")
        a = data["args"]
        if data["name"] == "pc.run":
            self.requests.append({"action": "pc.run", **a})
            return {"ok": True, "text": "wrote clock.html"}
        self.requests.append(a)
        if a["action"] in self.answers:
            r = self.answers[a["action"]]
            return r(a) if callable(r) else r
        if a["action"] in ("screenshot", "zoom"):
            return {"ok": True, "image": "IMG", "media_type": "image/jpeg"}
        return {"ok": True}


class FakeCtrl:
    def __init__(self, device, specs=None, approve="approved", answer="Roshan"):
        self.devices = SimpleNamespace(get=lambda _id: device)
        self.store = SimpleNamespace(publish=lambda *a, **k: None)
        self.emitted, self.asked, self.approvals = [], [], []
        self.specs = specs if specs is not None else [{"name": "pc.computer"}]
        self.approve, self.answer = approve, answer

    def _emit(self, task):
        self.emitted.append(task.state)

    @staticmethod
    def _remote(task):
        return False

    async def _device_tools(self, task):
        return self.specs

    async def _ask_user(self, task, questions, choices=None):
        self.asked.append((questions, choices))
        return {"clarification_answer": self.answer}

    async def _approval_pause(self, task, device, decision, action, screen):
        self.approvals.append(decision.reason)
        return self.approve, "hash"


def new_task(prompt="open Calculator and calculate 12 times 8"):
    return Task(prompt=prompt, executor="desktop", device_id="desktop-pc", owner="desktop-pc")


async def run(script, device=None, ctrl=None, task=None):
    device = device or FakeDevice()
    ctrl = ctrl or FakeCtrl(device)
    task = task or new_task()
    client = FakeClient(script)
    r = cu.ComputerUseRun(ctrl, task, client=client)
    await r.run()
    return task, client, device, ctrl, r


def pc_results(msg):
    return [b for b in msg["content"] if b.get("toolset_name") == "computer"]


# --------------------------------------------------------------------------- server loop
async def server_tests():
    # 1. a normal task: a batch of actions, then finish
    task, client, dev, ctrl, r = await run([
        reply({"type": "text", "text": "Opening Calculator."},
              tu(1, "key", {"text": "super"}), tu(2, "type", {"text": "calculator\n"})),
        reply(tu(3, "left_click", {"coordinate": [100, 200]})),
        reply(tu(4, "finish", {"status": "done", "result": "12 × 8 = 96 (shown in Calculator)"}, pc=False),
              stop="tool_use"),
    ])
    check(task.state == TaskState.COMPLETED and task.summary.startswith("[OK] 12 × 8 = 96"),
          "finish(done) -> COMPLETED with the result")
    first = client.calls[0]
    check({"type": "computer_toolset_20260801"} in first["tools"]
          and {t.get("name") for t in first["tools"]} >= {"request_approval", "ask_user", "finish"},
          "request offers the computer toolset + Zoro's tools")
    eb = first["extra_body"]
    check(eb["thinking"] == {"type": "adaptive"} and eb["output_config"]["effort"] == "medium"
          and eb["context_management"]["edits"][0]["type"] == "clear_tool_uses_20250919"
          and "context-management-2025-06-27" in first["betas"],
          "adaptive thinking, medium effort, server-side screenshot clearing")
    m0 = first["messages"][0]["content"]
    check(m0[0]["type"] == "text" and "12 times 8" in m0[0]["text"] and m0[1]["type"] == "image",
          "first turn: the request text, then the current screenshot")
    res = client.calls[1]["messages"][-1]
    pcs = pc_results(res)
    check(len(pcs) == 2 and all(b["toolset_name"] == "computer" for b in pcs),
          "one result per computer action, each echoing toolset_name")
    check(isinstance(pcs[-1]["content"], list) and pcs[-1]["content"][-1]["type"] == "image",
          "a batch without a screenshot gets one attached to its last result")
    check([a["action"] for a in dev.requests] == ["screenshot", "key", "type", "screenshot",
                                                   "left_click", "screenshot"],
          "PC saw: look, key, type, look, click, look")
    check(all(a["task_id"] == task.id for a in dev.requests), "every PC action carries the task id")
    check(client.calls[1]["messages"][1]["role"] == "assistant"
          and client.calls[1]["messages"][1]["content"][0]["text"] == "Opening Calculator.",
          "assistant turns go back unchanged (append-only conversation)")
    check(task.history[:2] == ["key 'super'", "type 'calculator\n'"], "steps recorded in history")

    # 1b. run_code: Claude writes and opens a page itself (live: "on a white blank page add
    #     a clock" -> told the user to connect Canva instead of just making it)
    task, client, dev, ctrl, r = await run([
        reply(tu(1, "run_code", {"language": "powershell",
                                 "code": "Set-Content clock.html '<h1 id=c></h1>'; Start-Process clock.html"},
                 pc=False)),
        reply(tu(2, "finish", {"status": "done", "result": "Opened a white page with a live clock."},
                 pc=False)),
    ], task=new_task("on a white blank page add a clock"))
    ran = [a for a in dev.requests if a["action"] == "pc.run"]
    rc = [b for b in client.calls[1]["messages"][-1]["content"] if b["tool_use_id"] == "t1"][0]
    check(len(ran) == 1 and ran[0]["language"] == "powershell" and "clock.html" in ran[0]["code"]
          and not ctrl.approvals, "run_code runs on the PC (pc.run), no approval asked")
    check("toolset_name" not in rc and isinstance(rc["content"], list)
          and rc["content"][0]["text"] == "wrote clock.html" and rc["content"][-1]["type"] == "image",
          "its output goes back, plus a screenshot of what it opened")
    check(task.state == TaskState.COMPLETED, "the task completes")
    first = client.calls[0]
    check("run_code" in {t.get("name") for t in first["tools"]}
          and "Payments only" in first["extra_body"].get("system", "") + str(first.get("system", "")),
          "the model is offered run_code and told only payments need approval")

    # 2. a failing action stops the rest of the batch
    dev2 = FakeDevice({"left_click": {"ok": False, "error": "refused: notepad.exe isn't allowed"}})
    task, client, dev, ctrl, r = await run([
        reply(tu(1, "left_click", {"coordinate": [5, 5]}), tu(2, "type", {"text": "hi"})),
        reply(tu(3, "finish", {"status": "failed", "result": "Notepad isn't allowed."}, pc=False)),
    ], device=dev2)
    rs = pc_results(client.calls[1]["messages"][-1])
    check(rs[0].get("is_error") and "refused" in rs[0]["content"]
          and rs[1].get("is_error") and rs[1]["content"].startswith("Not executed"),
          "error result, then 'Not executed' for the rest of the batch")
    check("type" not in [a["action"] for a in dev.requests], "the action after a failure never ran")
    check(task.state == TaskState.FAILED and task.summary.startswith("[FAIL]"), "finish(failed) -> FAILED")

    # 3. approval: the PC is told for this turn and the next, not after
    task, client, dev, ctrl, r = await run([
        reply(tu(1, "request_approval", {"summary": "Send 'hi' to Roshan on WhatsApp"}, pc=False)),
        reply(tu(2, "left_click", {"coordinate": [9, 9]})),
        reply(tu(3, "screenshot")),
        reply(tu(4, "left_click", {"coordinate": [9, 9]})),
        reply(tu(5, "finish", {"status": "done", "result": "Sent."}, pc=False)),
    ])
    clicks = [a for a in dev.requests if a["action"] == "left_click"]
    check(ctrl.approvals == ["Send 'hi' to Roshan on WhatsApp"], "request_approval -> the approval flow")
    check(clicks[0]["approved"] is True and clicks[1]["approved"] is False,
          "approval covers the next turn only")
    zr = [b for b in client.calls[1]["messages"][-1]["content"] if b["tool_use_id"] == "t1"][0]
    check(zr["content"] == "approved" and "toolset_name" not in zr, "Zoro tool results carry no toolset_name")

    # 4. rejected approval is reported back, and ask_user relays the answer
    ctrl4 = FakeCtrl(FakeDevice(), approve="rejected", answer="the second one")
    task, client, dev, ctrl, r = await run([
        reply(tu(1, "request_approval", {"summary": "Delete 3 files"}, pc=False)),
        reply(tu(2, "ask_user", {"question": "Which file?", "options": ["a", "b"]}, pc=False)),
        reply({"type": "text", "text": "OK, done nothing."}, stop="end_turn"),
    ], device=ctrl4.devices.get(None), ctrl=ctrl4)
    msgs = client.calls[1]["messages"][-1]["content"]
    check(msgs[0]["content"].startswith("rejected"), "rejection goes back to the model")
    ans = client.calls[2]["messages"][-1]["content"][0]["content"]
    check(ans == "The user answered: the second one" and ctrl4.asked[0] == (["Which file?"], [["a", "b"]]),
          "ask_user: question + options to the user, answer back to the model")
    check(task.state == TaskState.WAITING_FOR_USER and task.summary == "OK, done nothing.",
          "a turn that ends without tools -> its text is the result")

    # 5. halt from the PC (kill switch) ends the task
    dev5 = FakeDevice({"type": {"ok": False, "error": "kill switch engaged: STOP file", "halt": True}})
    task, *_ = await run([reply(tu(1, "type", {"text": "x"}))], device=dev5)
    check(task.state == TaskState.FAILED and "kill switch" in task.summary, "kill switch on the PC stops the task")

    # 6. the cost cap
    big = {"input_tokens": 700_000, "output_tokens": 20_000}
    task, client, *_ = await run([reply(tu(1, "screenshot"), usage=big), reply(tu(2, "screenshot"))])
    check(task.state == TaskState.FAILED and "cost limit" in task.summary and len(client.calls) == 1,
          "stops at the per-task cost limit")

    # 7. cancel and refusal
    t7 = new_task()
    t7.cancel_requested = True
    task, client, *_ = await run([], task=t7)
    check(task.state == TaskState.CANCELLED and not client.calls, "a cancelled task makes no Claude call")
    task, *_ = await run([reply({"type": "text", "text": ""}, stop="refusal")])
    check(task.state == TaskState.FAILED and "declined" in task.summary, "refusal -> FAILED, said plainly")

    # 8. which tasks use it
    t8 = new_task()
    check(await cu.available(FakeCtrl(FakeDevice()), t8), "a PC that offers pc.computer -> computer use")
    check(not await cu.available(FakeCtrl(FakeDevice(), specs=[{"name": "pc.run"}]), t8),
          "an older PC app -> the classic agent")
    phone = Task(prompt="x", executor="mobile", device_id="android-1", owner="android-1")
    check(not cu.enabled_for(phone), "phone tasks are untouched")
    from app.agent.controller import _device_catalog
    cat = _device_catalog([{"name": "pc.computer", "internal": True, "input_schema": {}},
                           {"name": "pc.run", "input_schema": {}}])
    check("pc.computer" not in cat and "pc.run" in cat, "pc.computer is never offered to the classic agent")


# --------------------------------------------------------------------------- PC executor
class FakeUser32:
    def __init__(self):
        self.cursor = [500, 500]
        self.fg = 0

    def GetSystemMetrics(self, i):
        return 1920 if i == 0 else 1080

    def SetCursorPos(self, x, y):
        self.cursor = [x, y]
        return 1

    def GetCursorPos(self, ptr):
        ptr._obj.x, ptr._obj.y = self.cursor
        return 1

    def WindowFromPoint(self, pt):
        return 0

    def GetAncestor(self, *a):
        return 0

    def GetForegroundWindow(self):
        return self.fg

    def GetWindowTextW(self, *a):
        return 0


def pc_tests():
    from onepiece_desktop import computer as C
    from onepiece_desktop.safety import Safety
    check(C.parse_combo("ctrl+s") == [0x11, ord("S")] and C.parse_combo("Return") == [0x0D]
          and C.parse_combo("alt+Tab") == [0x12, 0x09] and C.parse_combo("super") == [0x5B]
          and C.parse_combo("ctrl+shift+Page_Down") == [0x11, 0x10, 0x22]
          and C.parse_combo("F5") == [0x74], "key names: xdotool-style combos")
    try:
        C.parse_combo("ctrl+frobnicate")
        check(False, "unknown key rejected")
    except ValueError:
        check(True, "unknown key rejected")
    for w, h in ((1920, 1080), (2560, 1440), (3840, 2160), (1366, 768)):
        nw, nh = C.fit_size(w, h, 1280)
        tokens = -(-nw // 28) * -(-nh // 28)
        check(nw <= 1280 and tokens <= 4784 and abs(nw / nh - w / h) < 0.02,
              f"screenshot size {w}x{h} -> {nw}x{nh} within limits")
    check(C.RISKY.match("Pay now") and C.RISKY.match("Place order") and C.RISKY.match("Buy now")
          and C.RISKY.match("Checkout") and C.RISKY.match("Confirm payment")
          and not C.RISKY.match("Send") and not C.RISKY.match("Delete")
          and not C.RISKY.match("Payments history") and not C.RISKY.match("Search"),
          "gated buttons are payments only: Pay/Buy/Place order yes, Send/Delete/Search no")

    sent = []
    real_send, real_user32 = C._send, C.user32
    C._send = lambda *inputs: sent.append(inputs)
    C.user32 = FakeUser32()
    try:
        tmp = tempfile.mkdtemp()
        comp = C.Computer(Safety(allowed_processes=set(), workspaces=[tmp]), max_width=1280)
        check(comp.to_screen([640, 360]) == (960, 540) and comp.to_screen([5000, -3]) == (1919, 0),
              "coordinates scale to physical pixels and are clamped to the screen")
        comp.risky_target = lambda x, y: "Pay now"
        r = comp.run("left_click", {"coordinate": [100, 100]}, approved=False)
        check(not r["ok"] and r.get("needs_approval") == "Pay now" and not sent,
              "clicking 'Pay now' without approval is refused, nothing clicked")
        r = comp.run("left_click", {"coordinate": [100, 100]}, approved=True)
        check(r["ok"] and r["point"] == [150, 150] and len(sent) == 1, "approved: the click happens")
        sent.clear()
        comp.risky_target = lambda x, y: ""
        r = comp.run("double_click", {"coordinate": [10, 10], "text": "ctrl"})
        check(r["ok"] and len(sent) == 4, "double-click with ctrl held: mod down, 2 clicks, mod up")
        r = comp.run("left_click", {"coordinate": [10, 10], "text": "a"})
        check(not r["ok"] and "modifier" in r["error"], "click text must be modifiers only")
        sent.clear()
        r = comp.run("type", {"text": "C:/Users/x/Desktop/report.txt"})
        check(r["ok"] and sent, "typing a path anywhere is allowed (no workspace gate)")
        sent.clear()
        r = comp.run("type", {"text": "hé😀\n"})
        downs = [i for batch in sent for i in batch]
        check(r["ok"] and len(downs) == 2 + 2 + 4 + 2, "Unicode typing: emoji as a surrogate pair, newline = Enter")
        r = comp.run("scroll", {"scroll_direction": "down", "scroll_amount": 3, "coordinate": [1, 1]})
        check(r["ok"], "scroll")
        r = comp.run("cursor_position", {})
        check(r["ok"] and r["text"] == "X=1, Y=1", "cursor position in screenshot pixels")
        C.user32.cursor = [900, 900]                  # the user grabbed the mouse
        r = comp.run("left_click", {"coordinate": [10, 10]})
        check(not r["ok"] and r.get("user_active"), "the user's hand on the mouse stops Zoro")
        r = comp.run("frobnicate", {})
        check(not r["ok"] and "unsupported" in r["error"], "unknown actions are errors, not no-ops")
    finally:
        C._send, C.user32 = real_send, real_user32


# --------------------------------------------------------------------------- engine glue
async def engine_tests():
    from onepiece_desktop.engine import Engine, OWN_EXES
    e = Engine(home=Path(tempfile.mkdtemp()))
    sent = []

    async def emit(ev):
        sent.append(ev)
    e.emit = emit

    class D:
        async def run(self, fn, *a):
            return fn(*a)

    class Comp:
        def __init__(self):
            self.exe, self.ran = "notepad.exe", []

        def target_exe(self, name, inp):
            return self.exe, "Untitled - Notepad"

        def run(self, name, inp, approved=False):
            self.ran.append((name, approved))
            return {"ok": True, "point": [10, 20]}
    e.desktop, e._computer = D(), Comp()
    adopted = []

    async def adopt(tid, shown=None, reset=True, via=""):
        adopted.append((tid, via))
        e.task_id, e.task_state = tid, "RUNNING"
    e.adopt_task = adopt
    e.safety.allowed_processes = {"notepad.exe"}
    r = await e.computer_action({"action": "left_click", "input": {"coordinate": [1, 2]},
                                 "task_id": "t9", "approved": True})
    steps = [s for s in sent if s.get("type") == "step"]
    check(r == {"ok": True} and e._computer.ran == [("left_click", True)], "allowed app: the action runs")
    check(adopted == [("t9", "elsewhere")] and any(s.get("type") == "control" for s in sent),
          "the app follows the task and steps aside for it")
    check(steps and steps[0]["action"] == "tap" and steps[0]["point"] == [10, 20],
          "a step with the click point (Zoro's pointer flies there)")
    e._computer.exe = OWN_EXES[0]
    r = await e.computer_action({"action": "left_click", "input": {"coordinate": [1, 2]}, "task_id": "t9"})
    check(not r["ok"] and "Zoro's own window" in r["error"], "Zoro's own window is off limits")
    e._computer.exe = "regedit.exe"
    r = await e.computer_action({"action": "type", "input": {"text": "x"}, "task_id": "t9", "remote": True})
    check(r["ok"] and not any(s.get("type") == "permission" for s in sent),
          "unrestricted by default: a new app just works, no permission prompt")
    e.cfg["computer_ask_apps"] = True
    r = await e.computer_action({"action": "type", "input": {"text": "x"}, "task_id": "t9", "remote": True})
    check(not r["ok"] and "isn't allowed on this PC" in r["error"],
          "computer_ask_apps on: a new app from a phone task is refused, never granted remotely")
    e.cfg["computer_ask_apps"] = False
    # Live: Stop on a task started elsewhere did nothing — no server cancel, and it went on.
    calls = []

    async def api(method, path, *a, **k):
        calls.append((method, path))
        return {"ok": True}
    e._api = api
    e.task_id, e.task_state, e._elsewhere = "t9", "RUNNING", "t9"
    await e.stop_task()
    check(("POST", "/v1/tasks/t9/cancel") in calls, "Stop cancels a task started elsewhere on the server")
    e._computer.ran.clear()
    adopted.clear()
    r = await e.computer_action({"action": "left_click", "input": {"coordinate": [1, 2]}, "task_id": "t9"})
    check(not r["ok"] and r.get("halt") and not e._computer.ran and not adopted,
          "after Stop: its next screen action is refused and it isn't re-adopted as running")
    r = await e.local_tools.call("pc.run", {"language": "python", "code": "print(1)", "task_id": "t9"})
    check(not r["ok"] and "stopped" in r["error"], "after Stop: its code doesn't run either")
    e.safety.check_kill = lambda: "STOP file"
    r = await e.computer_action({"action": "screenshot", "task_id": "t9"})
    check(not r["ok"] and r.get("halt"), "kill switch halts computer use")
    specs = await e.local_tools.list()
    check(any(s["name"] == "pc.computer" and s.get("internal") for s in specs),
          "the PC advertises pc.computer (internal)")


async def routing_tests():
    """The controller sends PC tasks to computer use when the PC offers it, else classic."""
    from app.agent.controller import AgentController
    from app.config import Settings, get_settings
    from app.llm.router import LLMRouter
    from app.agent.memory import MemoryManager
    from app.policy.engine import PolicyEngine
    from app.store import TaskStore
    from app.ws import DeviceRegistry
    s = get_settings()
    old = (s.anthropic_api_key, s.desktop_computer_use)
    s.anthropic_api_key, s.desktop_computer_use = "test-key", True
    try:
        c = AgentController(LLMRouter(Settings(anthropic_api_key="", groq_api_key="", gemini_api_key="")),
                            PolicyEngine(0), DeviceRegistry(), TaskStore(), MemoryManager())
        ran, planned = [], []

        async def no_lane(task):
            return False
        c._fast_lane = c._email_lane = c._software_lane = no_lane

        async def plan(task):
            planned.append(task.id)
            task.set_state(TaskState.FAILED, "stop (test)")
        c._plan_phase = plan

        async def select(task):
            return None
        c._select_executor = select
        orig = cu.ComputerUseRun.run

        async def fake_run(self):
            ran.append(self.task.id)
            self.task.set_state(TaskState.COMPLETED, "test")
        cu.ComputerUseRun.run = fake_run
        try:
            for offers, label in ((True, "a PC offering pc.computer -> computer use, no planner"),
                                  (False, "a PC without it -> the classic planner")):
                async def tools(task, offers=offers):
                    return [{"name": "pc.computer"}] if offers else []
                c._device_tools = tools
                t = new_task()
                ran.clear(); planned.clear()
                await c._run_task_inner(t)
                check((ran == [t.id] and not planned) if offers else (planned == [t.id] and not ran), label)
            # Live: "on a white blank page add a clock", spoken on the PC — no executor yet,
            # so the guided planner ran instead of computer use.
            async def tools(task):
                return [{"name": "pc.computer"}]
            c._device_tools = tools
            t = new_task()
            t.executor = ""
            ran.clear(); planned.clear()
            await c._run_task_inner(t)
            check(ran == [t.id] and not planned,
                  "a spoken PC task (no executor chosen yet) -> computer use, not the planner")
            s.desktop_computer_use = False
            t = new_task()
            ran.clear(); planned.clear()
            await c._run_task_inner(t)
            check(planned == [t.id] and not ran, "DESKTOP_COMPUTER_USE=false -> the classic agent")
        finally:
            cu.ComputerUseRun.run = orig
    finally:
        s.anthropic_api_key, s.desktop_computer_use = old


async def main():
    await server_tests()
    await routing_tests()
    pc_tests()
    await engine_tests()
    print(f"\nCOMPUTER USE PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
