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
from app.voice.session import Pending as vs_Pending       # noqa: E402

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


async def over_music_and_stop() -> None:
    """Spoken over music: verify hands back only the user's part; ignored talk is never
    captioned; 'stop the task' inside a sentence beats a pending question."""
    stt_heard, sent, ops, created = [], [], [], []

    async def stt(wav):
        stt_heard.append(wav)
        return {b"MINE": ("Can you increase the volume?", 0.8),
                b"CHAT": ("That's the thing.", 0.31)}[wav]

    async def verify(pcm):
        return (0.71, b"MINE") if pcm.startswith(b"MUSIC") else 0.8

    async def lookup(tid):
        return _Task()

    async def ctl(tid, op, **a):
        ops.append((op, a))
        return True

    async def create(text):
        created.append(text)
        return "t2"

    async def tts(text):
        return None
    q: asyncio.Queue = asyncio.Queue()
    b = Backend(create_task=create, lookup=lookup, ctl=ctl, subscribe=lambda: q,
                unsubscribe=lambda _q: None, stt=stt, tts=tts, verify=verify,
                verify_threshold=0.45)
    s = VoiceSession("desk-me3", "desktop-me", b)

    class T:
        async def send_json(self, m):
            sent.append(m)

        async def send_audio(self, f): ...
    s.transport = T()
    s.task_id = "t1"
    await s.handle_json({"type": "engaged", "on": True})
    import app.voice.session as vs
    real = vs.pcm_to_wav
    vs.pcm_to_wav = lambda pcm: pcm
    worker = asyncio.create_task(s._turn_loop())
    try:
        await s._turns.put(("audio", b"MUSIC" + b"\x00" * 64, 8400, False))
        await s._turns.put(("audio", b"CHAT", 1240, False))
        for _ in range(50):
            if len(s.turns) >= 2:
                break
            await asyncio.sleep(0.02)
    finally:
        worker.cancel()
        vs.pcm_to_wav = real
    check(stt_heard[0] == b"MINE" and s.turns[0]["intent"] == "side_command"
          and s.turns[0]["speaker_similarity"] == 0.71,
          "a command spoken over music: only the user's part is transcribed and obeyed")
    shown = [m["text"] for m in sent if m.get("type") == "transcript"]
    check(s.turns[1]["intent"].startswith("ignored") and shown == ["Can you increase the volume?"],
          f"ignored side talk is not shown as 'you said' ({shown})")

    s.pending = vs.Pending("ask", task_id="t1")
    s._verified = True
    ops.clear()
    reply, intent = await s._route("Moment. Zoro currently stop the task and do a new task.",
                                   0.645, "voice", 5840)
    check(intent == "cancel" and ops[0][0] == "cancel" and "What should I do" in reply,
          f"'stop the task' inside a sentence cancels, even with a question pending ({intent})")
    s.task_id, ops[:] = "t1", []
    reply, intent = await s._route("Stop this task and open YouTube instead", 0.8, "voice", 3000)
    check(intent == "new_task" and ops[0][0] == "cancel" and created[-1] == "open YouTube",
          f"'stop this task and open YouTube instead' -> cancel, then start it ({intent} {reply} {created[-1:]})")


async def voice_approvals() -> None:
    """The user approves code by voice — but only in their VERIFIED voice; payments stay
    app-only. Controls said during a question don't answer it."""
    ops = []

    async def lookup(tid):
        return _Task()

    async def ctl(tid, op, **a):
        ops.append((op, a))
        return (True, "") if op == "decide_approval" else True

    async def nothing(*a, **k):
        return None
    q: asyncio.Queue = asyncio.Queue()
    b = Backend(create_task=nothing, lookup=lookup, ctl=ctl, subscribe=lambda: q,
                unsubscribe=lambda _q: None, stt=nothing, tts=nothing)
    s = VoiceSession("desk-me4", "desktop-me", b)
    s.task_id = "t1"
    await s.handle_json({"type": "engaged", "on": True})
    said = s._narrate({"kind": "approval", "data": {"approval": {
        "approval_id": "a1", "risk_level": 3, "voice_ok": False,
        "purpose": "Increase the system volume by 10 percent."}}})
    check("increase the system volume" in said and "Say yes" in said,
          f"Zoro says what the code is for and asks for a spoken yes ({said})")
    s._verified = False
    reply, intent = await s._route("Yes.", 0.8, "voice", 600)
    check(intent == "approval_needs_app" and not ops,
          "a yes that didn't pass the voiceprint can't run code")
    s._verified = True
    reply, intent = await s._route("Yes, run it.", 0.8, "voice", 900)
    check(intent == "approve" and ops[-1][0] == "decide_approval" and ops[-1][1]["approved"]
          and "voiceprint verified" in ops[-1][1]["note"],
          "the user's own verified 'yes' approves the code (audited as such)")
    s._narrate({"kind": "approval", "data": {"approval": {"approval_id": "a2", "risk_level": 4}}})
    reply, intent = await s._route("Yes.", 0.9, "voice", 600)
    check(intent == "approval_needs_app", "payments / sign-ins still need the app")
    ops.clear()
    s._narrate({"kind": "approval", "data": {"approval": {"approval_id": "a3", "risk_level": 3,
                                                          "voice_ok": False}}})
    reply, intent = await s._route("Zoro, can you clear all the tabs?", 0.8, "voice", 2000)
    check(intent == "guide" and ops[-1][0] == "guide" and s.pending.kind == "approval",
          "something else said during an approval is passed on, the approval stays open")
    s.pending = vs_Pending("ask", task_id="t1")
    ops.clear()
    reply, intent = await s._route("Song play hodgkin. Can you increase the volume?", 0.7,
                                   "voice", 3000)
    check(intent == "side_command" and ops[-1][0] == "guide" and s.pending.kind == "ask",
          "'increase the volume' during a question runs aside; the question stays open")
    reply, intent = await s._route("Roshini. Roshini.", 0.41, "voice", 1500)
    check(intent == "answer", "a verified voice's answer isn't rejected for low STT confidence")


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
    # Live: the desktop had a voiceprint, the phone answered anyone; then a PC-made print
    # merged with the phone's blurred both mics. Prints are per device; a device without
    # its own is checked against every print on the account, one with its own only on it.
    acct = speaker.VoiceprintStore(d / "acct.json")
    acct.add("desktop-vp40ov1", e["v0_0"])
    acct.add("desktop-vp40ov1", e["v0_1"])
    phone = speaker.VoiceprintStore(d / "acct.json").prints("android-x")
    check(len(phone) == 1 and speaker.similarity(phone[0], e["v0_2"]) > 0.6
          and speaker.similarity(phone[0], e["v1_2"]) < 0.4,
          "a device with no print of its own is checked against the desktop's: same voice")
    acct.add("android-x", e["v0_2"])
    again2 = speaker.VoiceprintStore(d / "acct.json")
    own = again2.prints("android-x")
    check(len(own) == 1 and speaker.similarity(own[0], e["v0_2"]) > 0.99
          and len(again2.prints("browser-y")) == 2 and again2.total() == 3
          and again2.clips("android-x") == 1,
          "a device with its own print is checked only on it (same mic); others use all")
    again2.clear_all()
    check(speaker.VoiceprintStore(d / "acct.json").prints("android-x") == []
          and again2.total() == 0, "forget my voice clears it for every device")
    # Spoken OVER another voice (music/chatter): the whole clip fails, a window finds it.
    import numpy as np
    w = {f.stem: np.frombuffer(f.read_bytes()[44:], dtype=np.int16).astype(np.float32)
         for f in files}
    mix = np.concatenate([w["v1_0"], w["v1_1"], w["v1_2"]])
    off = len(mix) // 3
    mix[off:off + len(w["v0_2"])] += w["v0_2"]
    mix = np.clip(mix, -32768, 32767).astype(np.int16).tobytes()
    whole = speaker.similarity(speaker.embed(mix), vp0)
    best, part = speaker.best_window(mix, vp0, 0.55)
    other = np.concatenate([w["v1_0"], w["v1_1"], w["v1_2"]]).astype(np.int16).tobytes()
    o_best, o_part = speaker.best_window(other, vp0, 0.55)
    check(whole < 0.45 and best >= 0.55 and part is not None and len(part) < len(mix) / 2
          and o_part is None,
          f"over another voice: whole clip {whole:.2f} fails, best window {best:.2f} passes "
          f"({len(part) / 32000:.1f}s kept); the other voice alone never does ({o_best:.2f})")


async def main() -> None:
    await session_rules()
    await quiet_rules()
    await over_music_and_stop()
    await voice_approvals()
    model_separation()
    print(f"\nSPEAKER PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
