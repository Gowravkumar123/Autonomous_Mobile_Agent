"""
freefall's cheap step_done verifier: while the main model decides the next step, a fast
model (Groq) looks at the screen and asks one question — is the whole goal already done?
If it is, and it can QUOTE the proof from the screen, the task ends there instead of
spending more steps (and more paid main-model calls) on a finished job.

Deliberately strict: a false "done" stops a task half-way, which is worse than one extra
step. So it only runs after an action that visibly changed the screen, never for
information requests (those need an answer, not a screen), and its evidence must be
text that is literally on screen.
"""
from __future__ import annotations

import logging
import re

from ..mobile.schema import ScreenObservation

log = logging.getLogger("agent.quick_done")

SYSTEM = """You check whether a task on a phone or PC is ALREADY COMPLETE, from the current screen.
Reply with JSON only: {"done": true|false, "evidence": "<short text copied EXACTLY from the screen that proves it>"}

done=true ONLY when the screen plainly shows the END RESULT of the WHOLE goal, for example:
a "Message sent"/"Delivered" mark on the message just written, the requested song/video playing,
a booking/order confirmation, the saved file or created item with the requested content,
the requested result displayed (e.g. a calculator showing the answer to the calculation asked for).
NOT done: a form filled in but not submitted, a draft, text typed but not sent, a search results
page, a half-way step, a dialog still asking to confirm, or anything you are unsure about.
When in doubt: {"done": false, "evidence": ""}."""

_MAX_ELEMENTS = 60


def _squash(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower()).strip()


def screen_lines(screen: ScreenObservation) -> str:
    out = []
    for e in screen.elements[:_MAX_ELEMENTS]:
        bits = [b for b in (e.text, e.desc if e.desc != e.text else "") if b]
        if bits:
            out.append(f"{e.role}: " + " | ".join(b[:100] for b in bits))
    return "\n".join(out)


def evidence_on_screen(evidence: str, screen: ScreenObservation) -> bool:
    ev = _squash(evidence)
    if len(ev) < 3:
        return False
    text = _squash(" ".join(f"{e.text} {e.desc}" for e in screen.elements)
                   + " " + (screen.activity or ""))
    return ev in text


async def check(llm, task, screen: ScreenObservation) -> str:
    """The on-screen evidence when the goal is clearly done, else ''. Never raises."""
    lines = screen_lines(screen)
    if not lines:
        return ""
    recent = "\n".join(f"- {h[:140]}" for h in task.history[-6:])
    user = (f"GOAL: {task.goal or task.prompt}\n\nACTIONS SO FAR:\n{recent or '- none'}\n\n"
            f"SCREEN ({screen.app_package} | {(screen.activity or '')[:120]}):\n{lines}")
    try:
        data = await llm.complete_json_fast(SYSTEM, user, temperature=0.0, max_tokens=120)
    except Exception as e:                       # the quick check is optional
        log.debug("quick done check failed: %s", e)
        return ""
    if not isinstance(data, dict) or data.get("done") is not True:
        return ""
    evidence = str(data.get("evidence") or "").strip()
    if not evidence_on_screen(evidence, screen):
        log.info("quick done ignored: evidence %r is not on screen", evidence[:80])
        return ""
    return evidence
