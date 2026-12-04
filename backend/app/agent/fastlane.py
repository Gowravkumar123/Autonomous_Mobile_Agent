"""
Fast lane — obvious one-shot commands run DIRECTLY: no intent call, no research, no plan,
no model in the loop. Live, "play a trending Telugu song on YouTube" took ~17 s through the
full agent, ~9 s of it before the search even started; here it is one tool call and one
open. Anything that doesn't match a pattern EXACTLY (an "and …", a condition, an unknown
app) goes to the full agent unchanged — the fast lane never guesses.

  weather in <place>            -> weather.current                      (any executor)
  play <song/video> [on youtube]-> youtube.search + open the top video  (desktop)
  open <website / known site>   -> open the URL                         (desktop)
  open <configured app>         -> open_app                             (desktop)
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# Leading address / politeness and trailing filler that don't change the command.
_LEAD = re.compile(
    r"^(?:(?:hey|hi|hello|ok|okay|yo)\s+)?(?:zoro|zorro|juro|jiro)\b[\s,!.:-]*", re.I)
_POLITE = re.compile(
    r"^(?:(?:can|could|would|will) you(?: please)?|please|kindly|i want you to|i'd like you to|"
    r"just|go ahead and)\s+", re.I)
_TAIL = re.compile(r"(?:[\s,]+(?:please|for me|right now|now|thanks|thank you))+\s*$", re.I)

_WEATHER = re.compile(
    r"^(?:(?:what(?:'s| is)|tell me|show me|check|get|give me|how(?:'s| is))\s+)?(?:the\s+)?"
    r"(?:current\s+)?(?:weather|temperature|forecast)(?:\s+(?:like|now|today|right now))?"
    r"\s+(?:in|at|for|of)\s+(?P<place>[a-z][a-z .'-]{1,40}?)(?:\s+(?:now|today|right now))?$", re.I)
_PLAY = re.compile(
    r"^(?:play|put on)\s+(?P<q>.{2,80}?)(?:\s+(?:on|in|from|using)\s+youtube|\s+youtube)?$", re.I)
_YT_PLAY = re.compile(r"^(?:open|go to)\s+youtube\s+(?:and\s+)?play\s+(?P<q>.{2,80})$", re.I)
_OPEN = re.compile(r"^(?:open|launch|start|go to|visit)\s+(?P<what>.{2,80})$", re.I)
_DOMAIN = re.compile(r"^(?:https?://)?(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}(?:/[^\s\"'<>^|]*)?$", re.I)

# Sites people name without a domain.
SITES = {"youtube": "https://www.youtube.com", "google": "https://www.google.com",
         "gmail": "https://mail.google.com", "whatsapp web": "https://web.whatsapp.com",
         "github": "https://github.com", "wikipedia": "https://www.wikipedia.org",
         "chatgpt": "https://chatgpt.com", "canva": "https://www.canva.com",
         "linkedin": "https://www.linkedin.com", "amazon": "https://www.amazon.in",
         "flipkart": "https://www.flipkart.com", "netflix": "https://www.netflix.com"}
# Apps the desktop companion can open by name (default_apps on the PC).
APPS = {"notepad": "notepad", "paint": "paint", "ms paint": "paint", "chrome": "chrome",
        "google chrome": "chrome", "edge": "edge", "microsoft edge": "edge",
        "the browser": "chrome", "browser": "chrome"}
# Not media ("play" a game, a playlist on Spotify, …): those go to the full agent.
_NOT_MEDIA = re.compile(r"\b(spotify|game|games|chess|playlist on|netflix|prime|hotstar)\b", re.I)


# A plain question about the world -> one web search + one short answer.
_QUESTION = re.compile(
    r"^(?:who|whom|whose|what|what's|whats|when|where|which|why|how (?:many|much|old|tall|"
    r"far|long|big|high|fast)|is|are|was|were|does|did|do|tell me(?: about)?|"
    r"(?:search|google|look up|find out)(?: the web| online)?(?: for| about)?)\b", re.I)
_SEARCH_VERB = re.compile(
    r"^(?:search|google|look up|find out)(?: the web| online)?(?: for| about)?\s+", re.I)
# ...but not about the user's own stuff or the screen, and nothing that DOES something.
_LOCAL = re.compile(
    r"\b(my|mine|me|i|i'm|i've|screen|desktop|pc|computer|laptop|window|file|files|folder|"
    r"document|email|emails|mail|inbox|whatsapp|message|messages|chat|canva|open|click|type|"
    r"install|download|upload|send|book|order|buy|pay|delete|remind|reminder|alarm|timer|"
    r"time is it|date today|today's date|this|these|here)\b", re.I)


def _question(t: str, original: str) -> str:
    body = re.sub(r"^tell me(?: about)?\s+", "", t, flags=re.I)
    if len(t.split()) < 3 or _LOCAL.search(body) or \
            re.search(r"\b(weather|temperature|forecast)\b", t, re.I):
        return ""          # weather without a place: the full agent asks where
    if _QUESTION.match(t) or (original or "").strip().endswith("?"):
        return _SEARCH_VERB.sub("", t).strip() or ""
    return ""


_CANVA_MAKE = re.compile(
    r"\b(design|create|make|generate|build)\b.*\b(card|poster|flyer|invitation|invite|banner|"
    r"post|greeting|template|design|brochure|certificate|logo|resume|menu|pamphlet|"
    r"presentation|slides|story|thumbnail)\b", re.I)


@dataclass
class Command:
    kind: str            # weather | play | open_url | open_app | ask
    arg: str             # place | query | url | app name
    needs_device: bool


def normalize(prompt: str) -> str:
    t = (prompt or "").strip().strip("\"'")
    t = _LEAD.sub("", t)
    for _ in range(2):
        t = _POLITE.sub("", t).strip()
    t = re.sub(r"[?.!]+$", "", t).strip()
    t = _TAIL.sub("", t).strip()
    return re.sub(r"\s+", " ", t)


def parse(prompt: str) -> Optional[Command]:
    t = normalize(prompt)
    if not t or len(t) > 300 or re.search(r"\b(and then|then|after that|and also)\b", t, re.I):
        return None
    m = _WEATHER.match(t)
    if m:
        return Command("weather", m["place"].strip(" .'-"), needs_device=False)
    if re.search(r"\bcanva\b", t, re.I) and _CANVA_MAKE.search(t):
        # A new Canva design -> Canva's own API makes it (when the desktop is connected to
        # Canva); clicking its canvas could not edit template text (live).
        brief = re.sub(r"^(?:open\s+(?:google\s+)?chrome\s+and\s+)", "", t, flags=re.I).strip()
        return Command("canva_design", brief, needs_device=True)
    m = _YT_PLAY.match(t) or _PLAY.match(t)
    if m and not _NOT_MEDIA.search(t) and not re.search(r"\band\b", m["q"], re.I):
        q = re.sub(r"^(?:me\s+|some\s+|a\s+|the\s+)+", "", m["q"].strip(), flags=re.I)
        return Command("play", q, needs_device=True) if len(q) >= 2 else None
    m = _OPEN.match(t)
    if m is None:
        q = _question(t, prompt)
        if q:
            return Command("ask", q, needs_device=False)
    if m:
        raw = re.sub(r"\s+(?:website|site|web ?page|app|application)$", "", m["what"].strip(),
                     flags=re.I)
        key = raw.lower()                     # names compare lower-case; URLs keep their case
        if re.search(r"\band\b", key):
            return None
        if key in SITES:
            return Command("open_url", SITES[key], needs_device=True)
        if _DOMAIN.match(raw):
            url = raw if key.startswith(("http://", "https://")) else "https://" + raw
            return Command("open_url", url, needs_device=True)
        if key in APPS:
            return Command("open_app", APPS[key], needs_device=True)
    return None
