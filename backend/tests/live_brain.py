"""Live: the conversational brain on the REAL model, with the user's own transcripts.

    python -m tests.live_brain      (needs GROQ_API_KEY in backend/.env)
"""
from __future__ import annotations

import asyncio
import time

from app.config import get_settings
from app.llm.router import LLMRouter
from app.voice.brain import build_context, decide


class T:
    def __init__(self, prompt, state, summary="", history=()):
        from app.agent.state import TaskState
        self.prompt, self.state, self.summary = prompt, TaskState(state), summary
        self.history = list(history)


SONG = T("Can you play the song Roshni Roshini?", "COMPLETED",
         "[OK] Playing 'Roshni Se Official Audio Song - Asoka' on YouTube")
RUNNING_SONG = T("play Roshni Roshni", "RUNNING", "",
                 ["call youtube.search(...) -> ok", "open app https://youtube.com/watch?v=x"])
CANVA = T("make a birthday card on Canva saying Happy Birthday", "RUNNING", "",
          ["call canva.make-design -> ok", "tap #12 'Happy' -> text box"])

# (what was said, task, active, pending kind, pending text, dialog, expected intents)
CASES = [
    ("Play. Roshani. Roshani.", None, False, "", "", [], {"do"}),
    ("I meant it is Roshni, Roshni.", SONG, False, "", "",
     [("User", "Can you play the song Roshni Roshini?"),
      ("Zoro", "Playing 'Roshni Se Official Audio Song - Asoka' on YouTube.")], {"do", "replace"}),
    ("I meant, do you know telugu language?", SONG, False, "", "", [], {"chat"}),
    ("Roshini. Roshini.", RUNNING_SONG, True, "ask",
     "Which song would you like to play on YouTube?", [], {"answer"}),
    ("Meanwhile can you increase the system volume?", RUNNING_SONG, True, "", "", [],
     {"side"}),
    ("no no, play Kesariya instead", RUNNING_SONG, True, "", "", [], {"replace"}),
    ("I said happy birthday Roshini, not just happy", CANVA, True, "", "", [], {"guide"}),
    ("That's the thing. I told him already, he's been checking me.", CANVA, True, "", "",
     [], {"ignore"}),
    ("Okay.", RUNNING_SONG, True, "", "", [], {"ignore", "chat"}),
    ("thanks Zoro, that's perfect", SONG, False, "", "", [], {"chat"}),
    ("who sang it?", SONG, False, "", "",
     [("User", "play the song Roshni Se"), ("Zoro", "Playing 'Roshni Se' on YouTube.")], {"do"}),
    ("what are you doing right now", CANVA, True, "", "", [], {"status", "chat"}),
    ("stop the music and tell me the weather in Hyderabad", RUNNING_SONG, True, "", "", [],
     {"replace", "do"}),
]


async def main() -> None:
    llm = LLMRouter(get_settings())
    ok = 0
    for said, task, active, pk, pt, dialog, want in CASES:
        ctx = build_context(dialog=dialog, task=task, active=active, pending_kind=pk,
                            pending_text=pt, heard=said, source="voice", confidence=0.6,
                            verified=True)
        t0 = time.monotonic()
        d = await decide(llm.complete_json_fast, ctx, timeout_s=15)
        ms = (time.monotonic() - t0) * 1000
        good = d is not None and d.intent in want
        ok += good
        print(f"{'OK ' if good else 'BAD'} {ms:5.0f} ms  {said!r}\n      -> "
              f"{d.__dict__ if d else None}")
    print(f"\nLIVE BRAIN: {ok}/{len(CASES)} as expected")


if __name__ == "__main__":
    asyncio.run(main())
