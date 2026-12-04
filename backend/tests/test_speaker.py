"""'Only my voice': voiceprint check in the voice session, plus the speaker model itself.

    python -m tests.test_speaker

The model check needs the WeSpeaker ONNX file (downloaded on first use) and Windows'
built-in voices to make two different speakers; it is skipped elsewhere.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RESEARCH_ENABLED", "false")

from app.agent.state import TaskState                      # noqa: E402
from app.voice.session import Backend, VoiceSession        # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    assert cond, f"FAIL: {label}"
    PASS += 1
    print(f"PASS {label}")


class _Task:
    def __init__(self):
        self.state = TaskState("RUNNING")
        self.goal = self.prompt = "send a WhatsApp message"
        self.history, self.summary, self.error = [], "", ""
        self.owner = self.device_id = "desktop-me"


async def session_rules() -> None:
    stt_calls, ops = [], []
    # Tag byte at the end of the fake audio: o = someone else, m = the user, s = too short.
    sims = {"m": 0.82, "o": 0.21, "s": None}
    said = {"m": ("Stop it.", 0.62), "o": ("You can go to the office and work.", 0.24),
            "s": ("Pause.", 0.37)}
    q: asyncio.Queue = asyncio.Queue()

    async def stt(wav):
        key = wav[-1:].decode()
        stt_calls.append(key)
        return said[key]

    async def verify(pcm):
        return sims[pcm[-1:].decode()]

    async def lookup(tid):
        return _Task()

    async def ctl(tid, op, **a):
        ops.append(op)
        return True

    async def create(text):
        return "t1"

    async def tts(text):
        return None
    b = Backend(create_task=create, lookup=lookup, ctl=ctl, subscribe=lambda: q,
                unsubscribe=lambda _q: None, stt=stt, tts=tts, verify=verify,
                verify_threshold=0.45)
    s = VoiceSession("desk-me", "desktop-me", b)

    class T:
        async def send_json(self, m): ...
        async def send_audio(self, f): ...
    s.transport = T()
    s.task_id = "t1"
    await s.handle_json({"type": "engaged", "on": True})
    import app.voice.session as vs
    real = vs.pcm_to_wav
    vs.pcm_to_wav = lambda pcm: pcm                          # the fake STT reads the tag
    worker = asyncio.create_task(s._turn_loop())
    try:
        for who in ("other", "me", "short"):
            await s._turns.put(("audio", b"\x00" * 64 + who.encode()[:1] if False else
                                b"\x00" * 64 + {"other": b"o", "me": b"m", "short": b"s"}[who],
                                1500, False))
        for _ in range(50):
            if len(s.turns) >= 3:
                break
            await asyncio.sleep(0.02)
    finally:
        worker.cancel()
        vs.pcm_to_wav = real
    intents = [t["intent"] for t in s.turns]
    check(intents[0] == "ignored_other_speaker" and "o" not in stt_calls,
          "another person's voice is dropped BEFORE speech-to-text (never transcribed)")
    check(intents[1] == "cancel" and "cancel" in ops, "the user's own voice is obeyed ('Stop it.')")
    check(intents[2] == "pause" and "s" in stt_calls,
          "a clip too short to judge (a quick 'Pause.') still works")


async def quiet_rules() -> None:
    async def lookup(tid):
        return _Task()
    ops = []

    async def ctl(tid, op, **a):
        ops.append(op)
        return True

    async def nothing(*a, **k):
        return None
    q: asyncio.Queue = asyncio.Queue()
    b = Backend(create_task=nothing, lookup=lookup, ctl=ctl, subscribe=lambda: q,
                unsubscribe=lambda _q: None, stt=nothing, tts=nothing)
    s = VoiceSession("desk-me2", "desktop-me", b)
    s.task_id = "t1"
    await s.handle_json({"type": "engaged", "on": True})
    reply, intent = await s._route("I called him. He's been checking me.", 0.29, "voice", 9260)
    check(reply == "" and intent.startswith("ignored"),
          f"desktop talk: unclear chatter gets no 'didn't catch that' ({intent})")
    reply, intent = await s._route("No, I don't think so.", 0.463, "voice", 1180)
    check(intent == "ignored_busy" and "guide" not in ops,
          "no voiceprint: a vague nearby voice (0.46) can't change the running task")
    reply, intent = await s._route("Make it say Happy Birthday Roshini.", 0.72, "voice", 2000)
    check(intent == "guide", "...a clear instruction still can")
    s._verified = True
    reply, intent = await s._route("Roshini.", 0.42, "voice", 800)
    check(intent == "guide", "...and with a verified voiceprint, a quieter one can too")


def model_separation() -> None:
    if sys.platform != "win32":
        print("SKIP speaker model check (needs Windows voices)")
        return
    from app.voice import speaker
    d = Path(tempfile.mkdtemp())
    ps = (
        "Add-Type -AssemblyName System.Speech;"
        "$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000,"
        "[System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,"
        "[System.Speech.AudioFormat.AudioChannel]::Mono);"
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        "$v = $s.GetInstalledVoices() | % { $_.VoiceInfo.Name } | Select -First 2;"
        "$l = @('Hey Zoro, open YouTube and play some music for me.',"
        "'Please send a message to Roshan saying I will be late.',"
        "'What is the weather like in Bangalore today?');"
        "$i=0; foreach($n in $v){ $j=0; foreach($t in $l){ $x = New-Object "
        "System.Speech.Synthesis.SpeechSynthesizer; $x.SelectVoice($n);"
        f"$x.SetOutputToWaveFile('{d}\\v'+$i+'_'+$j+'.wav', $f); $x.Speak($t); $x.Dispose();"
        "$j++ }; $i++ }")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True, timeout=120)
    files = sorted(d.glob("v*.wav"))
    if len(files) < 6:
        print("SKIP speaker model check (fewer than 2 Windows voices)")
        return
    e = {f.stem: speaker.embed(f.read_bytes()[44:]) for f in files}
    vp0 = (e["v0_0"] + e["v0_1"]) / 2
    same, other = speaker.similarity(vp0, e["v0_2"]), speaker.similarity(vp0, e["v1_2"])
    check(same > 0.6 and other < 0.4 and same - other > 0.3,
          f"the voiceprint recognises its speaker ({same:.2f}) and rejects another ({other:.2f})")
    store = speaker.VoiceprintStore(d / "vp.json")
    store.add("me", e["v0_0"])
    store.add("me", e["v0_1"])
    again = speaker.VoiceprintStore(d / "vp.json")
    check(again.clips("me") == 2 and again.get("me") is not None and again.get("x") is None,
          "voiceprints persist per user (numbers only)")
    again.clear("me")
    check(again.get("me") is None, "forget my voice")


async def main() -> None:
    await session_rules()
    await quiet_rules()
    model_separation()
    print(f"\nSPEAKER PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
