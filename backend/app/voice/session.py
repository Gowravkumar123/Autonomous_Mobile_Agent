"""
Voice session (blueprint 4): MIC -> VAD -> STT -> TURN MANAGER -> the SAME task runtime
-> TTS -> SPEAKER, full-duplex with barge-in, or push-to-talk.

Voice is just another channel into the one orchestrator: a turn either answers the
task's pending question, decides a pending approval, controls the task (stop / pause /
resume / status) or starts a new task — through the same functions the REST API uses,
so policy, approvals and audit are identical. It never gets its own tool path.

Safety (blueprint 7 "Voice approval safety"): a spoken "yes" can approve an ordinary
(Level-3) step, bound to that exact approval id, but NEVER a payment/auth (Level-4)
step — those need the authenticated in-app confirmation. A spoken "no" may always reject.

Transports (WebSocket audio, WebRTC) only move 20 ms PCM16 frames and JSON events in and
out; this class is transport-agnostic and testable without any audio stack.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from ..agent.deploy_intent import deploy_intent, is_software_job
from .audio import FRAME_BYTES, FRAME_MS, Vad, frames, pcm_to_wav, wav_to_pcm16k

log = logging.getLogger("agent.voice")

_YES_WORDS = (r"yes|yeah|yep|yup|sure|ok|okay|go ahead|approve[d]?|confirm(ed)?|do it|"
              r"proceed|please do|go for it")
_NO_WORDS = (r"no|nope|nah|don'?t|do not|reject|deny|decline|cancel( it| that)?|stop")
# An affirmative word + at most a short tail ("Yes, go ahead.") — but a hedge ("yes, but
# change the date") is NOT consent.
YES = re.compile(rf"^\W*({_YES_WORDS})\b(?!.*\b(but|wait|not|don'?t|change|instead)\b)"
                 rf"[\w\s,.!'-]{{0,24}}$", re.I)
NO = re.compile(rf"^\W*({_NO_WORDS})\b[\w\s,.!'-]{{0,24}}$", re.I)
ALLOW = re.compile(r"^\W*(allow|allowed|permit|grant)( it| that| once| this( time)?| chrome| access)?\W*$", re.I)
ALWAYS = re.compile(r"^\W*(always( allow(ed)?)?|allow( it)? always)\W*$", re.I)
DENY = re.compile(r"^\W*(deny|denied|don'?t allow|do not allow|block( it)?|disallow)\W*$", re.I)
STOP = re.compile(r"^\W*(stop|cancel|abort|never ?mind|forget it)\b.{0,20}$", re.I)
# "stop the task" INSIDE a longer sentence (live: "Moment. Zoro currently stop the task and
# do a new task." was taken as the answer to Zoro's pending question).
STOP_ANY = re.compile(r"\b(stop|cancel|abort|end|kill|quit|drop)\s+(?:the\s+|this\s+|that\s+|"
                      r"your\s+|current\s+|ongoing\s+)*(task|job|work|it|everything|"
                      r"what you'?re doing)\b", re.I)
GENERIC_NEW = re.compile(r"^\W*(do\s+)?(a\s+|another\s+|some\s+)?(new|different|other)\s+"
                         r"(task|thing|job)|^\W*(do\s+)?something\s+else", re.I)
PAUSE = re.compile(r"^\W*(pause|hold on|wait( a (sec|second|minute|moment))?)\W*$", re.I)
RESUME = re.compile(r"^\W*(resume|continue|carry on|go on|keep going)\W*$", re.I)
STATUS = re.compile(r"\b(status|what are you doing|where are you|how('?s| is) it going|"
                    r"progress|what'?s happening)\b", re.I)
_SENT = re.compile(r"(?<=[.!?])\s+")
# "Zoro" as Whisper hears it on a phone mic (seen live: "Hi, Juro.").
_NAMES = r"zoro|zorro|zoroo|zoru|juro|jurro|joro|jorro|jiro|jiroh|ziro|soro|sorro|zolo|zaro|jaro|zuro"
NAME_LEAD = re.compile(rf"^\W*(?:(?:hey|hi|hello|ok|okay|yo|oh)\W+)?(?:{_NAMES})\b[\s,.!?:;-]*",
                       re.I)
NAME_TAIL = re.compile(rf"[\s,]+(?:{_NAMES})\W*$", re.I)
# Leading "word," that may be a mishearing of the name (checked fuzzily, see _sounds_like_name).
LEAD_WORD = re.compile(r"^\W*(?:(?:hey|hi|hello|ok|okay|yo|oh)\W+)?([a-z]{3,7})\b[\s,.!?:;-]*", re.I)
_NAME_FORMS = ("zoro", "juro", "jiro", "zorro")
# Real words that sound close to "Zoro" but are not the name.
_NOT_NAME = {"zero", "euro", "euros", "hero", "heroes", "pro", "sorry", "sure", "sir", "door",
             "floor", "four", "your", "yours", "tour", "turn", "zoom", "room", "torro", "giro",
             "jury", "zone", "sorrow", "borrow", "tomorrow", "story", "guru", "who", "hello",
             "hurry", "worry", "car", "jar", "zara", "sara", "laura", "juro"}
# Does an un-named utterance look like a request to an assistant (vs. people chatting)?
REQUEST = re.compile(
    r"\b(book|order|search|find|open|send|call|message|text|play|show|tell|check|buy|get|"
    r"set|remind|compare|look up|read|write|schedule|navigate|reserve|pay|cancel|start|"
    r"what|who|where|when|how|why|which|can you|could you|would you|will you|please|"
    r"help|i want|i need|i'd like)\b", re.I)

# Whisper's stock outputs for noise / silence / breathing (seen live on the phone).
HALLUCINATIONS = {
    "thank you", "thanks", "thank you very much", "thank you so much", "thanks for watching",
    "thank you for watching", "please subscribe", "amen", "bye", "bye bye", "you", "oh", "uh",
    "um", "hmm", "mm", "ah", "okay okay", "so", "the end", "subtitles by the amaraorg community",
}
TERMINAL = {"COMPLETED", "FAILED", "CANCELLED"}


@dataclass
class VoiceConfig:
    mode: str = "duplex"                 # duplex | ptt
    end_silence_ms: int = 700
    min_confidence: float = 0.35
    task_confidence: float = 0.55        # below this a spoken NEW task is read back first
    answer_confidence: float = 0.6       # below this an answer to Zoro's question is re-asked
    progress_every_s: float = 20.0       # spoken status while a task works (0 = off)
    partial_every_s: float = 0.0         # interim transcripts (costs STT calls; 0 = off)
    # freefall-style early turn end: at the first short pause in a SHORT utterance, peek at
    # the words; a complete instant command ("volume up", "lift the call") ends the turn
    # now instead of after end_silence_ms. Same pipeline after that (voiceprint, attention).
    early_commands: bool = True
    early_pause_ms: int = 280
    early_max_ms: int = 3500
    barge_in_bias_db: float = 6.0        # echo guard while the agent is talking
    language: str = ""
    # Attention: Zoro reacts to un-named speech only right after it spoke (follow-ups) or
    # when it is waiting for an answer; otherwise the speech must contain its name.
    attention_after_reply_s: float = 8.0
    attention_on_connect_s: float = 12.0


# The user wants it done on their computer, not where they're talking (the phone).
ON_PC = re.compile(r"\b(on|in|from|using|via|at)\s+(my|the)\s+(pc|laptop|computer|desktop|"
                   r"system|windows|machine)\b|^\s*(pc|laptop|computer|desktop)\s*[:,-]", re.I)

_PC_PREFIX = re.compile(r"^\s*(pc|laptop|computer|desktop)\s*[:,-]\s*", re.I)


def early_command(text: str) -> bool:
    """A complete, name-free instant command — safe to act on before the user's turn would
    normally end. Commands with a NAME (call/add Roshan) never qualify: a pause mid-name
    ("call Ro…") must not dial the wrong person."""
    words = (text or "").strip()
    if not words or len(words.split()) > 8:
        return False
    from ..agent.fastlane import parse
    try:
        c = parse(words)
    except Exception:
        return False
    if c is None:
        return False
    if c.kind in ("volume", "media", "lock"):
        return True
    return c.kind == "call" and (c.arg or "").split(":", 1)[0] in ("answer", "end", "merge")


@dataclass
class Backend:
    """The orchestrator surface voice may use — the same calls as the REST API."""
    create_task: Callable[..., Awaitable[str]]     # (prompt, target="") -> task id
    lookup: Callable[[str], Awaitable[Any]]
    ctl: Callable[..., Awaitable[Any]]
    subscribe: Callable[[], asyncio.Queue]
    unsubscribe: Callable[[asyncio.Queue], None]
    stt: Callable[[bytes], Awaitable[tuple[str, float]]]
    tts: Callable[[str], Awaitable[bytes | None]]
    record_turn: Callable[[dict], None] = lambda t: None
    # Speaker check: similarity of an utterance to the owner's voiceprint, or None when
    # there is no voiceprint / the clip is too short to judge.
    # similarity, or (similarity, the user's part of the clip) when found inside a long clip
    verify: Callable[[bytes], Awaitable[Any]] | None = None
    verify_threshold: float = 0.45
    # The conversational brain's model call (system, user, **kw) -> dict; None = rules only.
    think: Callable[..., Awaitable[dict]] | None = None


@dataclass
class Pending:
    kind: str = ""                       # "" | ask | approval
    task_id: str = ""
    approval_id: str = ""
    risk: int = 0
    text: str = ""                       # confirm_task: what we'd start
    code: bool = False                   # running code: only the VERIFIED voice may approve


_FILLER = {"a", "an", "the", "ok", "okay", "yes", "yeah", "no", "hmm", "uh", "um", "ah",
            "oh", "hi", "hello", "thanks", "thank", "you", "so", "and", "it", "is", "go",
            "ahead", "right", "fine", "good", "well", "what", "huh", "wow", "nice", "cool"}


def _has_content(text: str) -> bool:
    """Real words, not filler: "Roshini." / "make it blue" yes; "A." / "okay" no."""
    words = re.findall(r"[a-z']+", (text or "").lower())
    return any(len(w) >= 3 and w not in _FILLER for w in words)


def _answered(task) -> bool:
    """The task has stopped with something for the user (its answer, or "I stopped: …") and
    only waits for them to look / confirm — it isn't running and mustn't block a new
    request. A question or approval waiting for an answer is handled before this."""
    if getattr(task.state, "value", task.state) != "WAITING_FOR_USER":
        return False
    return bool(getattr(task, "reported_done", False) or (getattr(task, "summary", "") or "").strip())


_SAY = re.compile(r"#\d+\s*|\s*->.*$")


def _humanize(label: str) -> str:
    """'tap #16 'Search'' -> 'clicking Search' (live: Zoro said "Still on it — enter.")."""
    t = _SAY.sub("", label or "").strip()
    quoted = re.findall(r"'([^']{1,40})'", t)
    what = quoted[-1] if quoted else ""
    verb = t.split(" ", 1)[0].lower() if t else ""
    if verb in ("tap", "tap_xy", "double-tap", "double_tap"):
        return f"clicking {what}" if what else "clicking on the page"
    if verb == "type":
        return f"typing {quoted[0]}" if quoted else "typing"
    if verb == "enter":
        return "submitting it"
    if verb in ("scroll", "swipe"):
        return "scrolling the page"
    if verb == "open":
        return "opening " + (t.split("app", 1)[-1].strip() or "the app")
    if verb == "wait":
        return "waiting for the page to load"
    return _short(t, 50) or "working"


class VoiceSession:
    def __init__(self, session_id: str, owner: str, backend: Backend,
                 cfg: VoiceConfig | None = None):
        self.id = session_id
        self.owner = owner
        self.b = backend
        self.cfg = cfg or VoiceConfig()
        self.vad = Vad(end_silence_ms=self.cfg.end_silence_ms)
        self.task_id = ""                # the task this conversation is driving
        self.pending = Pending()
        self.transport = None            # .send_json(dict) / .send_audio(bytes)
        self._turns: asyncio.Queue = asyncio.Queue()
        self._say: asyncio.Queue = asyncio.Queue()
        self._gen = 0                    # bumps on barge-in: stale speech stops
        self._streaming = False
        self._client_playing_until = 0.0
        self._ptt = False
        self._last_progress = 0.0
        self._final_spoken = ""
        self._recent_spoken: deque = deque(maxlen=6)   # echo filter
        self._start_overlapped = False
        self._attention_until = 0.0
        self._explicit_until = 0.0       # just tapped Talk / said "Hey Zoro": all speech is for us
        self._last_partial = 0.0
        self._utt = 0                    # utterance counter (early-end checks match it)
        self._early_asked = -1           # the utterance whose pause was already checked
        self._early: tuple | None = None # (pcm, text, conf, sim) of an early-ended turn
        self._workers: list[asyncio.Task] = []
        self._events_q: asyncio.Queue | None = None
        self.turns: list[dict] = []      # this session's turn log (metadata only)
        # A prompt shown by the CLIENT app (e.g. desktop "Allow Zoro to use Chrome?"): the
        # next allow/deny answer goes back to the client instead of becoming a task.
        self._local_prompt = ""
        # Desktop: the client streams ONLY after "Hey Zoro" / the Talk key and stops when
        # the talk goes quiet, so everything said meanwhile is addressed to Zoro (no name
        # needed). Live: "Stop it." was ignored as "not addressed".
        self._engaged = False
        self._last_busy = 0.0
        self._verified = False          # the current turn passed the voiceprint check
        # What was said lately, both ways — the brain's short-term memory.
        self.dialog: collections.deque = collections.deque(maxlen=20)

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def attach(self, transport) -> None:
        """(Re)connect a transport; the conversation (task, pending prompt) carries on."""
        self.transport = transport
        self._open_attention(self.cfg.attention_on_connect_s)
        self._explicit_until = time.monotonic() + self.cfg.attention_on_connect_s
        await self._send({"type": "ready", "session_id": self.id, "mode": self.cfg.mode,
                          "task_id": self.task_id, "pending": self.pending.kind,
                          "format": {"encoding": "pcm16le", "rate": 16000, "channels": 1,
                                     "frame_ms": FRAME_MS}})

    def detach(self, transport) -> None:
        if self.transport is transport:
            self.transport = None
            self._streaming = False
            self._engaged = False

    async def start(self) -> None:
        self._events_q = self.b.subscribe()
        self._workers = [asyncio.create_task(self._turn_loop()),
                         asyncio.create_task(self._speak_loop()),
                         asyncio.create_task(self._event_loop())]

    async def close(self) -> None:
        for w in self._workers:
            w.cancel()
        if self._events_q is not None:
            self.b.unsubscribe(self._events_q)

    async def _send(self, msg: dict) -> None:
        if self.transport is not None:
            try:
                await self.transport.send_json(msg)
            except Exception as e:
                log.debug("voice send failed: %s", e)

    @property
    def agent_speaking(self) -> bool:
        return self._streaming or time.monotonic() < self._client_playing_until

    # ------------------------------------------------------------------ #
    # input: audio frames + control messages from the transport
    # ------------------------------------------------------------------ #
    async def feed_audio(self, pcm: bytes) -> None:
        for fr in frames(pcm) if len(pcm) != FRAME_BYTES else [pcm]:
            await self._feed_frame(fr)

    async def _feed_frame(self, fr: bytes) -> None:
        if self.cfg.mode == "ptt":
            if self._ptt:
                self.vad._buf += fr
                self.vad._speech_frames += 1
            return
        self.vad.bias_db = self.cfg.barge_in_bias_db if self.agent_speaking else 0.0
        ev = self.vad.feed(fr)
        if ev is None:
            if (self.cfg.early_commands and self.vad.speaking and self._early_asked != self._utt
                    and self.vad._silence >= self.cfg.early_pause_ms
                    and len(self.vad._buf) // FRAME_BYTES * FRAME_MS <= self.cfg.early_max_ms):
                self._early_asked = self._utt          # one peek per utterance
                asyncio.create_task(self._early_end(bytes(self.vad._buf), self._utt))
            if self.vad.speaking and self.cfg.partial_every_s > 0 and \
                    time.monotonic() - self._last_partial >= self.cfg.partial_every_s:
                self._last_partial = time.monotonic()
                asyncio.create_task(self._partial(bytes(self.vad._buf)))
            return
        await self._vad_event(ev)

    async def _early_end(self, pcm: bytes, utt: int) -> None:
        """The user paused: if what they said so far is a complete instant command, and
        they are still silent, end the turn now (saves the end-of-turn wait)."""
        # Same privacy rule as a full turn: the voiceprint is checked BEFORE any audio goes
        # to the STT service, so other people's talk is never sent out.
        sim = await self._speaker(pcm)
        if isinstance(sim, tuple) or (sim is not None and sim < self.b.verify_threshold):
            return                              # not clearly the user alone: normal path
        try:
            text, conf = await self.b.stt(pcm_to_wav(pcm))
        except Exception:
            return
        if not early_command(text):
            return
        if not (self.vad.speaking and self._utt == utt and self.vad._silence > 0):
            return                              # they kept talking, or the turn ended
        log.info("voice: early end of turn on %r", text[:60])
        self._early = (pcm, text, conf, sim)    # the turn reuses this (no second STT call)
        ev = self.vad.force_end()
        if ev is not None:
            await self._vad_event(ev)

    async def _vad_event(self, ev) -> None:
        if ev.kind == "start":
            self._utt += 1
            self._last_partial = time.monotonic()
            self._start_overlapped = self.agent_speaking
            if self.agent_speaking:
                await self.barge_in()
            await self._send({"type": "vad", "state": "speech"})
        elif ev.kind == "end":
            await self._send({"type": "vad", "state": "end", "speech_ms": ev.speech_ms})
            await self._turns.put(("audio", ev.pcm, ev.speech_ms, self._start_overlapped))
        elif ev.kind == "discard":
            await self._send({"type": "vad", "state": "discard"})

    async def handle_json(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "ptt":
            if msg.get("state") == "down":
                await self.barge_in()            # pressing talk interrupts the agent
                self.vad._buf = bytearray()
                self.vad._speech_frames = 0
                self.vad.speaking = True
                self._ptt = True
            else:
                self._ptt = False
                ev = self.vad.force_end()
                if ev is not None and ev.kind == "end":
                    await self._turns.put(("ptt", ev.pcm, ev.speech_ms, False))
        elif t == "text":                        # text fallback, same task state
            await self._turns.put(("text", str(msg.get("text", "")), 0, False))
        elif t == "playback":                    # client-side TTS state (fallback path)
            if msg.get("state") == "start":
                self._client_playing_until = time.monotonic() + float(msg.get("ms", 8000)) / 1000
            else:
                self._client_playing_until = 0.0
        elif t == "interrupt":
            await self.barge_in()
        elif t == "mode" and msg.get("mode") in ("duplex", "ptt"):
            self.cfg.mode = msg["mode"]
        elif t == "engaged":
            self._engaged = bool(msg.get("on"))
        elif t == "local_prompt":
            text = str(msg.get("text", ""))[:200] if msg.get("active") else ""
            fresh = text and text != self._local_prompt
            self._local_prompt = text
            if fresh:
                self._open_attention(self.cfg.attention_after_reply_s + 12)
                self._explicit_until = time.monotonic() + self.cfg.attention_after_reply_s + 12
                self.say(text)
        elif t == "follow":
            # The client app is running a task (typed, not spoken): let voice stop / pause /
            # report on it too. Only the session owner's own task.
            tid = str(msg.get("task_id", ""))[:64]
            task = await self.b.lookup(tid) if tid else None
            if task is not None and self.owner in (getattr(task, "owner", ""),
                                                   getattr(task, "device_id", "")):
                self.task_id = tid

    async def barge_in(self) -> None:
        """User started talking over the agent: stop speech now, listen."""
        if not self.agent_speaking and self._say.empty():
            return
        self._gen += 1
        while not self._say.empty():
            self._say.get_nowait()
        self._streaming = False
        self._client_playing_until = 0.0
        await self._send({"type": "barge_in"})

    async def _partial(self, pcm: bytes) -> None:
        text, _ = await self.b.stt(pcm_to_wav(pcm))
        if text:
            await self._send({"type": "transcript", "final": False, "text": text})

    # ------------------------------------------------------------------ #
    # turn manager
    # ------------------------------------------------------------------ #
    async def submit_text(self, text: str) -> str:
        """Text fallback turn (POST /turns): handled now; returns the spoken reply."""
        return await self._handle_turn("text", text, 0.0, 1.0, 0)

    async def _turn_loop(self) -> None:
        while True:
            source, payload, speech_ms, overlapped = await self._turns.get()
            try:
                early, self._early = self._early, None
                if source == "audio" and early is not None and payload.startswith(early[0]):
                    # Ended early on a complete command: already verified and transcribed.
                    _, text, conf, sim = early
                    self._verified = sim is not None
                    await self._handle_turn("voice", text, 0, conf, speech_ms, overlapped,
                                            sim=sim)
                elif source in ("audio", "ptt"):
                    # Only the user's voice: check the voiceprint BEFORE transcribing, so
                    # other people's talk is dropped (and never sent to the STT service).
                    sim = await self._speaker(payload) if source == "audio" else None
                    if isinstance(sim, tuple):
                        # The user spoke over music/other talk: transcribe only their part.
                        sim, payload = sim
                    if sim is not None and sim < self.b.verify_threshold:
                        self._record_ignored("other_speaker", speech_ms, sim)
                        continue
                    t0 = time.monotonic()
                    text, conf = await self.b.stt(pcm_to_wav(payload))
                    stt_ms = int((time.monotonic() - t0) * 1000)
                    self._verified = sim is not None
                    await self._handle_turn("voice", text, stt_ms, conf, speech_ms, overlapped,
                                            addressed=(source == "ptt"), sim=sim)
                else:
                    await self._handle_turn("text", payload, 0, 1.0, 0)
            except Exception:
                log.exception("voice turn failed")
                self.say("Sorry, something went wrong handling that.")

    async def _speaker(self, pcm: bytes) -> Any:
        if self.b.verify is None:
            return None
        try:
            return await self.b.verify(pcm)
        except Exception as e:                       # never lose a turn to the checker
            log.info("speaker check failed: %s", e)
            return None

    def _record_ignored(self, why: str, speech_ms: int, sim: float) -> None:
        turn = {"turn_id": uuid.uuid4().hex[:16], "session_id": self.id, "owner": self.owner,
                "source": "voice", "transcript": "", "confidence": 0.0,
                "speech_ms": speech_ms, "stt_ms": 0, "intent": f"ignored_{why}",
                "task_id": self.task_id, "speaker_similarity": round(sim, 3)}
        self.turns.append(turn)
        self.b.record_turn(turn)

    async def _handle_turn(self, source: str, text: str, stt_ms: float, conf: float,
                           speech_ms: int, overlapped: bool = False,
                           addressed: bool = False, sim: Optional[float] = None) -> str:
        text = (text or "").strip()
        turn = {"turn_id": uuid.uuid4().hex[:16], "session_id": self.id, "owner": self.owner,
                "source": source, "transcript": text[:2000], "confidence": round(conf, 3),
                "speech_ms": speech_ms, "stt_ms": int(stt_ms), "intent": "", "task_id": ""}
        if sim is not None:
            turn["speaker_similarity"] = round(sim, 3)
        reply, intent = await self._route(text, conf, source, speech_ms, overlapped,
                                          addressed)
        if source == "voice" and not intent.startswith("ignored"):
            # Only what Zoro acts on is shown as "you said" (live: side chat like "That's
            # the thing." showed up in the app although it was ignored).
            await self._send({"type": "transcript", "final": True, "text": text,
                              "confidence": round(conf, 2)})
        turn["intent"], turn["task_id"] = intent, self.task_id
        if text and not intent.startswith("ignored"):
            # Before Zoro's reply (say() adds that), so the order reads naturally.
            self.dialog.append(("User", text))
        self.turns.append(turn)
        self.b.record_turn(turn)
        if reply:
            self.say(reply)
        return reply

    def _noise_gate(self, text: str, conf: float, speech_ms: int,
                    overlapped: bool) -> tuple[str, str] | None:
        """Drop what isn't the user talking to Zoro: room noise, Whisper's stock
        hallucinations, and Zoro's own voice leaking back into the mic. Dropped SILENTLY —
        a "sorry?" reply would itself be picked up and loop."""
        norm = _norm(text)
        if not norm:
            return ("", "ignored_noise")
        if any(norm == r or (len(norm) >= 8 and norm in r) for r in self._recent_spoken):
            return ("", "ignored_echo")
        if norm in HALLUCINATIONS and speech_ms < 1500:
            return ("", "ignored_noise")
        if overlapped and conf < 0.6:
            return ("", "ignored_echo")
        if conf < self.cfg.min_confidence:
            if speech_ms >= 1200:          # real speech we couldn't make out: ask
                return ("Sorry, I didn't catch that. Could you say it again?", "unclear")
            return ("", "ignored_noise")
        # Zoro just asked something and this is an expected one-word answer: a crisp
        # "Allow." is short (live: 500 ms, confidence 0.51) — don't drop it as noise.
        expecting = bool(self._local_prompt or self.pending.kind)
        if expecting and any(rx.match(text) for rx in (YES, NO, ALLOW, ALWAYS, DENY, STOP)):
            return None
        # Task controls are short by nature (live: "Pause." / "Resume." heard right six
        # times, 0.35-0.45 confidence, all dropped as noise while the task ran on).
        if any(rx.match(text) for rx in (STOP, PAUSE, RESUME)):
            return None
        if speech_ms < 600 and conf < 0.6:
            return ("", "ignored_noise")
        return None

    def _open_attention(self, seconds: float) -> None:
        self._attention_until = max(self._attention_until, time.monotonic() + seconds)

    def attention_open(self) -> bool:
        return (time.monotonic() < max(self._attention_until, self._explicit_until)
                or self.pending.kind != "")

    async def _route(self, text: str, conf: float, source: str, speech_ms: int = 0,
                     overlapped: bool = False, addressed: bool = False) -> tuple[str, str]:
        if not text:
            return ("Sorry, I didn't catch that. Could you say it again, or type it?", "unclear")
        self._heard = text                  # the user's own words (the brain may rephrase)
        addressed = addressed or self._engaged
        named = False
        if source == "voice":
            gated = self._noise_gate(text, conf, speech_ms, overlapped)
            if gated is not None and gated[1] == "unclear" and self._engaged:
                # Desktop conversation: unclear speech is usually someone else in the room
                # (live: "Sorry, I didn't catch that" answered people chatting nearby).
                return ("", "ignored_noise")
            if gated is not None:
                # Only ask "say that again?" when Zoro is actually listening to the user.
                if gated[1] == "unclear" and not (addressed or self.attention_open()):
                    return ("", "ignored_unaddressed")
                return gated
            text, named = _strip_name(text)
            if not (addressed or named or self.attention_open()):
                # Not talking to Zoro (people nearby, TV): stay silent.
                return ("", "ignored_unaddressed")
            if named and len(text.split()) < 2 and not (YES.match(text) or NO.match(text) or
                                                         STOP.match(text) or STATUS.search(text)):
                self._open_attention(self.cfg.attention_after_reply_s + 4)
                self._explicit_until = time.monotonic() + self.cfg.attention_after_reply_s + 4
                return ("Yes? What would you like me to do?", "wake")
        explicit = (source != "voice" or addressed or named
                    or time.monotonic() < self._explicit_until)
        task = await self.b.lookup(self.task_id) if self.task_id else None
        state = task.state.value if task is not None else ""
        # A task that already delivered its answer and only waits for "Worked / Didn't work"
        # is finished for the conversation. Live: every new request got "I'm still working
        # on: <weather>" after the weather answer had been given.
        active = task is not None and state not in TERMINAL and not _answered(task)
        stop_any = STOP_ANY.search(text) if (self._verified or explicit) else None
        stop = bool(STOP.match(text) or stop_any)

        if self._local_prompt and stop:
            self._local_prompt = ""            # "stop" ends the whole task (handled below);
        elif self._local_prompt:               # the app denies its open prompt on cancel
            # Answer to the app's own prompt ("Allow Zoro to use Chrome?").
            decision = ("always" if ALWAYS.match(text) else "deny" if (NO.match(text) or DENY.match(text))
                        else "once" if (ALLOW.match(text) or YES.match(text)) else "")
            if decision:
                self._local_prompt = ""
                await self._send({"type": "local_answer", "decision": decision})
                return ({"always": "Okay, always allowed.", "once": "Okay, allowed.",
                         "deny": "Okay, not allowed."}[decision], "local_prompt")
            return ("Please say yes, always, or no.", "local_prompt_unclear")

        p = self.pending
        if p.kind == "confirm_task":
            # We read a low-confidence request back; only an explicit yes starts it.
            self.pending = Pending()
            if YES.match(text):
                return await self._start(p.text)
            if NO.match(text) or STOP.match(text):
                return ("Okay, never mind.", "confirm_rejected")
            # Anything else is a fresh request: fall through and route it normally.
        if active and p.kind == "approval":
            if YES.match(text):
                return await self._approve(True, source)
            if NO.match(text) or stop:
                return await self._approve(False, source)
            if _has_content(text) and len(text.split()) >= 3 and (explicit or self._verified):
                # Something else said meanwhile ("Zoro, can you clear all the tabs?"): the
                # brain decides what it is; else pass it on (live: "say yes or no" loop).
                d = await self._think(text, conf, source, task, active)
                if d is not None and d.intent in ("approve", "reject"):
                    return await self._approve(d.intent == "approve", source)
                if d is not None and d.intent not in ("ignore", "answer"):
                    reply, intent = await self._execute(d, text, task, active, source)
                    return ((reply + " " if reply else "") +
                            "The step before still needs your yes or no.", intent)
                if await self.b.ctl(self.task_id, "guide", text=text):
                    return ("Got it. The step before still needs your yes or no.", "guide")
            return ("Please say yes to approve or no to cancel"
                    + (" — or confirm in the app." if p.risk >= 4 else "."), "approval_unclear")

        if active and stop:
            await self.b.ctl(self.task_id, "cancel")
            self.pending = Pending()
            # "stop the task and open YouTube instead": the rest is the next request.
            rest = text[stop_any.end():] if stop_any else ""
            rest = re.sub(r"^\W*(and|then|&)?\W*(then\s+|instead\s+)?", "", rest, flags=re.I)
            rest = re.sub(r"\s+instead\W*$", "", rest, flags=re.I).strip()
            if (len(rest.split()) >= 2 and REQUEST.search(rest)
                    and not GENERIC_NEW.match(rest)):
                self.task_id = ""
                return await self._start(rest)
            if rest:
                self._open_attention(self.cfg.attention_after_reply_s + 6)
                self._explicit_until = time.monotonic() + self.cfg.attention_after_reply_s + 6
                return ("Okay, stopped. What should I do now?", "cancel")
            return ("Okay, stopping.", "cancel")
        if _side(text):
            # Volume / next track / close tabs: instant, never a model call, and never
            # disturbs a running task or an open question (live: it derailed both).
            if active:
                await self.b.ctl(self.task_id, "guide", text=text)
                return ("Okay.", "side_command")
            return await self._start(text)
        if active and PAUSE.match(text):
            await self.b.ctl(self.task_id, "pause")
            return ("Pausing.", "pause")
        if active and RESUME.match(text):
            await self.b.ctl(self.task_id, "resume")
            return ("Resuming.", "resume")
        if STATUS.search(text) and len(text.split()) <= 6:
            return (self._status_line(task), "status")
        if not active and (PAUSE.match(text) or RESUME.match(text)):
            # Nothing running: "pause" / "resume" means the music.
            return await self._start("pause the music")
        if not active and STOP.match(text):
            return ("Nothing is running right now.", "idle_control")
        if not active and not p.kind and _plain_command(text) and (
                source != "voice" or self._verified or conf >= self.cfg.task_confidence):
            return await self._start(text)        # "play X", "weather in Y": no model call
        if not p.kind and _about_zoro(text):
            # "Do you know Telugu?": Zoro answers from its own capability facts (fast lane)
            # — more reliable than the brain improvising (live: it started a task).
            return await self._start(text)
        if self.b.think is not None:
            d = await self._think(text, conf, source, task, active)
            if d is not None:
                return await self._execute(d, text, task, active, source)
        # ---- rule-based fallback (no brain configured, or the model call failed) -------
        if active and p.kind == "ask":
            # A verified voice needs less STT confidence (live: "Roshini. Roshini." at
            # ~0.4 got "Sorry, I didn't catch your answer" three times).
            need = self.cfg.min_confidence if self._verified else self.cfg.answer_confidence
            if source == "voice" and conf < need:
                return ("Sorry, I didn't catch your answer. Could you say it again?", "unclear")
            # The question event can reach us a moment before the task starts waiting.
            for _ in range(20):
                if await self.b.ctl(self.task_id, "resolve_answer",
                                    facts={"clarification_answer": text}):
                    break
                await asyncio.sleep(0.1)
            self.pending = Pending()
            return ("Got it.", "answer")
        if STATUS.search(text):
            return (self._status_line(task), "status")
        if active:
            # Something said TO Zoro while it works is an instruction for the running task
            # (live: "Roshini." and "I said happy birthday Roshini" were ignored as "busy"
            # and Zoro kept editing "happy"). Stray filler ("A.", "okay") stays ignored.
            # Without a voiceprint, only a CLEAR voice may change the running task (live:
            # "No, I don't think so." from someone nearby, 0.46, was taken as an instruction).
            clear = self._verified or conf >= 0.5 or source != "voice"
            if explicit and clear and _has_content(text):
                ok = await self.b.ctl(self.task_id, "guide", text=text)
                if ok:
                    return ("Got it.", "guide")
            return ("", "ignored_busy")
        if not explicit and (len(text.split()) < 3 or not REQUEST.search(text)):
            return ("", "ignored_fragment")      # a follow-up must look like a request
        if source == "voice" and conf < self.cfg.task_confidence:
            self.pending = Pending("confirm_task", text=text)
            return (f"Did you want me to: {_short(text, 120)}? Say yes to start, or no.",
                    "confirm_task")
        return await self._start(text)

    # ------------------------------------------------------------------ #
    # the conversational brain
    # ------------------------------------------------------------------ #
    async def _approve(self, yes: bool, source: str) -> tuple[str, str]:
        """The user's yes/no to the open approval — the SAME rules however it was said."""
        p = self.pending
        if yes:
            if p.risk >= 4:
                # Blueprint 7: a spoken yes is never enough for payments/auth.
                return ("I can't take a spoken yes for payments or sign-ins. Please "
                        "confirm it in the app.", "approval_needs_app")
            if p.code and not (self._verified or source != "voice"):
                # Code on the PC: only the user's own (voiceprint-checked) yes.
                return ("I can only run code on a yes in your own voice — teach me your "
                        "voice in Settings, or tap Run it in the app.", "approval_needs_app")
        ok, res = await self.b.ctl(self.task_id, "decide_approval",
                                   approval_id=p.approval_id, approved=yes,
                                   note=("spoken approval" + (" (voiceprint verified)"
                                                              if self._verified else ""))
                                   if yes else "spoken rejection",
                                   approver=f"voice:{self.owner}")
        self.pending = Pending()
        if not yes:
            return ("Okay, I won't do that.", "reject")
        return (("Okay, going ahead." if ok else f"I couldn't apply that: {res}."), "approve")

    async def _think(self, text: str, conf: float, source: str, task, active: bool):
        if self.b.think is None:
            return None
        from .brain import build_context, decide
        ctx = build_context(dialog=list(self.dialog), task=task, active=active,
                            pending_kind=self.pending.kind, pending_text=self.pending.text,
                            heard=text, source=source, confidence=conf,
                            verified=self._verified)
        return await decide(self.b.think, ctx)

    async def _execute(self, d, text: str, task, active: bool,
                       source: str = "voice") -> tuple[str, str]:
        """Carry out the brain's decision with the same primitives as the rules."""
        i, say = d.intent, d.say

        async def start(cmd: str, label: str = "new_task") -> tuple[str, str]:
            reply, intent = await self._start(cmd)
            return (say or reply, label if intent == "new_task" else intent)

        if i == "ignore":
            return ("", "ignored_brain")
        if i == "chat":
            return (say or "Okay.", "chat")
        if i == "status":
            return (self._status_line(task), "status")
        if i in ("approve", "reject"):
            if self.pending.kind == "approval":
                return await self._approve(i == "approve", source)
            return (say, "chat")
        if i in ("cancel", "pause", "resume"):
            if not active:
                if i == "cancel":
                    return ("Nothing is running right now.", "idle_control")
                return await start("pause the music")
            await self.b.ctl(self.task_id, i)
            if i == "cancel":
                self.pending = Pending()
            return (say or {"cancel": "Okay, stopping.", "pause": "Pausing.",
                            "resume": "Resuming."}[i], i)
        if (i in ("do", "replace") and active and self.pending.kind == "ask"
                and len(text.split()) <= 4 and not REQUEST.search(text)):
            i = "answer"                     # a bare "Roshini. Roshini." answers the question
        if i == "answer":
            if not active:                   # nothing asked, nothing running: just talk
                return (say or "Okay.", "chat")
            if active and self.pending.kind == "ask":
                for _ in range(20):          # the question can arrive before the task waits
                    if await self.b.ctl(self.task_id, "resolve_answer",
                                        facts={"clarification_answer": d.text or text}):
                        break
                    await asyncio.sleep(0.1)
                self.pending = Pending()
                return (say or "Got it.", "answer")
            i = "guide"                      # no question open: it's an instruction
        if i == "guide":
            if active and await self.b.ctl(self.task_id, "guide", text=d.text or text):
                return (say or "Got it.", "guide")
            return await start(d.command or d.text or text)
        if i == "side":
            if active:
                await self.b.ctl(self.task_id, "guide", text=d.command)
                return (say or "Okay.", "side_command")
            return await start(d.command)
        # do / replace
        if active:
            await self.b.ctl(self.task_id, "cancel")
            self.pending = Pending()
            self.task_id = ""
            return await start(d.command, "replace")
        return await start(d.command)

    async def _start(self, text: str) -> tuple[str, str]:
        # "...on my PC/laptop" said to the PHONE: the task runs on the user's computer.
        heard = getattr(self, "_heard", "")
        if (deploy_intent(text) == "yes" and deploy_intent(heard) != "yes"
                and not YES.match(heard)):
            # The brain's wording, not the user's: going public needs their own word.
            self.pending = Pending("confirm_task", text=text)
            return ("Should I deploy it now — put it on GitHub and make it live on Vercel? "
                    "Say yes, or no.", "confirm_task")
        if ON_PC.search(text) or ON_PC.search(heard) or is_software_job(text):
            text = _PC_PREFIX.sub("", text) or text     # the app's "PC: " marker
            try:
                self.task_id = await self.b.create_task(text, target="desktop")
            except LookupError as e:          # no computer of theirs is connected
                return (str(e), "pc_offline")
            self.pending = Pending()
            self._last_progress = time.monotonic()
            return ("On it, on your PC.", "new_task")
        self.task_id = await self.b.create_task(text)
        self.pending = Pending()
        self._last_progress = time.monotonic()
        return ("On it.", "new_task")

    @staticmethod
    def _status_line(task) -> str:
        if task is None:
            return "Nothing is running right now. What would you like me to do?"
        st = task.state.value
        if st in TERMINAL or _answered(task):
            return _clean_summary(task.summary or task.error or st.lower())
        last = task.history[-1] if task.history else "getting started"
        return f"Still working on {task.goal or task.prompt}. Last step: {last}."

    # ------------------------------------------------------------------ #
    # narrator: task events -> short spoken lines
    # ------------------------------------------------------------------ #
    async def _event_loop(self) -> None:
        while True:
            ev = await self._events_q.get()
            if not self.task_id or ev.get("task_id") != self.task_id:
                continue
            try:
                line = self._narrate(ev)
            except Exception:
                log.exception("narrate failed")
                line = ""
            if line:
                self.say(line)
            await self._send({"type": "task_event", "event": {
                k: ev.get(k) for k in ("task_id", "kind", "detail")}})

    def _narrate(self, ev: dict) -> str:
        kind, detail, data = ev.get("kind"), ev.get("detail", ""), ev.get("data") or {}
        if kind == "ask_user":
            qs = data.get("questions") or [detail]
            line = " ".join(q for q in qs if q)
            self.pending = Pending("ask", self.task_id, text=line)
            return line
        if kind == "approval":
            ap = data.get("approval") or {}
            is_code = ap.get("voice_ok") is False
            self.pending = Pending("approval", self.task_id, ap.get("approval_id", ""),
                                   int(ap.get("risk_level") or 0), code=is_code,
                                   text=str(ap.get("purpose") or ap.get("reason") or detail))
            if is_code:
                # Running code: a spoken yes counts only in the user's verified voice.
                why = _short(str(ap.get("purpose") or ""), 160)
                return (f"I'd like to run a short script on your PC"
                        + (f" — {why[0].lower() + why[1:]}" if why else "") +
                        ". The code is in the app. Say yes to run it, or no.")
            amount = f" for {ap['amount']:g}" if ap.get("amount") else ""
            if self.pending.risk >= 4:
                return (f"I've reached a payment or sign-in step{amount}. Please confirm it "
                        "in the app — for safety I can't accept a spoken yes for that.")
            return (f"I need your OK before this step{amount}: {ap.get('reason') or detail}. "
                    "Say yes to approve, or no to cancel.")
        if kind == "approval_decided":
            self.pending = Pending()
            return ""
        if kind == "state":
            if detail in TERMINAL:
                self.pending = Pending()
                # The final state is emitted more than once (e.g. again to persist usage):
                # announce the outcome once per task.
                if self._final_spoken == ev.get("task_id"):
                    return ""
                self._final_spoken = ev.get("task_id", "")
                if detail == "COMPLETED":
                    return _clean_summary(data.get("summary") or "Done.")
                if detail == "CANCELLED":
                    return "The task was cancelled."
                return "I couldn't finish that. " + _short(data.get("error") or "")
            if detail == "PAUSED":
                return "Paused. Say resume when you're ready."
            summary = data.get("summary") or ""
            if detail == "WAITING_FOR_USER" and summary and self.pending.kind == "" \
                    and self._final_spoken != ev.get("task_id"):
                # The task stopped with a result for the user but it isn't a verified
                # completion (e.g. the model answered after every tool failed, or a step
                # the user must finish elsewhere). Say it, honestly labelled.
                self._final_spoken = ev.get("task_id", "")
                if summary.startswith("[UNVERIFIED]"):
                    return ("I couldn't fully verify this, but: "
                            + _clean_summary(summary))
                return _clean_summary(summary)
            return ""
        if kind == "action" and self.cfg.progress_every_s > 0:
            now = time.monotonic()
            if now - self._last_progress >= self.cfg.progress_every_s:
                self._last_progress = now
                return f"Still on it — {_humanize(detail)}."
        return ""

    # ------------------------------------------------------------------ #
    # speaker: TTS -> paced audio frames (cancellable), or client-side TTS fallback
    # ------------------------------------------------------------------ #
    def say(self, text: str) -> None:
        if text:
            self.dialog.append(("Zoro", text))
            if self.transport is not None:      # typed turn, no voice link: nothing to speak
                self._say.put_nowait((self._gen, text))

    async def _speak_loop(self) -> None:
        while True:
            gen, text = await self._say.get()
            if gen != self._gen:
                continue
            sentences = _chunks(text)
            nxt = asyncio.create_task(self.b.tts(sentences[0]))
            for i, sentence in enumerate(sentences):
                audio = await nxt
                if i + 1 < len(sentences):           # synthesize ahead while we play
                    nxt = asyncio.create_task(self.b.tts(sentences[i + 1]))
                if gen != self._gen:
                    break
                await self._play(gen, sentence, audio)
            else:
                continue
            if not nxt.done():
                nxt.cancel()

    async def _play(self, gen: int, sentence: str, audio: bytes | None) -> None:
        self._recent_spoken.append(_norm(sentence))
        await self._send({"type": "speak", "text": sentence, "audio": bool(audio)})
        if not audio:
            # Server TTS unavailable: the client speaks it (text fallback) and reports
            # playback so barge-in still works; estimate the duration meanwhile.
            self._client_playing_until = time.monotonic() + 0.4 + len(sentence.split()) / 2.6
            self._attention_until = max(self._attention_until, self._client_playing_until
                                        + self.cfg.attention_after_reply_s)
            await self._send({"type": "say", "text": sentence})
            return
        try:
            pcm = wav_to_pcm16k(audio)
        except Exception as e:
            log.warning("tts decode failed: %s", e)
            await self._send({"type": "say", "text": sentence})
            return
        self._streaming = True
        start = time.monotonic()
        sent_ms = 0
        try:
            for fr in frames(pcm):
                if gen != self._gen or self.transport is None:
                    return
                await self.transport.send_audio(fr)
                sent_ms += FRAME_MS
                # Stay <= ~240 ms ahead of real time so a barge-in stops quickly.
                ahead = sent_ms / 1000 - (time.monotonic() - start)
                if ahead > 0.24:
                    await asyncio.sleep(ahead - 0.2)
            await self._send({"type": "speak_end"})
            self._open_attention(self.cfg.attention_after_reply_s)
        finally:
            if gen == self._gen:
                self._streaming = False


def _chunks(text: str, limit: int = 180) -> list[str]:
    """Sentences for TTS (first audio sooner; long inputs get truncated by some TTS
    models), with over-long sentences split again at commas."""
    out: list[str] = []
    for sent in (x.strip() for x in _SENT.split(text)):
        while len(sent) > limit:
            cut = sent.rfind(", ", 0, limit)
            cut = cut + 1 if cut > 40 else sent.rfind(" ", 0, limit)
            if cut <= 0:
                cut = limit
            out.append(sent[:cut].strip())
            sent = sent[cut:].strip()
        if sent:
            out.append(sent)
    return out or [text]


def _plain_command(text: str) -> bool:
    """An unambiguous command the fast lane runs as-is: no need to ask the brain. Anything
    referring back ('play it again', 'that one') or conversational goes to the brain."""
    from ..agent.fastlane import parse
    c = parse(text)
    if c is None or c.kind in ("chat", "ask"):
        return False
    if c.kind == "deploy":                 # "deploy it" = the latest project
        return True
    if re.search(r"\b(it|that|this|again|same|those|these|instead|meant|not)\b",
                 c.arg + " " + text, re.I):
        return False
    return True


def _about_zoro(text: str) -> bool:
    from ..agent.fastlane import chat_question
    return chat_question(text)


def _side(text: str) -> bool:
    from ..agent.fastlane import side_command
    return side_command(text) is not None


def _sounds_like_name(word: str) -> bool:
    import difflib
    w = word.lower()
    if w in _NOT_NAME:
        return False
    return max(difflib.SequenceMatcher(None, w, f).ratio() for f in _NAME_FORMS) >= 0.6 \
        and w[-1] in "ou"


def _strip_name(text: str) -> tuple[str, bool]:
    """Remove a leading/trailing "Zoro" (any of its mishearings); report if it was there."""
    t = NAME_LEAD.sub("", text, count=1)
    if t == text:
        m = LEAD_WORD.match(text)
        # Only a word set off like a name ("Churro, ...") — not the start of a sentence.
        if m and _sounds_like_name(m.group(1)) and re.match(
                r"^\W*(?:(?:hey|hi|hello|ok|okay|yo|oh)\W+)?[a-z]+\s*[,.!?:;-]", text, re.I):
            t = text[m.end():]
    named = t != text
    t2 = NAME_TAIL.sub("", t)
    named = named or t2 != t
    if not named:
        return text, False
    t2 = t2.strip()
    return (t2[:1].upper() + t2[1:] if t2 else t2), True


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (s or "").lower())).strip()


def _short(s: str, n: int = 140) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + "…"


def _clean_summary(s: str) -> str:
    s = re.sub(r"^\[(OK|PAUSED|UNVERIFIED)\]\s*", "", s or "")
    s = s.replace("Completed and verified: ", "Done: ")
    return _short(s, 220) or "Done."
