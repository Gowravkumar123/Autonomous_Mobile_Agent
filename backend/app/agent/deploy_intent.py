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
_BUILD = re.compile(
    r"^\W*(?:(?:hey|ok|okay|zoro|please|now|(?:can|could|will|would) you(?: please)?|i want you to|"
    r"i need you to)[\s,]+)*(?:build|develop|code|create|make)\s+(?:me\s+)?(?:an?|the|my|this|our)\s+"
    r"(?:(?!on\b|in\b|for\b|with\b|to\b|of\b|from\b|call\b|post\b|design\b|note\b|group\b|poster\b|"
    r"logo\b|video\b)[\w-]+\s+){0,4}(?:app|application|website|web ?app|web ?site|portal|software|"
    r"dashboard|project)\b", re.I)


def is_software_job(text: str) -> bool:
    """Building or deploying a project: runs on the PC even when asked from the phone."""
    t = own_words(text)
    return deploy_intent(t) == "yes" or bool(_BUILD.search(t))
