"""Intent analyzer + planner. Turn a prompt into a structured, inspectable plan."""
from __future__ import annotations

import logging
import re

from ..llm.base import LLMError
from ..llm.prompts import (INTENT_SYSTEM, PLAN_SYSTEM, build_intent_user,
                           build_plan_user)
from ..llm.router import LLMRouter
from ..skills import registry
from .state import Task

log = logging.getLogger("agent.intent")

# Canonical fact key -> accepted synonyms the model might emit instead.
_FACT_SYNONYMS: dict[str, list[str]] = {
    "from": ["origin", "source", "from_station", "boarding", "departure", "start", "src"],
    "to": ["destination", "dest", "to_station", "arrival", "end", "drop"],
    "date": ["travel_date", "journey_date", "journey", "depart_date", "when", "day"],
    "passengers": ["ticket_count", "tickets", "num_passengers", "count", "quantity",
                   "persons", "pax", "no_of_passengers"],
    "class": ["coach", "seat_class", "travel_class", "berth_class"],
    "item": ["dish", "food", "meal", "cuisine"],
    "to_contact": ["contact", "recipient", "name", "person", "receiver"],
    "message": ["text", "body", "content", "msg"],
}


def normalize_facts(facts: dict) -> dict:
    """Map whatever synonym the model used onto our canonical fact keys."""
    out = dict(facts)
    for canonical, synonyms in _FACT_SYNONYMS.items():
        if canonical in out and out[canonical] not in (None, ""):
            continue
        for syn in synonyms:
            if out.get(syn) not in (None, ""):
                out[canonical] = out[syn]
                break
    return out


_GENERIC_Q = re.compile(r"^\W*(?:what (?:would|do) you (?:like|want)(?: me)? to do|what do you "
                        r"want|how (?:can|may|should) i help|what should i do|what is your "
                        r"request|what can i do for you|what do you mean)\b", re.I)
_MENU_CHOICES = re.compile(r"\b(?:check (?:the )?weather|search the web|web search|search "
                           r"youtube|open an app|something else)\b", re.I)


def _menu_question(q: str, choices: list) -> bool:
    if _GENERIC_Q.match(q or ""):
        return True
    return sum(bool(_MENU_CHOICES.search(str(c))) for c in choices or []) >= 2


def _with_context(task: Task) -> str:
    return task.prompt + (f"\n{task.context}" if task.context else "")


async def analyze_intent(task: Task, llm: LLMRouter,
                         tool_names: list[str] | None = None,
                         memories: list[str] | None = None) -> None:
    """Fill goal / skill / app_hint / facts / clarifications / executor_hint on the task."""
    from ..config import get_settings
    s = get_settings()
    try:
        data = await llm.complete_json_fast(INTENT_SYSTEM,
                                            build_intent_user(_with_context(task), tool_names,
                                                              memories),
                                            temperature=0.1, max_tokens=s.intent_max_tokens)
    except LLMError as e:
        log.warning("intent analysis failed: %s", e)
        data = {"goal": task.prompt, "skill": "generic", "facts": {}, "clarifications": []}

    task.goal = data.get("goal") or task.prompt
    task.skill = (data.get("skill") or "generic").strip().lower()
    task.facts = normalize_facts(data.get("facts") or {})
    hint = str(data.get("executor_hint") or "").strip().lower()
    task.executor_hint = "api" if (hint == "api" and tool_names) else ""

    def _strs(v) -> list[str]:
        if isinstance(v, str):
            v = [v]
        return [str(x).strip() for x in (v or []) if str(x).strip()][:5]
    task.memory_remember = _strs(data.get("remember"))
    task.memory_forget = _strs(data.get("forget"))
    task.memory_only = bool(data.get("memory_only")) and bool(
        task.memory_remember or task.memory_forget)
    _enforce_memory_command(task)

    # Clarifications may be plain strings or {question, choices} objects. Normalize to
    # parallel lists: question text + its concrete choices (so the phone can offer them).
    questions: list[str] = []
    choices: list[list[str]] = []
    for c in (data.get("clarifications") or []):
        if isinstance(c, dict):
            q = str(c.get("question") or "").strip()
            ch = [str(x).strip() for x in (c.get("choices") or []) if str(x).strip()]
        else:
            q, ch = str(c).strip(), []
        if q:
            questions.append(q)
            choices.append(ch)
    # A generic "What would you like to do? Weather / web / YouTube" menu means the model
    # didn't understand the request — asking it is not what a real assistant does (live:
    # "Play. Roshani. Roshani." got that menu). Act on the most likely meaning instead.
    keep = [(q, ch) for q, ch in zip(questions, choices) if not _menu_question(q, ch)]
    questions, choices = [q for q, _ in keep], [ch for _, ch in keep]
    task.clarifications = questions
    task.clarification_choices = choices

    # Did the user pre-authorize commitments? (payments still always pause.)
    _PREAUTH = ("do it", "just do it", "go ahead", "send it", "just send", "submit it",
                "without asking", "don't ask", "dont ask", "no confirmation",
                "no need to confirm", "just book", "just order", "complete it",
                "finish it", "automatically", "without confirmation")
    low = task.prompt.lower()
    task.pre_authorized = any(p in low for p in _PREAUTH)

    skill = registry.get(task.skill)
    task.app_hint = data.get("app_hint") or skill.primary_app()

    # Guard: if a required fact is missing, surface it as a clarification.
    for req in skill.required_facts:
        if not task.facts.get(req) and req not in " ".join(task.clarifications).lower():
            task.clarifications.append(f"What is the {req.replace('_', ' ')}?")
            task.clarification_choices.append([])

    task.log("note", "intent analyzed", skill=task.skill, app=task.app_hint,
             facts=task.facts, clarifications=task.clarifications)


# Plan steps the planner keeps adding although nobody asked (live, twice: "create a
# pamphlet using ChatGPT" grew copy -> Docs/Word -> format -> PDF steps, and the agent
# clicked Copy in a loop). Dropped unless the user's own words ask for that.
_EXTRA_STEP_WORDS = ("copy", "clipboard", "paste", "export", "pdf", "download", "print",
                     "share", "google docs", "microsoft word", "document editor")


def _drop_unrequested(steps: list, prompt: str) -> list:
    asked = (prompt or "").lower()
    keep = []
    for st in steps:
        low = str(st).lower()
        hits = [w for w in _EXTRA_STEP_WORDS if re.search(rf"\b{re.escape(w)}\b", low)]
        if hits and not any(re.search(rf"\b{re.escape(w)}\b", asked) for w in hits):
            continue
        keep.append(st)
    return keep or steps


async def make_plan(task: Task, llm: LLMRouter) -> None:
    from ..config import get_settings
    s = get_settings()
    skill = registry.get(task.skill)
    try:
        from .strategist import is_quick
        # Real work gets HIGH reasoning effort; an everyday quick request (weather, play a
        # song, search) doesn't need it — the fast plan saves seconds the user feels.
        think = (llm.complete_json_fast if is_quick(task.prompt) else
                 getattr(llm, "complete_json_think", None) or llm.complete_json_fast)
        data = await think(                       # planning gets HIGH reasoning effort
            PLAN_SYSTEM, build_plan_user(task.goal, task.facts, skill.playbook,
                                         task.memory_context, task.guide),
            temperature=0.2, max_tokens=s.plan_max_tokens)
        task.plan = _drop_unrequested(data.get("steps") or [], task.prompt)
        task.approval_boundary = data.get("approval_boundary") or skill.approval_boundary
    except LLMError as e:
        log.warning("planning failed, using skill defaults: %s", e)
        task.plan = [line.strip() for line in skill.playbook.splitlines() if line.strip()]
        task.approval_boundary = skill.approval_boundary

    canva = canva_template_steps(task.prompt, task.app_hint)
    if canva:
        # Deterministic start for Canva designs (live: the model planned "open canva.com ->
        # search" and then typed 'wedding card' 5 times while birthday templates showed).
        rest = [st for st in task.plan if not re.search(
            r"\b(open|go to|navigate)\b.*canva|\bsearch\b|\btemplate results\b", st, re.I)]
        task.plan = canva + rest[:4]
    task.log("note", "plan created", steps=task.plan, approval_boundary=task.approval_boundary)


# Canva design requests: occasion + format -> the template results URL (verified live:
# /search/templates?q=wedding%20card listed 67 wedding templates and no birthday ones).
_DESIGN = re.compile(r"\b(card|poster|flyer|invitation|invite|banner|post|greeting|design|"
                     r"template|brochure|certificate|logo|resume|menu|pamphlet)\b", re.I)
_OCCASIONS = [(r"marri|marry|wedding|shaadi|nikah|bride|groom", "wedding"),
              (r"engage", "engagement"), (r"anniversar", "anniversary"),
              (r"birthday|bday", "birthday"), (r"baby shower", "baby shower"),
              (r"diwali", "diwali"), (r"christmas|xmas", "christmas"), (r"new year", "new year"),
              (r"eid", "eid"), (r"pongal|sankranti", "pongal"), (r"holi\b", "holi"),
              (r"graduat", "graduation"), (r"farewell", "farewell"), (r"retire", "retirement"),
              (r"housewarming|griha", "housewarming"), (r"thank", "thank you"),
              (r"congrat", "congratulations"), (r"get well", "get well soon"),
              (r"sale|offer|discount", "sale"), (r"event|party", "party")]
_FORMATS = [(r"invitation|invite", "invitation"), (r"poster", "poster"), (r"flyer", "flyer"),
            (r"banner", "banner"), (r"instagram|insta|post\b", "instagram post"),
            (r"brochure", "brochure"), (r"certificate", "certificate"), (r"logo", "logo"),
            (r"resume|cv\b", "resume"), (r"menu", "menu"), (r"pamphlet", "flyer")]


def canva_template_steps(prompt: str, app_hint: str = "") -> list[str]:
    """The first plan steps for a Canva design, or [] if this isn't one."""
    text = f"{prompt} {app_hint}"
    if not re.search(r"\bcanva\b", text, re.I) or not _DESIGN.search(prompt or ""):
        return []
    occ = next((name for pat, name in _OCCASIONS if re.search(pat, prompt, re.I)), "")
    fmt = next((name for pat, name in _FORMATS if re.search(pat, prompt, re.I)), "card")
    q = " ".join(x for x in (occ, fmt) if x)
    url = "https://www.canva.com/search/templates?q=" + q.replace(" ", "%20")
    return [f"Open {url} (the '{q}' template results)",
            "Click a matching template ('Preview, <name>, template'), then 'Customise this template'"]


# "Remember ...", "forget ...", "note that ...", "keep in mind ..." at the START of a
# request with no second instruction is a pure memory command. The model marks this
# inconsistently (live: "Forget how my mom is saved" sometimes fell through to execution,
# and with no phone online select_executor launched a BROWSER to "forget"). Enforced here.
_MEMORY_CMD = re.compile(
    r"^\s*(?:please\s+|ok(?:ay)?\s+|hey\s+\w+[,\s]+|zoro[,\s]+)*"
    r"(remember|forget|don'?t forget|note that|keep in mind|make a note that)\b[\s,:-]*(.*)$",
    re.IGNORECASE | re.DOTALL)
_SECOND_CLAUSE = re.compile(r"\b(and then|then|and also|after that|and (?:book|send|order|"
                            r"open|call|buy|pay|play|search|message))\b", re.IGNORECASE)


def _enforce_memory_command(task: Task) -> None:
    m = _MEMORY_CMD.match(task.prompt or "")
    if not m or _SECOND_CLAUSE.search(task.prompt):
        return
    verb, rest = m.group(1).lower(), m.group(2).strip().rstrip(".")
    if rest.lower().startswith("that "):
        rest = rest[5:].strip()
    if not rest:
        return
    if verb == "forget":
        if not task.memory_forget:
            task.memory_forget = [rest]
        task.memory_remember = []
    elif not task.memory_remember:
        task.memory_remember = [f"User noted: {rest}"]
    task.memory_only = True
