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
  deploy [<project>]            -> pc.deploy: GitHub + Vercel           (desktop)
  lock my pc / phone / screen   -> pc.lock / phone.lock (lock only)  (from either device)
  answer / end the call, call X, add X to the call, merge -> phone.call (the phone)
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from .deploy_intent import deploy_intent, only_deploy

# Leading address / politeness and trailing filler that don't change the command.
_LEAD = re.compile(
    r"^(?:(?:hey|hi|hello|ok|okay|yo)\s+)?(?:zoro|zorro|juro|jiro)\b[\s,!.:-]*", re.I)
# Spoken filler before the command (live: "Yeah. Go to YouTube and play a song.").
_FILLER = re.compile(r"^(?:(?:yeah|yes|yep|ok|okay|so|um+|uh+|hmm+|alright|right|well|"
                     r"meanwhile|also|now|and)\b[\s,.!]*)+", re.I)
_POLITE = re.compile(
    r"^(?:(?:can|could|would|will) you(?: please)?|please|kindly|i want you to|i'd like you to|"
    r"just|go ahead and|i meant(?: to say)?|i mean|i said|actually)[\s,]+", re.I)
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


# ---- instant PC controls (also run MID-TASK without disturbing it: see controller.guide)
_VOL_WORD = r"(?:the\s+)?(?:system\s+|pc\s+|computer\s+|laptop\s+|speaker\s+)?(?:volume|sound)"
_AMOUNT = r"(?:\s+(?:a\s+(?:bit|little)(?:\s+more)?|a\s+lot|more|further))?"
_VOL_UPDOWN = re.compile(
    rf"^(?:(?P<verb>increase|raise|boost|bump up|turn up|crank up|decrease|lower|reduce|turn down)"
    rf"\s+{_VOL_WORD}|(?:turn|bump|crank)\s+(?:it|{_VOL_WORD}|the music|the song)\s+"
    rf"(?P<dir>up|down)|{_VOL_WORD}\s+(?P<dir2>up|down))"
    rf"{_AMOUNT}(?:\s+by\s+(?P<by>\d{{1,3}})\s*(?:%|percent)?)?"
    rf"(?:\s+to\s+(?P<to>\d{{1,3}})\s*(?:%|percent)?)?$", re.I)
_VOL_SET = re.compile(rf"^(?:set|change|put|make)\s+{_VOL_WORD}\s+(?:to|at)\s+"
                      rf"(?P<to>\d{{1,3}})\s*(?:%|percent)?$", re.I)
_VOL_EASY = re.compile(r"^(?:make it\s+|a bit\s+|little\s+)?(?P<w>louder|quieter|softer)$"
                       r"|^(?P<w2>max(?:imum)?|full)\s+volume$", re.I)
_MUTE = re.compile(rf"^(?P<w>mute|unmute)(?:\s+(?:it|{_VOL_WORD}|the (?:pc|computer|music)))?$",
                   re.I)
_MEDIA = re.compile(
    r"^(?:(?P<pause>pause|stop|resume|unpause)\s+(?:the\s+|this\s+)?(?:music|song|video|track|"
    r"playback|youtube)|(?:play\s+(?:the\s+)?|skip\s+to\s+(?:the\s+)?|go\s+to\s+(?:the\s+)?)?"
    r"(?P<dir>next|previous|last)\s+(?:song|track|video)|skip\s+(?:this\s+)?(?:song|track|video|it))$",
    re.I)
_TABS = re.compile(r"^(?:close|clear|shut)\s+(?:all\s+)?(?:the\s+|of\s+the\s+|your\s+)?"
                   r"(?:browser\s+)?tabs(?:\s+in\s+(?:the\s+)?(?:browser|chrome))?$", re.I)
# Words that describe a kind of song rather than name one ("a trending Telugu song").
_DESCRIBED = re.compile(
    r"\b(?:trending|latest|new|top|best|popular|hit|hits|old|classic|sad|happy|romantic|love|"
    r"party|dance|devotional|relaxing|calm|lofi|lo-fi|telugu|hindi|tamil|kannada|malayalam|"
    r"bollywood|tollywood|english|punjabi|marathi|bengali|kpop|k-pop|instrumental|workout)\b",
    re.I)
# "play a song" names no song: play something popular rather than searching for "song".
_GENERIC_PLAY = re.compile(r"^(?:a\s+|some\s+|any\s+|me\s+)*(?:song|songs|music|good song|"
                           r"nice song|good music|something)$", re.I)
SIDE_KINDS = {"volume", "media", "tabs", "lock", "call"}

# "lock my PC", "lock the phone", "lock the screen", "lock my laptop screen", "lock it".
# Locking only (Windows / Android lock screens): Zoro can't and won't unlock anything.
_LOCK = re.compile(
    r"^(?:lock|lockdown|lock down)(?:\s+(?:up|down))?(?:\s+(?:my|the|this|your))?"
    r"(?:\s+(?P<what>pc|computer|laptop|desktop|system|windows|phone|mobile|cell ?phone|"
    r"smartphone|android|device|screen|it))?(?:\s+(?:screen|now))?$", re.I)
_PHONE_WORDS = {"phone", "mobile", "cellphone", "cell phone", "smartphone", "android"}
_PC_WORDS = {"pc", "computer", "laptop", "desktop", "system", "windows"}

# Phone calls (always on the phone, asked from either device). Arg = "<action>:<names>".
_CALLWORD = r"(?:\s+(?:the|this|that|my|an?|incoming))*(?:\s+(?:phone|incoming|mobile))?\s+call"
# Over a ringtone, speech-to-text hears "lift the call" as "lift the car / guard / cold"
# (live). With an answer/hang-up verb these can only mean the call; if nothing is ringing
# the phone just says so.
_HEARD_CALL = (r"(?:\s+(?:the|this|that|my|a))*\s+(?:calls?|car|cars|cal|kal|caul|cold|coal|col|"
               r"cole|cool|guard|card|cart|kar|carl|court|core|caller|kaal|gal)")
_ANSWER = re.compile(rf"^(?:answer|lift|pick\s?up|attend|receive|accept|take)(?:{_CALLWORD}|"
                     rf"{_HEARD_CALL}|"
                     r"(?:\s+(?:the|my))?\s+phone)$|^(?:pick|lift)\s+(?:it|the\s+(?:phone|call))\s+up$"
                     r"|^(?:pick\s?up|answer it|lift it)$", re.I)
_END = re.compile(rf"^(?:end|hang\s?up|cut|disconnect|drop|stop|finish|reject|decline)(?:{_CALLWORD})$"
                  rf"|^(?:end|hang\s?up|cut|disconnect|reject|decline){_HEARD_CALL}$"
                  r"|^hang\s?up(?:\s+(?:the\s+)?(?:phone|call))?$|^cut\s+it$", re.I)
_MERGE = re.compile(r"^(?:merge|join)\s+(?:the\s+|all\s+(?:the\s+)?|both\s+(?:the\s+)?)?(?:calls?|them)"
                    r"(?:\s+together)?$|^make\s+(?:it\s+)?a\s+conference(?:\s+call)?$", re.I)
_ADD = re.compile(r"^(?P<verb>add|conference\s+in|conference|bring\s+in|loop\s+in|include|merge)\s+"
                  r"(?:in\s+)?(?P<who>[\w .'+-]{2,60}?)"
                  r"(?P<ctx>\s+(?:to|into|in|on|in\s?to)\s+(?:the\s+|this\s+|my\s+)?(?:call|conference"
                  r"(?:\s+call)?|line))?$", re.I)
_DIAL = re.compile(r"^(?:call|dial|ring|phone|video call|make\s+a\s+(?:phone\s+)?call\s+to|"
                   r"place\s+a\s+call\s+to)\s+(?P<who>[\w .'+-]{2,40}?)"
                   r"(?:\s+(?:on\s+(?:his|her|their|the)\s+)?(?:mobile|phone|cell|number))?$"
                   r"|^give\s+(?P<who2>[\w .'+-]{2,40}?)\s+a\s+(?:call|ring)$", re.I)
_NOT_WHO = re.compile(r"^(?:me|it|him|her|them|back|that|this|those|someone|somebody|anyone|"
                      r"an?\s|the\s|function|api|method|meeting|quits|off)\b", re.I)


def _names(who: str) -> list[str]:
    parts = re.split(r"\s*(?:,|\band\b|&)\s*", who.strip(" .,"))
    return [p.strip(" .") for p in parts if p.strip(" .")][:4]


def _call(t: str) -> Optional["Command"]:
    if _ANSWER.match(t):
        return Command("call", "answer:", needs_device=True)
    if _END.match(t):
        return Command("call", "end:", needs_device=True)
    if _MERGE.match(t):
        return Command("call", "merge:", needs_device=True)
    m = _ADD.match(t)
    if m and not _NOT_WHO.match(m["who"]) and not re.search(r"\b(?:to|into)\s+(?:my|the)\s+"
                                                            r"(?!call|conference|line)\w+", t, re.I):
        sure = bool(m["ctx"]) or not m["verb"].lower().startswith("add")
        names = _names(m["who"])
        if names and (sure or len(names[0].split()) <= 3):
            # Bare "add Roshan": only while on a call (else it's some other request).
            return Command("call", ("add:" if sure else "add?:") + "|".join(names), needs_device=True)
    m = _DIAL.match(t)
    if m:
        who = (m["who"] or m["who2"] or "").strip()
        if who and not _NOT_WHO.match(who) and len(who.split()) <= 4:
            return Command("call", "call:" + who, needs_device=True)
    return None

# "take a photo in 5 seconds", "take a selfie", "record a 10 second video",
# "click a picture with the back camera after ten seconds".
_CAM_VERB = re.compile(r"^(?:take|click|capture|snap|shoot|record|make|start recording|"
                       r"film|get)\b", re.I)
_CAM_PHOTO = re.compile(r"\b(?:photo|photos|picture|pic|pics|selfie|snap|snapshot)\b", re.I)
_CAM_VIDEO = re.compile(r"\b(?:video|videos|clip|recording)\b|^(?:start\s+)?record(?:ing)?\b", re.I)
_CAM_NOT = re.compile(r"\b(?:screen|screenshot|screen ?shot|window|page|tab|of (?:the|this|that|my) "
                      r"(?:screen|page|website|document|file|design))\b", re.I)
_NUM_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
              "seven": 7, "eight": 8, "nine": 9, "ten": 10, "fifteen": 15, "twenty": 20,
              "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "a": 1, "an": 1}
_NUM = r"(\d{1,3}|" + "|".join(sorted(_NUM_WORDS, key=len, reverse=True)) + r")"
_SECS = r"\s*-?\s*(?:s|sec|secs|second|seconds)\b"
_MINS = r"\s*-?\s*(?:min|mins|minute|minutes)\b"


def _num(s: str) -> int:
    return int(s) if s.isdigit() else _NUM_WORDS.get(s.lower(), 0)


def _camera(t: str) -> Optional["Command"]:
    """A photo / video request -> Command("camera", "photo|video:delay:duration:front|back")."""
    if len(t) > 120 or not _CAM_VERB.match(t) or _CAM_NOT.search(t):
        return None
    video = bool(_CAM_VIDEO.search(t))
    if not video and not _CAM_PHOTO.search(t):
        return None
    delay, duration = None, None
    # "in 5 seconds", "after ten sec", "with a 5 second timer", "5 sec timer", "timer of 10"
    m = re.search(rf"\b(?:in|after|wait)\s+{_NUM}{_SECS}", t, re.I) or \
        re.search(rf"\b{_NUM}{_SECS}\s*(?:timer|delay|countdown)", t, re.I) or \
        re.search(rf"\b(?:timer|delay|countdown)\s+(?:of\s+)?{_NUM}", t, re.I)
    if m:
        delay = _num(m.group(1))
    if video:
        rest = t[:m.start()] + t[m.end():] if m else t
        d = re.search(rf"\b{_NUM}{_MINS}", rest, re.I)
        if d:
            duration = _num(d.group(1)) * 60
        else:
            d = re.search(rf"\b{_NUM}{_SECS}", rest, re.I)
            if d:
                duration = _num(d.group(1))
    elif delay is None:
        d = re.search(rf"\b{_NUM}{_SECS}", t, re.I)            # "take a photo 5 sec"
        if d:
            delay = _num(d.group(1))
    if re.search(r"\b(?:immediately|right away|instantly|no timer|without (?:a )?timer)\b",
                 t, re.I) and delay is None:
        delay = 0
    delay = 3 if delay is None else max(0, min(30, delay))
    duration = 10 if duration is None else max(1, min(60, duration))
    # Like the phone's camera app: the back camera unless it's a selfie / the front camera
    # is asked for. Unsaid -> left to the device (a phone uses the back; a PC has one webcam).
    if re.search(r"\b(?:back|rear|main|primary|outside)\s*(?:-\s*)?(?:camera|cam)\b|"
                 r"\bwith\s+the\s+back\b|\b(?:using|use)\s+(?:the\s+)?back\b", t, re.I):
        facing = "back"
    elif re.search(r"\bselfies?\b|\b(?:front|selfie|inside)\s*(?:-\s*)?(?:facing\s+)?(?:camera|cam)\b|"
                   r"\bof\s+me\b|\bof\s+myself\b", t, re.I):
        facing = "front"
    else:
        facing = ""
    mode = "video" if video else "photo"
    return Command("camera", f"{mode}:{delay}:{duration if video else 0}:{facing}",
                   needs_device=True)


def camera_args(arg: str) -> dict:
    mode, delay, duration, facing = (arg.split(":") + ["", "", "", ""])[:4]
    out = {"mode": mode or "photo", "delay_s": int(delay or 3)}
    if facing:
        out["camera"] = facing
    if out["mode"] == "video":
        out["duration_s"] = int(duration or 10)
    return out


def _control(t: str) -> Optional["Command"]:
    m = _VOL_SET.match(t)
    if m:
        return Command("volume", f"set:{min(100, int(m['to']))}", needs_device=True)
    m = _VOL_UPDOWN.match(t)
    if m:
        if m["to"]:
            return Command("volume", f"set:{min(100, int(m['to']))}", needs_device=True)
        verb = (m["verb"] or m["dir"] or m["dir2"] or "").lower()
        up = verb in ("up", "increase", "raise", "boost", "bump up", "turn up", "crank up")
        step = int(m["by"]) if m["by"] else (20 if re.search(r"a lot", t, re.I) else 10)
        return Command("volume", f"{'up' if up else 'down'}:{min(step, 50)}", needs_device=True)
    m = _VOL_EASY.match(t)
    if m:
        if m["w2"]:
            return Command("volume", "set:100", needs_device=True)
        return Command("volume", "up:10" if m["w"].lower() == "louder" else "down:10",
                       needs_device=True)
    m = _MUTE.match(t)
    if m:
        return Command("volume", m["w"].lower(), needs_device=True)
    m = _MEDIA.match(t)
    if m:
        if m["pause"]:
            return Command("media", "play_pause", needs_device=True)
        return Command("media", "previous" if (m["dir"] or "").lower() in ("previous", "last")
                       else "next", needs_device=True)
    if _TABS.match(t):
        return Command("tabs", "close_all", needs_device=True)
    if re.match(r"^unlock\b", t, re.I) and len(t.split()) <= 5:
        return Command("unlock", "", needs_device=False)
    c = _call(t)
    if c is not None:
        return c
    m = _LOCK.match(t)
    if m:
        what = (m["what"] or "").lower()
        # No device named ("lock the screen", "lock it"): the one the user is talking to.
        target = "phone" if what in _PHONE_WORDS else "pc" if what in _PC_WORDS else "here"
        return Command("lock", target, needs_device=True)
    return None


# A question to Zoro ABOUT Zoro ("do you know Telugu?", "what can you do?") -> a direct,
# conversational answer; live it became a web search + a Wikipedia summary of Telugu.
_CHAT = re.compile(
    r"^(?:(?:do|can|could|will|would|are|have|did)\s+you\s+(?:know|speak|understand|read|write|"
    r"sing|talk|like|love|remember|hear|see|listen|support|have|feel|dream|think)\b|"
    r"(?:who|what)\s+are\s+you\b|what(?:'s|\s+is)\s+your\s+name|what\s+can\s+you\s+do|"
    r"how\s+are\s+you|are\s+you\s+(?:there|listening|awake|ok|okay|real|a\s+robot|an?\s+ai|human)|"
    r"(?:thank\s+you|thanks)(?:\s+(?:zoro|so\s+much|a\s+lot))?$|good\s+(?:job|morning|night|"
    r"evening|afternoon)\b|who\s+(?:made|built|created)\s+you)", re.I)


def chat_question(text: str) -> bool:
    t = (text or "").strip().strip("\"'")
    for _ in range(2):
        t = _FILLER.sub("", t).strip()
        t = _LEAD.sub("", t).strip()
    t = re.sub(r"^\W*(?:(?:no|i meant|i mean|actually)\b[\s,.!]*)*", "", t, flags=re.I)
    if len(t) > 160 or _CHAT_ACTION.search(t):
        return False
    return bool(_CHAT.match(t))


# "do you know how to open X" is a request, not chat.
_CHAT_ACTION = re.compile(r"\b(open|play|send|book|search|find|show me|download|install|"
                          r"create|make|set|turn|close|call|message|weather)\b", re.I)


def side_command(text: str) -> Optional["Command"]:
    """An instant control inside what the user said mid-task ("Song play hodgkin. Can you
    increase the volume?") - checked sentence by sentence."""
    for part in re.split(r"(?<=[.!?])\s+", text or ""):
        c = parse(part)
        if c is not None and c.kind in SIDE_KINDS:
            return c
    return None


@dataclass
class Command:
    kind: str            # weather | play | open_url | open_app | ask
    arg: str             # place | query | url | app name
    needs_device: bool


def normalize(prompt: str) -> str:
    t = (prompt or "").strip().strip("\"'")
    for _ in range(2):
        t = _FILLER.sub("", t).strip()
        t = _LEAD.sub("", t)
    for _ in range(2):
        t = _POLITE.sub("", t).strip()
    t = re.sub(r"[?.!]+$", "", t).strip()
    # Speech-to-text punctuates pauses: "Play. Roshani. Roshani." is "play Roshani Roshani"
    # (live: the full stop hid the command and Zoro asked a menu question). Dots INSIDE a
    # word (google.com) are kept.
    if len(t) <= 80 and not re.search(r"\b(?:and|then|also)\b", t, re.I):
        t = re.sub(r"\s*[.!?;,]+\s+", " ", t)
    t = _TAIL.sub("", t).strip()
    return re.sub(r"\s+", " ", t)


def parse(prompt: str) -> Optional[Command]:
    if re.search(r"[.!?]\s+\S", (prompt or "").strip()):
        c = side_command(prompt)         # "Song play hodgkin. Can you increase the volume?"
        if c is not None:
            return c
    t = normalize(prompt)
    if not t or len(t) > 300 or re.search(r"\b(and then|then|after that|and also)\b", t, re.I):
        return None
    if chat_question(re.sub(r"^\W*(?:i meant|i mean|actually)\b[\s,.]*", "", prompt or "",
                            flags=re.I)):
        return Command("chat", (prompt or "").strip(), needs_device=False)
    c = _control(t) or _camera(t)
    if c is not None:
        return c
    what = only_deploy(t)
    if what is not None and deploy_intent(prompt) == "yes":
        return Command("deploy", what, needs_device=True)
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
        if _GENERIC_PLAY.match(m["q"].strip()):
            return Command("play", "trending songs India this week", needs_device=True)
        q = re.sub(r"^(?:me\s+|some\s+|a\s+|the\s+)+", "", m["q"].strip(), flags=re.I)
        # "play the song Roshni Roshni" -> "Roshni Roshni" (live: searched "song Roshni …")
        q = re.sub(r"^(?:song|songs|video|track|music)\s+(?:called\s+|named\s+|titled\s+)?",
                   "", q, flags=re.I).strip()
        # "Roshni Roshni song" -> "Roshni Roshni"; but "trending Telugu song" is a description
        # and needs the word (stripped it searched "trending Telugu").
        if not _DESCRIBED.search(q):
            q = re.sub(r"\s+(?:song|songs|video|track|music)(?:\s+(?:in|on)\s+youtube)?$", "",
                       q, flags=re.I).strip() or q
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
