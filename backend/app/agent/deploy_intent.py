"""
Did the USER ask to deploy? Deploying puts their project on GitHub and the public internet,
so pc.deploy runs only on their own words — never because a model thought it was the next step.

  "yes"      a clear request: "deploy the application", "build it and deploy it"
  "no"       not mentioned, or ruled out ("don't deploy yet")
  "unclear"  the word is there but it may not be a request (a long requirements text, a
             question): the user is asked to approve first
"""
from __future__ import annotations

import re

# An attached document's text follows this marker; its words are not the user's request.
_ATTACHED = re.compile(r"The user attached \d+ file|\bATTACHED FILE\b", re.I)
_WORD = re.compile(r"\b(?:re-?)?deploy(?:ing|ment)?\b|\bgo(?:es|ing)? live\b|\bvercel\b|"
                   r"\b(?:publish|host|put|push|launch|release)\b.{0,40}\b(?:online|live|internet|"
                   r"app|application|project|site|website|portal|github)\b", re.I)
_NOT = re.compile(r"\b(?:don'?t|do not|dont|never|not|without|no need to|won'?t|shouldn'?t|"
                  r"stop|cancel|avoid|skip|before)\b[^.!?;]{0,40}\b(?:deploy|publish|vercel|live|online)", re.I)
_THING = (r"(?:it|this|that|(?:(?:the|my|this|that|our)\s+)?(?:[\w-]+\s+){0,4}?"
          r"(?:app|application|project|site|website|portal|web ?app|dashboard|software|code))")
_ACT = r"(?:(?:re-?)?deploy|publish|host)"
_CLEAR = re.compile(
    # the sentence starts with it: "Zoro, please deploy ..."
    r"(?:^|[.!?;,:]\s*|\n\s*)(?:(?:hey|ok|okay|zoro|now|please|yes|so|then|also|and|just|"
    r"go ahead and|(?:can|could|will|would) you(?: please)?|i want(?: you)? to|i need you to|"
    r"let'?s)[\s,]+)*(?:(?:re-?)?deploy\b|(?:publish|host)\s+" + _THING + r"\b|"
    r"put\s+" + _THING + r"\s+(?:online|live)\b)"
    # or it's the next step: "build it and deploy it / deploy to vercel"
    r"|\b(?:and|then)\s+(?:then\s+)?(?:please\s+)?" + _ACT +
    r"(?:\s+" + _THING + r"\b|\s+(?:to|on|in)\s+vercel\b|\s*(?:$|[.!?,;]))", re.I)


def own_words(prompt: str) -> str:
    m = _ATTACHED.search(prompt or "")
    return (prompt[:m.start()] if m else prompt or "").replace("\u2019", "'").strip()


def deploy_intent(prompt: str) -> str:
    t = own_words(prompt)
    if not _WORD.search(t) or _NOT.search(t):
        return "no"
    if len(t) <= 400 and _CLEAR.search(t):
        return "yes"
    return "unclear"


# The whole message is the request: "deploy", "deploy the recruitment portal to vercel again".
_ONLY = re.compile(
    r"^(?:re-?)?deploy(?:\s+(?P<what>(?!to\b|on\b|in\b)[\w][\w .-]{0,60}?))?"
    r"(?:\s+(?:to|on|in|using|with|and)\s+(?:github\s+and\s+)?(?:vercel|production|the internet))?"
    r"(?:\s+again)?$", re.I)
# Some other place, or more than one step: the full agent handles that.
_ELSEWHERE = re.compile(r"\b(?:server|aws|azure|gcp|google cloud|docker|netlify|heroku|render|"
                        r"railway|hetzner|play store|app store|phone|mobile|and|then|if|when|after|"
                        r"on|to|in)\b", re.I)


def only_deploy(t: str) -> str | None:
    """The project named in a message that is nothing but a deploy request ('' = the latest
    project), or None. `t` is already normalised (no 'Zoro, please')."""
    m = _ONLY.match(re.sub(r"\s+from\s+my\s+(?:pc|laptop|computer)$|\s+on\s+my\s+(?:pc|laptop|computer)$",
                           "", t, flags=re.I))
    what = (m["what"] or "").strip() if m else ""
    return None if m is None or _ELSEWHERE.search(what) else what


# "Build me a todo app": software is made on the PC (Claude Code lives there).
_MID = (r"(?:(?!on\b|in\b|for\b|with\b|to\b|of\b|from\b|call\b|post\b|note\b|group\b|poster\b|logo\b|"
        r"video\b|and\b)[\w-]+\s+){0,5}")
_NOUN = (r"(?:web ?app|web ?site|web ?page|landing page|application|app|portal|software|dashboard|"
         r"project|portfolio|game|api|chatbot|saas|mvp)")
_BUILD = re.compile(
    r"(?:^|[.,;:!?\n]\s*|\b(?:and|then)\s+)\W*"
    r"(?:(?:hey|ok|okay|zoro|please|now|so|(?:can|could|will|would) you(?: please)?|i want(?: you)? to|"
    r"i need(?: you)? to|help me(?: to)?)[\s,]+)*"
    # "make the app faster" changes something; "make a todo app" builds it.
    r"(?:(?:build|develop|code)\s+(?:me\s+)?(?:an?|the|my|this|our)|"
    r"(?:create|design)\s+(?:me\s+)?(?:an?|my|our)|make\s+(?:me\s+)?an?)\s+"
    r"(?P<what>" + _MID + _NOUN + r")\b"
    # Not a picture of one, nor something made inside another app ("a project in Jira").
    r"(?!\s+(?:poster|banner|logo|post|thumbnail|mock-?up|presentation|slides?|icon|cover|flyer|video)\b)"
    r"(?!\s+(?:in|on|with|using)\s+(?:my\s+|the\s+)?(?:canva|figma|wix|wordpress|jira|trello|notion|"
    r"asana|excel|word|powerpoint|github|google|photoshop|monday|clickup|linear|paint)\b)", re.I)
_BARE = re.compile(r"^(?:project|app|application|software|website|web ?site)$", re.I)


def build_job(prompt: str) -> str | None:
    """What to build ("personal portfolio website"; "" when only "the project"), or None when
    this isn't a request to build software."""
    m = _BUILD.search(own_words(prompt)[:600])
    if m is None:
        return None
    what = re.sub(r"\s+", " ", m["what"]).strip()
    return "" if _BARE.match(what) else what


def build_args(prompt: str, what: str) -> dict:
    """pc.claude arguments: the user's own words, the attached documents' text and the files."""
    _, found, _ = (prompt or "").partition("ATTACHED FILE ")
    files = re.findall(r"^ATTACHED FILE .+? — (?:saved at (.+?)|pass `(upload:[\w-]+)` to pc\.claude.*)$",
                       prompt or "", re.M)
    names = re.findall(r"^ATTACHED FILE (.+?) — ", prompt or "", re.M)
    if not what and names:
        what = re.sub(r"\.\w+$", "", names[0])
    docs = ("\n\nATTACHED FILE " + prompt.split("ATTACHED FILE ", 1)[1]) if found else ""
    out = {"action": "build", "project": (what or "new project")[:60], "new": True,
           "requirements": (own_words(prompt) + docs)[:60000]}
    paths = [a.strip() or b for a, b in files][:10]
    if paths:
        out["files"] = paths
    return out


def is_software_job(text: str) -> bool:
    """Building or deploying a project: runs on the PC even when asked from the phone."""
    return deploy_intent(text) == "yes" or build_job(text) is not None
