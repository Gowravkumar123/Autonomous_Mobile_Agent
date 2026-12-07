"""Conversational brain — routing decisions executed by the voice session (offline, with a
scripted model). The live check against the real model is tests/live_brain.py.

    python -m tests.test_brain
"""
from __future__ import annotations

import asyncio
import os

os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RESEARCH_ENABLED", "false")

from app.agent.state import TaskState                      # noqa: E402
from app.voice.brain import BRAIN_SYSTEM, build_context, decide   # noqa: E402
from app.voice.session import Backend, Pending, VoiceSession     # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    assert cond, f"FAIL: {label}"
    PASS += 1
    print(f"PASS {label}")


class _Task:
    def __init__(self, state="RUNNING", prompt="play a song", summary=""):
        self.state = TaskState(state)
        self.goal = self.prompt = prompt
        self.history, self.summary, self.error = ["open app https://youtube.com/watch?v=x"], summary, ""
        self.owner = self.device_id = "desktop-me"
        self.reported_done = state != "RUNNING"


def rig(task_state="RUNNING", replies=None, fail=False):
    ops, created, seen = [], [], []
    tasks = {"t1": _Task(task_state, summary="[OK] Playing 'Roshni Se' on YouTube")}

    async def lookup(tid):
        return tasks.get(tid)

    async def ctl(tid, op, **a):
        ops.append((op, a))
        if op == "cancel":
            tasks[tid].state = TaskState("CANCELLED")
        return (True, "") if op == "decide_approval" else True

    async def create(text):
        created.append(text)
        tasks["t2"] = _Task("RUNNING", text)
        return "t2"

    async def nothing(*a, **k):
        return None
    script = list(replies or [])

    async def think(system, user, **kw):
        seen.append(user)
        if fail:
            raise RuntimeError("model down")
        return script.pop(0)
    q: asyncio.Queue = asyncio.Queue()
    b = Backend(create_task=create, lookup=lookup, ctl=ctl, subscribe=lambda: q,
                unsubscribe=lambda _q: None, stt=nothing, tts=nothing, think=think)
    s = VoiceSession("desk-brain", "desktop-me", b)
    s.task_id = "t1"
    s._engaged = True                     # the desktop app's conversation mode
    return s, ops, created, seen


async def main() -> None:
    # The live failures, one by one.
    s, ops, created, seen = rig("COMPLETED", [{"intent": "do", "command":
                                               "play the song Roshni Roshni on YouTube",
                                               "say": "Playing Roshni Roshni."}])
    s.dialog.extend([("User", "Can you play the song Roshni Roshini?"),
                     ("Zoro", "Playing 'Roshni Se' on YouTube.")])
    reply, intent = await s._route("I meant it is Roshni, Roshni.", 0.7, "text")
    check(created == ["play the song Roshni Roshni on YouTube"] and intent == "new_task"
          and reply == "Playing Roshni Roshni.",
          "'I meant it is Roshni, Roshni' after a wrong song -> redo it, corrected (live: a "
          "blank task asking what to do with Roshni)")
    check("Roshni Se" in seen[0] and "LAST TASK (finished)" in seen[0]
          and "Can you play the song Roshni Roshini?" in seen[0],
          "the brain sees the conversation and the last task's result")

    s, ops, created, seen = rig("RUNNING", [{"intent": "replace",
                                             "command": "play Kesariya on YouTube"}])
    reply, intent = await s._route("no no, play Kesariya instead", 0.8, "text")
    check(intent == "replace" and ops[0][0] == "cancel" and created == ["play Kesariya on YouTube"],
          "'play Kesariya instead' mid-task -> stop it and start the new one")

    s, ops, created, seen = rig("RUNNING", [{"intent": "answer", "text": "Roshni Roshni"}])
    s.pending = Pending("ask", "t1", text="Which song would you like to play?")
    reply, intent = await s._route("Roshini. Roshini.", 0.42, "text")
    check(intent == "answer" and ops[0] == ("resolve_answer",
                                            {"facts": {"clarification_answer": "Roshni Roshni"}})
          and "Which song" in seen[0],
          "an answer to Zoro's question is cleaned up and delivered")

    s, ops, created, seen = rig("RUNNING", [{"intent": "guide",
                                             "text": "make the text say Happy Birthday Roshini"}])
    reply, intent = await s._route("I said happy birthday Roshini", 0.8, "text")
    check(intent == "guide" and ops[0] == ("guide", {"text":
                                                     "make the text say Happy Birthday Roshini"}),
          "a correction for the running task goes to it")

    s, ops, created, seen = rig("COMPLETED", [{"intent": "chat", "say":
                                               "Yes — I understand Telugu."}])
    reply, intent = await s._route("haha you're funny, you know that", 0.8, "text")
    check(intent == "chat" and reply == "Yes — I understand Telugu." and not created and not ops,
          "chat is just a reply (no task)")
    s, ops, created, seen = rig("COMPLETED", [])
    await s._route("I meant, do you know telugu language?", 0.8, "text")
    check(created == ["I meant, do you know telugu language?"] and not seen,
          "a question about Zoro goes to its capability answer (fast lane), not the brain")

    s, ops, created, seen = rig("RUNNING", [{"intent": "ignore"}])
    reply, intent = await s._route("That's the thing, I told him already.", 0.6, "voice")
    check(intent == "ignored_brain" and reply == "" and not ops,
          "side talk with friends: silence, the task untouched")

    s, ops, created, seen = rig("RUNNING", [{"intent": "approve"}])
    s.pending = Pending("approval", "t1", "ap1", 3, code=True)
    s._verified = False
    reply, intent = await s._route("yeah go ahead and run that script please now", 0.9, "voice")
    check(intent == "approval_needs_app" and not any(o == "decide_approval" for o, _ in ops),
          "the brain can't bypass the rules: an unverified voice can't approve code")

    s, ops, created, seen = rig("COMPLETED", [])
    reply, intent = await s._route("play Shape of You", 0.9, "text")
    check(created == ["play Shape of You"] and not seen,
          "a plain command skips the model (no added delay)")
    s, ops, created, seen = rig("RUNNING", [])
    reply, intent = await s._route("increase the volume", 0.9, "text")
    check(intent == "side_command" and not seen and ops[0][0] == "guide",
          "volume mid-task: instant, no model call")

    s, ops, created, seen = rig("COMPLETED", fail=True)
    reply, intent = await s._route("could you find me a good biryani place nearby", 0.9, "text")
    check(created == ["could you find me a good biryani place nearby"],
          "model down -> the rule-based routing still answers")
    d = await decide(lambda *a, **k: asyncio.sleep(0, {"intent": "dance"}), "x")
    check(d is None, "an unknown decision is rejected (falls back to the rules)")

    ctx = build_context(dialog=[], task=None, active=False, pending_kind="", pending_text="",
                        heard="Play. Roshani. Roshani.", source="voice", confidence=0.41,
                        verified=True)
    check("confidence 0.41" in ctx and "voiceprint verified" in ctx and "nothing running" in ctx
          and "Roshani" in BRAIN_SYSTEM, "context says how it was heard")
    print(f"\nBRAIN PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
