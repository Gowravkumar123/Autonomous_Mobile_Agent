"""Phone calls by voice: answer / end / call X / add X to the call / merge, on the phone,
asked from either device; never a model call; 'which Roshan?' asked when ambiguous.

    cd backend && PYTHONPATH=. .venv/Scripts/python.exe tests/test_calls.py
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.agent.controller import AgentController           # noqa: E402
from app.agent.fastlane import parse, side_command          # noqa: E402
from app.agent.memory import MemoryManager                  # noqa: E402
from app.agent.state import Task, TaskState                 # noqa: E402
from app.config import Settings                             # noqa: E402
from app.llm.router import LLMRouter                        # noqa: E402
from app.policy.engine import PolicyEngine                  # noqa: E402
from app.store import TaskStore                             # noqa: E402
from app.tools.registry import ToolRegistry                 # noqa: E402
from app.ws import DeviceRegistry                           # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    if not cond:
        print("FAIL", label)
        raise SystemExit(1)
    PASS += 1
    print("PASS", label)


def units() -> None:
    cases = {"Zoro, answer the call": "answer:", "lift the call": "answer:",
             "pick up the phone": "answer:", "hang up": "end:", "cut the call": "end:",
             "reject the call": "end:", "merge the calls": "merge:",
             "call Roshan": "call:Roshan", "can you call mom please": "call:mom",
             "give Roshan a call": "call:Roshan", "dial 9876543210": "call:9876543210",
             "add Roshan to the call": "add:Roshan", "add Roshan": "add?:Roshan",
             "add Roshan and Kiran to the call": "add:Roshan|Kiran",
             "conference Roshan": "add:Roshan"}
    got = {t: (lambda c: (c.kind, c.arg) if c else None)(parse(t)) for t in cases}
    check(got == {t: ("call", a) for t, a in cases.items()}, f"call commands parse ({got})")
    for t in ("call me a cab", "call it a day", "call him back", "add milk to my shopping list",
              "add a slide", "call the function", "what is a conference call"):
        c = parse(t)
        check(c is None or c.kind != "call", f"not a call command: {t!r}")
    check(side_command("Okay. Answer the call.").kind == "call", "found mid-sentence")
    heard = ["Zoro, lift the car.", "Zoro can you lift the guard?", "answer the cold",
             "cut the car"]
    check([parse(x).arg for x in heard] == ["answer:", "answer:", "answer:", "end:"]
          and parse("stop the car") is None and parse("lift the box") is None,
          "ringtone mishearings ('lift the car / guard', live) still answer the call")


class FakePhone:
    kind = "phone"

    def __init__(self, device_id="android-p1", in_call=False):
        self.device_id = device_id
        self.calls: list[dict] = []
        self.in_call = in_call

    async def request(self, type_, timeout=60.0, **data):
        if type_ != "tool" or data.get("name") != "phone.call":
            return {"screen": {"app_package": "x", "activity": "", "elements": []}}
        a = dict(data.get("args") or {})
        self.calls.append(a)
        if a.get("only_in_call") and not self.in_call:
            return {"ok": False, "error": "not_in_call"}
        if a.get("name") == "Roshan":
            return {"ok": False, "error": "which Roshan? I found Roshan Kumar, Roshan Office",
                    "choices": ["Roshan Kumar", "Roshan Office"]}
        act = a["action"]
        return {"ok": True, "text": {"answer": "Answered the call.", "end": "Ended the call.",
                                     "merge": "Merged the calls."}.get(act) or
                f"{'Calling' if act == 'call' else 'Added'} {a.get('name')}."}

    async def push(self, *a, **k): ...
    def on_message(self, m): ...
    def fail_all(self, e): ...


async def make(in_call=False):
    devices = DeviceRegistry()
    tools = ToolRegistry({})
    await tools.start()
    c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                        PolicyEngine(0), devices, TaskStore(), MemoryManager())
    c.tools = tools
    llm: list = []

    async def no_llm(*a, **k):
        llm.append(1)
        raise AssertionError("no model calls for calls")
    c.llm.complete_json = c.llm.complete_json_fast = c.llm.complete_json_think = no_llm
    phone = FakePhone(in_call=in_call)
    devices.add(phone)                                       # type: ignore[arg-type]
    return c, phone, llm


async def run(c, prompt, device_id, answers=()):
    t = Task(prompt=prompt, device_id=device_id, owner="me")
    c.store.create(t)
    task = asyncio.create_task(c.run_task(t))
    pending, asked = list(answers), []
    while not task.done():
        await asyncio.sleep(0.01)
        if t.id in c._answers and not c._answers[t.id].done():
            asked.append(c._pending_prompts.get(t.id, ("", {}))[1])
            c.resolve_answer(t.id, {"clarification_answer": pending.pop(0) if pending else ""})
    await asyncio.wait_for(task, 20)
    return t, asked


async def flows() -> None:
    c, phone, llm = await make()
    t, _ = await run(c, "Zoro, answer the call", "android-p1")
    check(t.state == TaskState.COMPLETED and phone.calls == [{"action": "answer"}]
          and "Answered" in t.summary and not llm, f"answer -> phone.call answer ({t.summary})")
    t, _ = await run(c, "call Kiran", "desktop-home")
    check(phone.calls[-1] == {"action": "call", "name": "Kiran"} and "Calling Kiran" in t.summary,
          "said to the PC: 'call Kiran' calls from the phone")
    t, asked = await run(c, "call Roshan", "android-p1", ["Roshan Kumar"])
    check(asked and asked[0]["choices"] == [["Roshan Kumar", "Roshan Office"]]
          and phone.calls[-1] == {"action": "call", "name": "Roshan Kumar"}
          and t.state == TaskState.COMPLETED, f"'which Roshan?' asked, then calls the pick ({asked})")
    t, _ = await run(c, "add Kiran and Priya to the call", "android-p1")
    check(phone.calls[-2:] == [{"action": "add", "name": "Kiran"}, {"action": "add", "name": "Priya"}]
          and "Added Kiran" in t.summary and "Added Priya" in t.summary,
          f"add two people to the call, one after another ({t.summary})")
    n = len(phone.calls)
    t, _ = await run(c, "add sugar", "android-p1")
    check(phone.calls[n] == {"action": "add", "name": "sugar", "only_in_call": True}
          and t.state != TaskState.COMPLETED or "sugar" not in t.summary,
          "bare 'add sugar' while not on a call is not a call (handed to the full agent)")
    c2, phone2, _ = await make(in_call=True)
    t, _ = await run(c2, "add Kiran", "android-p1")
    check(phone2.calls == [{"action": "add", "name": "Kiran", "only_in_call": True}]
          and "Added Kiran" in t.summary, "bare 'add Kiran' while on a call adds them")
    # Mid-task: "hang up" while another task runs -> done aside, the task untouched.
    song = Task(prompt="play a song", executor="desktop", device_id="desktop-home", owner="me")
    song.set_state(TaskState.RUNNING)
    c2.store.create(song)
    check(c2.guide(song.id, "hang up"), "mid-task accepted")
    await asyncio.sleep(0.05)
    check(phone2.calls[-1] == {"action": "end"} and song.state == TaskState.RUNNING
          and not c2.take_guidance(song.id), "mid-task 'hang up' ends the call, task untouched")


async def main() -> None:
    units()
    await flows()
    print(f"\nCALLS PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
