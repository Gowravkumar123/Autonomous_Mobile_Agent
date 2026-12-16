"""Email lane: 'send a mail to Ravi saying I'll be late' -> ask what's missing, write a
formal email, show it, send through Gmail on the phone ONLY on 'send'.

    cd backend && PYTHONPATH=. .venv/Scripts/python.exe tests/test_email.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.agent.controller import AgentController           # noqa: E402
from app.agent.memory import MemoryManager                  # noqa: E402
from app.agent import email_lane as el                      # noqa: E402
from app.config import Settings                             # noqa: E402
from app.llm.router import LLMRouter                        # noqa: E402
from app.agent.state import Task, TaskState                     # noqa: E402
from app.policy.engine import PolicyEngine                  # noqa: E402
from app.store import TaskStore                             # noqa: E402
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
    yes = ["send a mail to Ravi saying I'll be late", "Zoro, draft an email to HR about my leave",
           "write a formal mail to my manager", "email ravi@x.com that the report is ready",
           "can you send an email to Priya", "mail to Kiran about tomorrow's meeting",
           "compose a quick email to the landlord", "send mail"]
    no = ["check my email", "read my mails", "any new emails?", "open gmail",
          "what is an email", "play a song", "send a WhatsApp message to Ravi",
          "summarise my inbox"]
    check(all(el.is_email_request(x) for x in yes), "email requests are recognised")
    check(not any(el.is_email_request(x) for x in no),
          f"other requests aren't ({[x for x in no if el.is_email_request(x)]})")
    sends = ["send", "Send it", "yes send it", "ok send", "looks good, send it", "go ahead",
             "yes", "send it now please", "Okay. Send."]
    notsend = ["make it shorter", "send it to my boss instead", "don't send it", "no",
               "add that I'll join by 11", "yes but make it shorter"]
    check(all(el.is_send(x) for x in sends), f"'send' answers ({[x for x in sends if not el.is_send(x)]})")
    check(not any(el.is_send(x) for x in notsend),
          f"changes / refusals aren't 'send' ({[x for x in notsend if el.is_send(x)]})")
    check(el.is_cancel("don't send it") and el.is_cancel("cancel") and el.is_cancel("No.")
          and not el.is_cancel("no, make it shorter"), "cancel answers")
    check(el.find_address("it's ravi.kumar@gmail.com") == "ravi.kumar@gmail.com"
          and el.find_address("ravi dot kumar at gmail dot com") == "ravi.kumar@gmail.com"
          and el.find_address("it is priya underscore s at outlook dot com") == "priya_s@outlook.com"
          and el.find_address("I'll be at home") == "",
          "addresses typed or spoken; none invented from plain words")
    mem = ["Ravi's email address is ravi@x.com", "Ravi Teja's email address is rt@y.com",
           "Priya Sharma's email address is priya@z.com", "likes tea"]
    check(el.match_contact("Ravi", mem) == "ravi@x.com"
          and el.match_contact("priya", mem) == "priya@z.com"
          and el.match_contact("Kiran", mem) == "", "remembered contacts match by name")


class FakePhone:
    kind = "phone"

    def __init__(self, device_id="android-p1", reply=None):
        self.device_id = device_id
        self.sent: list[dict] = []
        self.pushed: list = []
        self.reply = reply or {"ok": True, "text": "Sent with Gmail."}

    async def request(self, type_, timeout=60.0, **data):
        if type_ == "tool" and data.get("name") == "email.send":
            self.sent.append(data.get("args"))
            return self.reply
        return {"screen": {"app_package": "x", "activity": "", "elements": []}}

    async def push(self, kind, **data):
        self.pushed.append((kind, data))

    def on_message(self, m): ...
    def fail_all(self, e): ...


def make(parse_json: dict, phone=True, reply=None):
    devices = DeviceRegistry()
    c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                        PolicyEngine(0), devices, TaskStore(), MemoryManager())
    c.tools = None
    drafts: list[str] = []

    async def fast(system, user, **k):
        assert "pull out its parts" in system, "only the parse call is 'fast'"
        return parse_json

    async def full(system, user, **k):
        assert "You write emails" in system
        drafts.append(user)
        n = len(drafts)
        body = (f"Dear Ravi,\n\nI wanted to let you know that I will be late today.\n\n"
                f"Thank you for understanding.\n\nBest regards,\nGowrav" +
                ("" if n == 1 else f"\n(rev {n})"))
        return {"subject": "Running late today", "body": body}
    c.llm.complete_json_fast = fast
    c.llm.complete_json = full

    async def no(*a, **k):
        raise AssertionError("no other model calls")
    c.llm.complete_json_think = no
    p = FakePhone(reply=reply) if phone else None
    if p:
        devices.add(p)                                       # type: ignore[arg-type]
    return c, p, drafts


async def converse(c, t, answers: list[str]) -> list[str]:
    """Run the task, answering each question in turn; returns the questions asked."""
    asked: list[str] = []
    run = asyncio.create_task(c.run_task(t))
    pending = list(answers)
    while not run.done():
        await asyncio.sleep(0.01)
        if t.id in c._answers and not c._answers[t.id].done():
            q = c._pending_prompts.get(t.id, ("", {}))[1].get("questions", [""])[0]
            asked.append(q)
            if not pending:
                c.cancel(t.id)
                continue
            c.resolve_answer(t.id, {"clarification_answer": pending.pop(0)})
            await asyncio.sleep(0.01)
    await run
    return asked


async def flows() -> None:
    # 1. Name only, no address, short context -> asks address + signing name, shows draft,
    #    sends on "send", remembers both.
    c, phone, drafts = make({"to_name": "Ravi", "to_email": "", "about": "I'll be late",
                             "tone": "formal"})
    t = Task(prompt="send a mail to Ravi saying I'll be late", device_id="android-p1",
             owner="me")
    c.store.create(t)
    asked = await converse(c, t, ["ravi at gmail dot com", "Gowrav", "send"])
    check(asked[0] == "What's Ravi's email address?" and "sign" in asked[1]
          and "Subject: Running late today" in asked[2] and "To: Ravi <ravi@gmail.com>" in asked[2]
          and "Dear Ravi," in asked[2] and 'Say "send"' in asked[2],
          f"asks the address, the signing name, then shows the full draft ({asked})")
    check(t.state == TaskState.COMPLETED and phone.sent == [
        {"to": "ravi@gmail.com", "subject": "Running late today",
         "body": phone.sent[0]["body"]}] and "Best regards,\nGowrav" in phone.sent[0]["body"]
          and "Sent your email to Ravi (ravi@gmail.com)" in t.summary,
          f"sent through the phone's Gmail only after 'send' ({t.summary})")
    mems = [m.content for m in await c.memory.list("me")]
    check("Ravi's email address is ravi@gmail.com" in mems
          and "My name for signing emails is Gowrav" in mems, f"remembered ({mems})")

    # 2. Next time: no address / name questions; a change request rewrites; then send.
    t2 = Task(prompt="email Ravi that I'll be late", device_id="android-p1", owner="me")
    c.store.create(t2)
    asked = await converse(c, t2, ["make it shorter", "yes send it"])
    check(len(asked) == 2 and asked[0].startswith("To: Ravi <ravi@gmail.com>")
          and "(rev" in asked[1] and "CHANGE REQUEST: make it shorter" in drafts[-1]
          and len(phone.sent) == 2 and "(rev" in phone.sent[1]["body"],
          f"remembered address used; 'make it shorter' rewrites and re-shows ({asked})")

    # 3. "don't send it" -> nothing is sent.
    t3 = Task(prompt="email Ravi that I'll be late", device_id="android-p1", owner="me")
    c.store.create(t3)
    await converse(c, t3, ["don't send it"])
    check(t3.state == TaskState.CANCELLED and len(phone.sent) == 2,
          f"'don't send it' sends nothing ({t3.summary})")

    # 4. Nothing said: asks who and what; asked from the PC, sent from the phone.
    c, phone, drafts = make({"to_name": "", "to_email": "", "about": "", "tone": "formal"})
    await c.memory.add("me", "My name for signing emails is Gowrav", kind="profile")
    t4 = Task(prompt="send a mail", device_id="desktop-home", owner="me")
    c.store.create(t4)
    asked = await converse(c, t4, ["priya@corp.com", "the project demo moved to Friday", "send"])
    check(asked[0].startswith("Who should I send") and asked[1].startswith("What should the email")
          and "the project demo moved to Friday" in drafts[0]
          and phone.sent and phone.sent[0]["to"] == "priya@corp.com"
          and t4.state == TaskState.COMPLETED,
          f"asks who and what; a PC request sends from the phone ({asked})")

    # 5. A model-invented address is never used.
    c, phone, drafts = make({"to_name": "Ravi", "to_email": "ravi@made-up.com",
                             "about": "hello", "tone": "formal"})
    t5 = Task(prompt="mail Ravi hello", device_id="android-p1", owner="me")
    c.store.create(t5)
    asked = await converse(c, t5, [])                 # cancels at the first question
    check(asked == ["What's Ravi's email address?"] and not phone.sent
          and t5.state == TaskState.CANCELLED,
          "an address the user never gave is not used — Zoro asks")

    # 6. No phone connected -> says so at once; a phone error -> honest, draft kept.
    c, _p, _d = make({"to_name": "", "to_email": "a@b.com", "about": "hi"}, phone=False)
    t6 = Task(prompt="send a mail to a@b.com saying hi", device_id="desktop-home", owner="me")
    c.store.create(t6)
    await converse(c, t6, [])
    check(t6.state == TaskState.FAILED and "isn't connected" in t6.summary,
          f"no phone: says so before drafting ({t6.summary})")
    c, phone, _d = make({"to_name": "", "to_email": "a@b.com", "about": "hi"},
                        reply={"ok": False, "error": "your phone is locked — unlock it and "
                                                     "ask me to send it again"})
    await c.memory.add("me", "My name for signing emails is Gowrav", kind="profile")
    t7 = Task(prompt="send a mail to a@b.com saying hi", device_id="android-p1", owner="me")
    c.store.create(t7)
    await converse(c, t7, ["send"])
    check(t7.state == TaskState.FAILED and "locked" in t7.summary and "Subject:" in t7.summary,
          f"phone locked: honest failure with the draft ({t7.summary[:80]})")


async def main() -> None:
    units()
    await flows()
    print(f"\nEMAIL PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
