"""
Email lane: "send a mail to Ravi saying I'll be late" -> a proper, formal email, sent
through Gmail on the user's phone ONLY after they've seen the draft and said "send".

  1. Who + what: taken from the request; whatever is missing is asked for (who to send
     it to, what it should say). A name with no address: "What's Ravi's email address?",
     asked once and then remembered (memory kind "contact").
  2. Draft: subject + a structured formal body (greeting, clear paragraphs, closing,
     the user's name), written from however little context the user gave. Facts the
     user didn't give (dates, numbers, names) are never invented.
  3. Show the draft and ask: "send" sends it, anything else is a change ("make it
     shorter", "add that I'll join by 11") and the draft is rewritten and shown again.
  4. Send: the phone's `email.send` opens Gmail's compose screen filled in and taps Send.

Addresses are never made up: one used must appear in the user's own words or in a
remembered contact.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

EMAIL_ADDR = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")

# "send / draft / write / compose an email|mail …", "email Ravi that …", "mail it to …".
_VERB = r"(?:send|draft|write|compose|prepare|drop|shoot|type|create|make)"
_REQUEST = re.compile(
    rf"\b{_VERB}\b(?:\s+\w+){{0,4}}?\s+(?:an?\s+|the\s+|formal\s+|quick\s+)*"
    rf"(?:e-?mail|mail|gmail)\b"
    rf"|^(?:please\s+)?(?:e-?mail|mail)\s+(?!me\b)(?:to\s+)?[\w.@+-]+"
    rf"|\b(?:e-?mail|mail)\s+(?:to|for)\s+[\w.@+-]+", re.I)
# Reading / checking mail, or mail settings, are other jobs.
_NOT = re.compile(r"\b(?:check|read|open|show|summari[sz]e|search|find|delete|archive|any new|"
                  r"unread|inbox|reply to (?:the|this|that|his|her)|forward)\b", re.I)

_SEND = re.compile(r"^\W*(?:(?:ok(?:ay)?|yes|yeah|yep|sure|fine|great|perfect|good|looks good|"
                   r"that'?s (?:good|fine|perfect)|go ahead|please|zoro|alright)[\s,.!]*)*"
                   r"(?:send|send it|send this|send that|send the (?:e-?)?mail|send now|"
                   r"yes send(?: it)?|ok(?:ay)? send(?: it)?|go ahead(?: and send(?: it)?)?|"
                   r"yes|yeah|yep|ok|okay|sure|do it|confirm(?:ed)?|approved?)"
                   r"(?:[\s,.!]*(?:it|now|please|thanks|thank you))*\W*$", re.I)
_CANCEL = re.compile(r"^\W*(?:no|nope|cancel|stop|don'?t send(?: it)?|do not send(?: it)?|"
                     r"never ?mind|leave it|forget it|discard(?: it)?)"
                     r"(?:[\s,.!]*(?:it|now|please|thanks|thank you|the (?:e-?)?mail))*\W*$", re.I)

MAX_ROUNDS = 6

PARSE_SYSTEM = """You read a user's request to send an email and pull out its parts.
Return JSON only: {"to_name": "", "to_email": "", "about": "", "tone": ""}
- to_name: the person/organisation it is for, as the user named them ("Ravi", "my manager",
  "HR"), else "".
- to_email: an email address ONLY if the user literally wrote/said one, else "".
- about: everything the user said the email should say or be about, in their words
  (purpose, details, dates, names). "" if they gave no content at all.
- tone: "formal" unless the user asked for something else (friendly, casual, short...).
Never invent anything."""

DRAFT_SYSTEM = """You write emails for the user. Write ONE complete, ready-to-send email.
Return JSON only: {"subject": "...", "body": "..."}
Rules:
- Tone: formal and polite unless TONE says otherwise; clear, natural English.
- Structure the body as a real email, with blank lines between parts:
  greeting ("Dear <first name or title>," — "Dear Sir/Madam," if no name, "Hi <name>," only
  for a casual tone), then 1-3 short paragraphs that say what the user wants clearly
  (purpose first, then details, then any request / next step), then a closing line
  ("Thank you." / "Looking forward to your reply." as fits), then the sign-off
  ("Best regards," / "Regards,") and the sender's name on its own line.
- Expand the user's few words into a complete, well-formed message, but NEVER invent facts:
  no dates, times, amounts, reasons, names, phone numbers or promises the user didn't give.
  If something would normally be stated but wasn't given, word it generally instead.
- No placeholders like [Date] or <name>, no markdown, no notes to the user.
- Subject: short and specific (3-8 words), no "Subject:" prefix.
- If CHANGE REQUEST is given, rewrite the CURRENT DRAFT to apply it and keep the rest."""


def is_email_request(prompt: str) -> bool:
    t = (prompt or "").strip()
    if not t or len(t) > 1500:
        return False
    if _NOT.search(t) and not re.search(rf"\b{_VERB}\b", t, re.I):
        return False
    if re.search(r"\b(?:check|read)\s+(?:my\s+)?(?:e-?mails?|mails?|inbox)\b", t, re.I):
        return False
    return bool(_REQUEST.search(t))


def is_send(answer: str) -> bool:
    return bool(_SEND.match((answer or "").strip()))


def is_cancel(answer: str) -> bool:
    return bool(_CANCEL.match((answer or "").strip()))


def find_address(text: str) -> str:
    """An address in typed or spoken form ("ravi dot kumar at gmail dot com")."""
    m = EMAIL_ADDR.search(text or "")
    if m:
        return m.group(0).strip(".")
    t = (text or "").lower()
    if not re.search(r"\bat\b", t) or not re.search(r"\bdot\b|\.", t):
        return ""
    t = re.sub(r"\s+(?:at the rate|at sign|at)\s+", "@", t)
    t = re.sub(r"\s*\bdot\b\s*", ".", t)
    t = re.sub(r"\s*\b(?:underscore)\b\s*", "_", t)
    t = re.sub(r"\s*\b(?:hyphen|dash)\b\s*", "-", t)
    m = re.search(r"([a-z0-9._%+-]+(?:\s[a-z0-9._%+-]+)?)@([a-z0-9.-]+\.[a-z]{2,})", t)
    if not m:
        return ""
    local = m.group(1).split()[-1]             # "it's ravi@…" -> "ravi"
    addr = f"{local}@{m.group(2)}".strip(".")
    return addr if EMAIL_ADDR.fullmatch(addr) else ""


def contact_memory(name: str, addr: str) -> str:
    return f"{name.strip()}'s email address is {addr}"


_CONTACT = re.compile(r"^(?P<name>.+?)'s email address is (?P<addr>\S+@\S+)$", re.I)


def match_contact(name: str, memories: list[str]) -> str:
    """A remembered address for this name: exact name first, then a unique first-name match."""
    want = re.sub(r"\s+", " ", (name or "").strip().lower())
    want = re.sub(r"^(?:my|mr\.?|mrs\.?|ms\.?|dr\.?)\s+", "", want)
    if not want:
        return ""
    rows = []
    for m in memories:
        c = _CONTACT.match((m or "").strip())
        if c:
            n = re.sub(r"^(?:my|mr\.?|mrs\.?|ms\.?|dr\.?)\s+", "",
                       re.sub(r"\s+", " ", c["name"].strip().lower()))
            rows.append((n, c["addr"].strip(".")))
    for n, a in rows:
        if n == want:
            return a
    first = [a for n, a in rows if n.split(" ")[0] == want.split(" ")[0]]
    return first[0] if len(set(first)) == 1 else ""


def format_draft(to_name: str, to_addr: str, subject: str, body: str) -> str:
    who = f"{to_name} <{to_addr}>" if to_name and to_name.lower() != to_addr.lower() else to_addr
    return f"To: {who}\nSubject: {subject}\n\n{body}"


@dataclass
class Draft:
    to_name: str = ""
    to_addr: str = ""
    about: str = ""
    tone: str = "formal"
    sender: str = ""
    subject: str = ""
    body: str = ""
    changes: list[str] = field(default_factory=list)


Ask = Callable[[str], Awaitable[Optional[str]]]          # question -> answer (None = cancelled)
Json = Callable[..., Awaitable[dict]]


async def parse(prompt: str, complete_json: Json) -> Draft:
    d = Draft()
    try:
        data = await complete_json(PARSE_SYSTEM, f"REQUEST: {prompt}", temperature=0.0,
                                   max_tokens=400)
    except Exception:                                    # noqa: BLE001 — ask instead
        data = {}
    d.to_name = str(data.get("to_name") or "").strip()[:80]
    addr = str(data.get("to_email") or "").strip()
    # Only an address the user really gave (never a model's guess).
    d.to_addr = addr if addr and addr.lower() in (prompt or "").lower() and EMAIL_ADDR.fullmatch(addr) \
        else find_address(prompt)
    d.about = str(data.get("about") or "").strip()[:1500]
    d.tone = str(data.get("tone") or "formal").strip()[:40] or "formal"
    return d


async def write(d: Draft, complete_json: Json) -> bool:
    user = (f"RECIPIENT: {d.to_name or d.to_addr}\nSENDER NAME: {d.sender}\nTONE: {d.tone}\n"
            f"WHAT THE USER WANTS TO SAY: {d.about}")
    if d.body and d.changes:
        user += (f"\n\nCURRENT DRAFT:\nSubject: {d.subject}\n\n{d.body}\n\n"
                 f"CHANGE REQUEST: {d.changes[-1]}")
    data = await complete_json(DRAFT_SYSTEM, user, temperature=0.3, max_tokens=1500)
    subject = re.sub(r"^\s*subject:\s*", "", str(data.get("subject") or ""), flags=re.I).strip()
    body = str(data.get("body") or "").strip()
    body = re.sub(r"\n{3,}", "\n\n", body.replace("\r\n", "\n"))
    if not subject or len(body) < 20:
        return False
    d.subject, d.body = subject[:150], body[:6000]
    return True
