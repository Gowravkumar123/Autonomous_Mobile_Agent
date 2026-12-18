"""
Zoro's conversational brain — ONE model call per utterance that isn't a plain command.

Before, every sentence went through fixed patterns and then a separate planner that turned
it into a "task"; neither remembered the conversation. Live, that meant: "I meant it is
Roshni, Roshni" started a blank task asking what to do with Roshni; "Play. Roshani.
Roshani." got a feature menu; "increase the volume" became the running task's new plan;
"do you know Telugu?" became a web search.

The brain sees what a person in the room would: the last minutes of conversation, the
running (or just finished) task with its latest steps and result, an open question or
approval, and how clearly the words were heard. It returns one decision; the voice
session executes it with the same primitives as before (start / guide / answer / cancel /
approve …). Safety stays deterministic and OUTSIDE the model: approvals still follow the
voiceprint + app-only rules, and "stop" never waits for a model call.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

log = logging.getLogger("agent.voice.brain")

INTENTS = ("chat", "do", "side", "guide", "answer", "replace", "cancel", "pause", "resume",
           "approve", "reject", "status", "ignore")

BRAIN_SYSTEM = (
    "You are the conversational brain of Zoro, a Jarvis-style assistant on the user's Windows "
    "PC. Each turn you get the recent conversation, what Zoro is doing, and what the user "
    "just said (often via speech-to-text: stray full stops, misheard words — read it the way "
    "a person would, e.g. 'Play. Roshani. Roshani.' = play the song 'Roshni Roshni'). Decide "
    "ONE thing to do. Zoro can: use apps and websites on the PC, play songs/videos on "
    "YouTube, answer questions from the web, give the weather, build web pages and projects, "
    "make designs, send WhatsApp messages, run short approved scripts (files/settings), "
    "change volume, pause/next track, close its browser tabs. It works on its own desktop "
    "and obeys only the user's voice.\n"
    "INTENTS:\n"
    "- do: start something new. `command` = ONE clear, self-contained request in plain "
    "English with every detail resolved from the conversation (e.g. 'play the song Roshni "
    "Roshni on YouTube'). Only when nothing is running (else use replace or guide). The "
    "command is what the USER wants, in their terms — never add an app, tool or method they "
    "didn't ask for, and never turn it into instructions for the user (no 'please connect / "
    "open settings first'); an earlier task's result or advice is never part of a new "
    "command.\n"
    "- replace: the user wants something DIFFERENT from the running task — stop it and start "
    "`command` instead.\n"
    "- guide: an instruction or correction FOR the running task (`text`, rewritten clearly).\n"
    "- answer: the user answered Zoro's open question (`text` = the answer, cleaned up).\n"
    "- side: an instant control that must not disturb the task — volume, mute, pause/next "
    "track, close tabs. `command` like 'increase the volume by 20' / 'next song' / 'close all "
    "the tabs'.\n"
    "- chat: just talk — greetings, thanks, questions ABOUT Zoro, 'did you mean …?' when the "
    "words are too garbled to act on. Put the whole reply in `say`.\n"
    "- cancel / pause / resume / status: about the running task.\n"
    "- approve / reject: the user's yes / no to Zoro's open approval.\n"
    "- ignore (never when they name Zoro or thank it): not meant for Zoro — the user talking to someone else, TV, filler ('okay', "
    "'that's the thing'), half sentences. Zoro stays silent.\n"
    "PRIORITY: (1) If ZORO ASKED an open question and the words could be its answer — even "
    "a bare name like 'Roshini. Roshini.' — intent=answer. answer is ONLY for an open "
    "question; with none, a question TO Zoro is chat. (2) If a task is RUNNING and the words "
    "adjust, correct or add detail to THAT SAME goal (same design, message, song search) — "
    "'I said happy birthday Roshini, not just happy' — intent=guide, NOT replace. replace "
    "only when they want a DIFFERENT goal. (3) Two requests at once ('stop the music and tell "
    "me the weather') -> ONE do/replace whose command covers both ('pause the music, then "
    "tell me the weather in Hyderabad') — never drop a part.\n"
    "RULES: A correction right after a result ('I meant …', 'not that one', 'wrong song') "
    "redoes that request the way they mean it (do/replace with a corrected command) — never "
    "ask what to do. Never answer with a menu of features. Don't ask which song/video — pick "
    "a good one. Ask back (chat) only if you truly cannot tell what they want, and then ask "
    "one short specific question. Prefer acting over asking. If heard with LOW confidence and "
    "the meaning isn't clear, chat 'Did you mean …?' instead of acting. Questions about the "
    "world ('who is…', 'what is…') are `do` with the question as the command.\n"
    "`say`: what Zoro says out loud — short, natural, one sentence (e.g. 'Playing Roshni "
    "Roshni.', 'Okay, switching to that.'); empty for ignore. For do/replace/guide/side, "
    "`say` only ACKNOWLEDGES ('Let me check.') — never state facts yourself; the task finds "
    "them. Only chat may answer from what you know (about Zoro, or the conversation itself). "
    "Reply in the user's language.\n"
    "Reply as JSON: {\"intent\": str, \"command\": str, \"text\": str, \"say\": str}."
)


@dataclass
class Decision:
    intent: str
    command: str = ""
    text: str = ""
    say: str = ""


def _clip(s: Any, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def build_context(*, dialog: list[tuple[str, str]], task: Any, active: bool,
                  pending_kind: str, pending_text: str, heard: str, source: str,
                  confidence: float, verified: bool) -> str:
    lines = [f"NOW: {time.strftime('%A %d %B %Y, %H:%M')}"]
    if dialog:
        lines.append("CONVERSATION (oldest first):")
        lines += [f"  {who}: {_clip(t, 300)}" for who, t in dialog[-14:]]
    if task is not None:
        state = getattr(getattr(task, "state", None), "value", "")
        lines.append(("RUNNING TASK" if active else "LAST TASK (finished)") +
                     f": \"{_clip(getattr(task, 'prompt', ''), 200)}\" — state {state}")
        steps = [h for h in (getattr(task, "history", None) or [])][-4:]
        if steps:
            lines.append("  latest steps: " + " | ".join(_clip(h, 120) for h in steps))
        summary = getattr(task, "summary", "")
        if summary:
            lines.append(f"  result: {_clip(summary, 300)}")
    else:
        lines.append("TASK: nothing running")
    if pending_kind == "ask":
        lines.append(f"ZORO ASKED (open question): {_clip(pending_text, 300) or '(a question)'}")
    elif pending_kind == "approval":
        lines.append(f"ZORO IS WAITING FOR APPROVAL: {_clip(pending_text, 200) or '(a step)'}")
    how = ("typed" if source != "voice" else
           f"spoken, speech-to-text confidence {confidence:.2f}"
           + (", the user's own voice (voiceprint verified)" if verified else ""))
    lines.append(f"USER JUST SAID ({how}): \"{_clip(heard, 500)}\"")
    return "\n".join(lines)


async def decide(complete_json: Callable[..., Awaitable[dict]], context: str,
                 timeout_s: float = 8.0) -> Decision | None:
    """One fast model call -> a Decision (None on any failure: the caller falls back to the
    rule-based routing, so a slow or broken model never leaves the user unanswered)."""
    try:
        data = await asyncio.wait_for(
            complete_json(BRAIN_SYSTEM, context, temperature=0.2, max_tokens=700,
                          reasoning_effort="low"), timeout_s)
    except Exception as e:                                   # noqa: BLE001
        log.info("brain unavailable (%s) — rule-based routing", type(e).__name__)
        return None
    if not isinstance(data, dict):
        return None
    intent = str(data.get("intent") or "").strip().lower()
    if intent not in INTENTS:
        log.info("brain gave unknown intent %r", intent)
        return None
    d = Decision(intent, _clip(data.get("command"), 400), _clip(data.get("text"), 400),
                 _clip(data.get("say"), 300))
    if intent in ("do", "replace", "side") and not d.command:
        d.command = d.text
    if intent in ("do", "replace", "side") and not d.command:
        return None
    log.info("brain: %s", json.dumps(d.__dict__)[:300])
    return d
