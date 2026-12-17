"""
freefall-style reliability pieces, offline:
  - PC: stale-target check, settle wait, typed-text read-back, password blackout
  - server: the cheap 'already done?' check and when it may run
  - voice: early end of turn on a complete instant command (voiceprint first, one STT call)
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

os.environ["AUTH_SECRET"] = "test-secret-" + "f" * 40
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["GROQ_API_KEY"] = ""

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "desktop"))

import numpy as np                                                # noqa: E402

from app.agent import quick_done                                  # noqa: E402
from app.agent.graph import _quick_check_ok                       # noqa: E402
from app.agent.state import Task                                  # noqa: E402
from app.mobile.schema import ScreenObservation, UiElement        # noqa: E402
from app.voice.audio import RATE, tone                            # noqa: E402
from app.voice.session import Backend, VoiceSession, early_command  # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    assert cond, f"FAIL: {label}"
    PASS += 1
    print("PASS", label)


# ---------------------------------------------------------------- PC helpers
def desktop() -> None:
    from PIL import Image
    from onepiece_desktop.uia import black_out, stale_reason, typed_ok, wait_settled

    class Rect:
        def __init__(self, w=80, h=20):
            self.w, self.h = w, h

        def width(self):
            return self.w

        def height(self):
            return self.h

    class Ctl:
        def __init__(self, name="Send", role="ButtonControl", rect=None, gone=False):
            self._n, self.ControlTypeName, self._r, self.gone = name, role, rect or Rect(), gone

        @property
        def Name(self):
            if self.gone:
                raise RuntimeError("element not available")
            return self._n

        @property
        def BoundingRectangle(self):
            return self._r

    meta = {"role": "Button", "name": "Send"}
    check(stale_reason(Ctl(), meta, 4) == "", "same element -> not stale")
    check(stale_reason(Ctl(name="Delete"), meta, 4).startswith("stale_target: #4 now reads 'Delete'"),
          "the button under #4 now says Delete -> stale (no click)")
    check("no longer on screen" in stale_reason(Ctl(gone=True), meta, 4), "element gone -> stale")
    check("changed" in stale_reason(Ctl(role="EditControl"), meta, 4), "role changed -> stale")
    check("no longer visible" in stale_reason(Ctl(rect=Rect(0, 0)), meta, 4), "zero size -> stale")
    check(stale_reason(Ctl(name="hello", role="EditControl"), {"role": "Edit", "name": ""}, 2, names=False) == "",
          "typing: a field's name following its text is not 'stale'")
    check(stale_reason(Ctl(), {"role": "Document", "password": False}, 0) == "",
          "page/dialog pseudo-elements (nothing recorded) are never stale")

    check(typed_ok("1000", "1,000") and typed_ok("Hello World", "hello world ") and
          typed_ok("x", None), "read-back is lenient about formatting; unreadable = ok")
    check(not typed_ok("Happy Birthday", "Happy BirthdayHappy Birthday"[:5]) and
          not typed_ok("Roshan", ""), "read-back catches a write that didn't stick")

    t = [0.0]
    sleep = lambda s: t.__setitem__(0, t[0] + s)                  # noqa: E731
    clock = lambda: t[0]                                          # noqa: E731
    seq = iter(["a", "b", "c", "c", "x"])
    check(wait_settled(lambda: next(seq), sleep=sleep, clock=clock) and t[0] < 0.7,
          f"settle: moves on once two frames match ({t[0]:.2f}s, not a fixed wait)")
    t[0] = 0.0
    n = iter(range(100))
    check(not wait_settled(lambda: next(n), sleep=sleep, clock=clock) and 1.5 <= t[0] <= 1.8,
          "settle: an animating screen is capped at ~1.5 s")
    t[0] = 0.0
    check(not wait_settled(lambda: None, sleep=sleep, clock=clock) and t[0] < 0.4,
          "settle: hidden window -> short fixed pause")

    img = Image.new("RGB", (200, 100), "white")
    out = black_out(img, [[110, 220, 150, 240]], ox=100, oy=200)
    check(out.getpixel((25, 30)) == (0, 0, 0) and out.getpixel((80, 80)) == (255, 255, 255)
          and img.getpixel((25, 30)) == (255, 255, 255),
          "password field blacked out in the screenshot (window offset applied, copy only)")


# ---------------------------------------------------------------- quick done
def el(ref, text, role="TextView", **kw):
    return UiElement(ref=ref, role=role, text=text, **kw)


class FastLLM:
    def __init__(self, reply):
        self.reply, self.calls = reply, 0

    async def complete_json_fast(self, system, user, **kw):
        self.calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class Skill:
    min_actions_before_success = 1
    confirm_after_approval = False


async def quick() -> None:
    screen = ScreenObservation(app_package="com.whatsapp", activity="Chat",
                               elements=[el(0, "Roshan"), el(1, "See you at 6"),
                                         el(2, "Delivered", desc="message delivered")])
    task = Task(prompt="send 'see you at 6' to Roshan on WhatsApp", owner="u")
    task.goal = task.prompt
    task.history = ["type 'see you at 6'", "tap #5 'Send'"]

    check(await quick_done.check(FastLLM({"done": True, "evidence": "Delivered"}), task, screen)
          == "Delivered", "done + evidence on screen -> ends the task")
    check(await quick_done.check(FastLLM({"done": True, "evidence": "Message sent!"}), task,
                                 screen) == "", "evidence NOT on screen -> ignored (no guess)")
    check(await quick_done.check(FastLLM({"done": False, "evidence": ""}), task, screen) == "",
          "not done -> keep going")
    check(await quick_done.check(FastLLM(RuntimeError("groq down")), task, screen) == "",
          "fast model down -> the check is skipped, never breaks the task")

    state = {"last_changed": True}
    check(_quick_check_ok(task, Skill(), state), "runs after a visible change on a UI task")
    check(not _quick_check_ok(task, Skill(), {"last_changed": False}),
          "not after an action that changed nothing")
    info = Task(prompt="what movies are showing at PVR today?", owner="u")
    info.goal, info.history = info.prompt, ["tap #3 'Movies'"]
    check(not _quick_check_ok(info, Skill(), state), "not for questions (they need an answer)")
    refused = Task(prompt="open settings", owner="u")
    refused.goal, refused.history = refused.prompt, ["tap #2 -> REFUSED: stale_target"]
    check(not _quick_check_ok(refused, Skill(), state), "not right after a refused action")

    class Pay(Skill):
        confirm_after_approval = True
    check(not _quick_check_ok(task, Pay(), state), "not before a needed approval was granted")
    api = Task(prompt="send mail", owner="u", executor="api")
    api.goal, api.history = api.prompt, ["call email"]
    check(not _quick_check_ok(api, Skill(), state), "not for API tasks (no screen)")


# ---------------------------------------------------------------- voice
def speech(ms: int) -> bytes:
    return bytes(np.frombuffer(tone(ms, 180, -18), "<i2").astype(np.int32)
                 .__add__(np.frombuffer(tone(ms, 360, -22), "<i2"))
                 .clip(-32767, 32767).astype("<i2"))


def quiet(ms: int) -> bytes:
    rng = np.random.default_rng(1)
    amp = 32767 * 10 ** (-60 / 20)
    return (rng.standard_normal(RATE * ms // 1000) * amp).clip(-32767, 32767).astype("<i2").tobytes()


async def voice_case(heard: str, sim=0.8):
    calls = {"stt": 0, "verify": 0}
    turns: list = []

    async def stt(wav):
        calls["stt"] += 1
        return heard, 0.9

    async def verify(pcm):
        calls["verify"] += 1
        return sim

    async def nothing(*a, **k):
        return None
    b = Backend(create_task=nothing, lookup=nothing, ctl=nothing, subscribe=asyncio.Queue,
                unsubscribe=lambda q: None, stt=stt, tts=nothing, verify=verify)
    s = VoiceSession("ff", "phone", b)

    async def handle(source, text, stt_ms, conf, speech_ms, overlapped=False, **kw):
        turns.append((text, stt_ms))
        return ""
    s._handle_turn = handle
    loop = asyncio.create_task(s._turn_loop())
    await s.feed_audio(quiet(300) + speech(700))
    fed = 0
    while not turns and fed < 1000:              # silence until the turn ends
        await s.feed_audio(quiet(20))
        fed += 20
        await asyncio.sleep(0.01)
    loop.cancel()
    return turns, calls, fed


async def voice() -> None:
    check(early_command("Zoro, volume up") and early_command("lift the call") and
          early_command("pause the song") and early_command("lock my PC") and
          early_command("hang up"), "complete instant commands qualify for an early end")
    check(not early_command("call Roshan") and not early_command("add Roshan") and
          not early_command("what's the weather") and not early_command(""),
          "names ('call Ro…' could dial the wrong person) and questions never end early")

    turns, calls, fed = await voice_case("volume up")
    check(turns and turns[0][0] == "volume up" and fed < 700,
          f"'volume up' -> turn ends at the pause ({fed} ms of silence, not 700)")
    check(calls["stt"] == 1 and calls["verify"] == 1,
          "voiceprint checked before STT; the transcript is reused (one STT call)")

    turns, calls, fed = await voice_case("volume up", sim=0.2)
    check(not turns and calls["stt"] == 0,
          "someone else's voice -> nothing sent to STT, no early end")

    turns, calls, fed = await voice_case("can you tell me about")
    check(turns and fed >= 700, "an unfinished sentence waits for the normal end of turn")


async def main() -> None:
    desktop()
    await quick()
    await voice()
    print(f"\nFREEFALL PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
