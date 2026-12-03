"""
LIVE desktop voice check (needs GROQ_API_KEY in backend/.env for Whisper + TTS).

Runs the real server code in-process (memory only: no database, no Redis), the real
desktop engine + voice relay, and speaks to it with synthesized WAVs — no microphone, no
speakers. The agent's AI decisions are scripted (this checks voice, not planning):

  1. a TYPED task needs a new app -> the app's permission prompt opens
  2. spoken "Allow."            -> the prompt is answered by voice, the task continues
  3. spoken "Hey Zoro, stop."   -> the typed task is cancelled by voice

    python -m tests.live_desktop_voice <dir with allow.wav and stop.wav>

The WAVs are 16 kHz mono PCM16 (e.g. Windows System.Speech SetOutputToWaveFile).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["EMBEDDING_BACKEND"] = "hashing"
os.environ["MCP_CONFIG_PATH"] = "does-not-exist.json"
os.environ["MEMORY_LEARN"] = "false"
os.environ["BROWSER_ENABLED"] = "false"
os.environ["RESEARCH_ENABLED"] = "false"

ROOT = Path(__file__).resolve().parents[2]
sys.path.append(str(ROOT / "desktop"))

from onepiece_desktop.engine import Engine                # noqa: E402

from app.agent.state import TaskState                     # noqa: E402
from app.mobile.schema import ActionType, AgentAction     # noqa: E402
from tests.test_desktop import TITLE, start_app, stop_app  # noqa: E402

# tests.test_desktop blanks GROQ_API_KEY on import (its tests run offline); this live check
# needs Whisper, so take the key back from backend/.env (never printed).
for _line in (Path(__file__).resolve().parents[1] / ".env").read_text(encoding="utf-8").splitlines():
    if _line.startswith("GROQ_API_KEY="):
        os.environ["GROQ_API_KEY"] = _line.split("=", 1)[1].strip().strip('"')


def free_port() -> int:
    import socket
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        return so.getsockname()[1]

PASS = FAIL = 0


def check(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print(("PASS " if cond else "FAIL ") + label)


class VoiceWindow:
    """Plays the Zoro window: JSON events + Zoro's speech frames. Clicks nothing."""

    def __init__(self, ws):
        self.ws, self.events, self.audio_frames = ws, [], 0
        self._reader = asyncio.create_task(self._read())

    async def _read(self):
        try:
            async for raw in self.ws:
                if isinstance(raw, bytes):
                    self.audio_frames += 1
                    continue
                self.events.append(json.loads(raw))
        except Exception:
            pass

    async def send(self, m):
        await self.ws.send(json.dumps(m))

    def of(self, t):
        return [e for e in self.events if e["type"] == t]

    def voice(self, t):
        return [e["event"] for e in self.of("voice") if e["event"].get("type") == t]

    async def wait(self, pred, timeout=30.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return True
            await asyncio.sleep(0.1)
        return pred()

    async def quiet(self, settle: float = 1.5, timeout: float = 30.0):
        """Wait until Zoro has finished speaking: every sentence ended, nothing new for
        `settle` seconds (a question can be several sentences)."""
        end, last, seen = time.monotonic() + timeout, time.monotonic(), -1
        while time.monotonic() < end:
            n = len(self.events) + self.audio_frames
            if n != seen:
                seen, last = n, time.monotonic()
            done = len(self.voice("speak_end")) >= len(self.voice("speak"))
            if done and time.monotonic() - last >= settle:
                return
            await asyncio.sleep(0.1)

    async def say(self, wav: Path):
        """Stream a WAV like the mic would: 20 ms frames in real time, then silence."""
        pcm = wav.read_bytes()[44:] + b"\x00" * (640 * 70)
        for i in range(0, len(pcm) - 639, 640):
            await self.ws.send(pcm[i:i + 640])
            await asyncio.sleep(0.02)


async def main(wavs: Path) -> None:
    import httpx
    import uvicorn
    import websockets
    from app.main import app
    from app.config import get_settings
    if not get_settings().groq_api_key:
        print("SKIP: no GROQ_API_KEY (needed for Whisper)")
        return

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                           lifespan="on", timeout_graceful_shutdown=5))
    srv = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    p = start_app()                               # the harmless CineTest test window
    eng = Engine(home=Path(tempfile.mkdtemp(prefix="zoro-voice-")), input_mode="patterns")
    try:
        c = app.state.controller

        async def plan(task):
            task.goal, task.skill = task.prompt, "generic"
            task.plan = ["open CineTest", "wait"]
            task.set_state(TaskState.PLANNING)
        c._plan_phase = plan

        async def decide(task, skill, screen, feedback=""):
            if screen.activity.startswith("Open apps"):
                return AgentAction(type=ActionType.OPEN_APP, text=TITLE,
                                   thought="Switch to the CineTest window.")
            # Alternate harmless steps so Zoro's own loop guard doesn't end the task first.
            if len(task.history) % 2:
                return AgentAction(type=ActionType.SCROLL, direction="down", thought="Look around.")
            return AgentAction(type=ActionType.WAIT, seconds=2, thought="Waiting.")
        c._decide = decide

        eport = await eng.start()
        ui = VoiceWindow(await websockets.connect(f"ws://127.0.0.1:{eport}/?token={eng.token}",
                                                  max_size=None))
        adm = {"Authorization": f"Bearer {app.state.auth.issue_admin()}"}
        async with httpx.AsyncClient(base_url=base, timeout=20) as h:
            code = (await h.post("/v1/devices/pair/start", headers=adm)).json()["code"]
        await ui.send({"type": "pair", "server": base, "code": code})
        await ui.wait(lambda: any(e.get("connected") for e in ui.of("server")))

        # 1) a typed task needs an app -> permission prompt
        await ui.send({"type": "start_task", "prompt": "Use CineTest and wait there"})
        check(await ui.wait(lambda: ui.of("permission_request"), 60),
              f"typed task -> permission prompt ({(ui.of('permission_request') or [{}])[0].get('exe')})")

        # 2) talk: the voice session learns about the prompt + the running task
        await ui.send({"type": "voice_start"})
        check(await ui.wait(lambda: ui.voice("ready"), 15), "voice conversation opens")
        check(await ui.wait(lambda: any("May I use" in (e.get("text") or "")
                                        for e in ui.voice("speak") + ui.voice("say")), 20),
              "Zoro asks out loud: 'May I use …? Say yes, always, or no.'")
        # Answer AFTER Zoro has finished asking (both sentences): speech that overlaps Zoro's
        # own voice is treated as a possible echo — on purpose (it must never hear itself
        # say "yes").
        await ui.quiet()
        await ui.say(wavs / "allow.wav")
        ok = await ui.wait(lambda: ui.of("permission_decided"), 25)
        heard = [e.get("text") for e in ui.voice("transcript") if e.get("final")]
        check(ok and ui.of("permission_decided")[0]["decision"] == "once",
              f"spoken 'Allow.' answers the prompt (heard {heard})")
        tid = eng.task_id
        allowed = lambda: any(h.startswith("open app") and "REFUSED" not in h  # noqa: E731
                              for h in app.state.store.get(tid).history)
        check(await ui.wait(allowed, 30),
              f"...and the task continues with the app ({app.state.store.get(tid).history[-2:]})")

        # 3) stop the TYPED task by voice
        await ui.quiet()
        await ui.say(wavs / "stop.wav")
        ok = await ui.wait(lambda: app.state.store.get(tid).state == TaskState.CANCELLED, 25)
        heard = [e.get("text") for e in ui.voice("transcript") if e.get("final")]
        check(ok, f"spoken 'Hey Zoro, stop.' cancels the typed task (heard {heard})")
        check(await ui.wait(lambda: any(r.get("state") == "CANCELLED" for r in ui.of("result")), 15),
              "...and the app shows it stopped")
        print(f"(Zoro spoke {ui.audio_frames * 20 / 1000:.1f} s of audio)")
        if os.environ.get("DEBUG_EVENTS"):
            for sess in app.state.voice.sessions.values():
                for t in sess.turns:
                    print("  TURN", t["transcript"], "->", t["intent"], "conf", t["confidence"],
                          "ms", t["speech_ms"])
            for e in ui.events:
                ev = e.get("event") or {}
                if e["type"] in ("permission_request", "permission_decided", "result", "task") or                         ev.get("type") in ("transcript", "speak", "say", "local_answer"):
                    print("  EV", e["type"], json.dumps(ev or {k: e.get(k) for k in ("id", "decision", "state")})[:160])
        await ui.send({"type": "voice_stop"})
    finally:
        await eng.stop()
        stop_app(p)
        server.should_exit = True
        await srv
    print(f"\nLIVE DESKTOP VOICE: {PASS} passed, {FAIL} failed")


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
