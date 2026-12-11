"""Files the user sends from the phone (requirement documents) for a task on their PC.

Stored under data/uploads/<id>/<name> with an unguessable id; any paired device of the
account may fetch one by id (the PC downloads it for Claude Code). Old uploads expire.
"""
from __future__ import annotations

import logging
import re
import secrets
import shutil
import time
from pathlib import Path

log = logging.getLogger("agent.uploads")

MAX_BYTES = 25 * 1024 * 1024
KEEP_S = 7 * 24 * 3600
ALLOWED = {".pdf", ".docx", ".txt", ".md", ".markdown", ".csv", ".json", ".yaml", ".yml",
           ".html", ".htm", ".xml", ".rst"}
_ID = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def safe_name(name: str) -> str:
    base = Path(name or "file").name
    base = re.sub(r"[^\w.\- ()]+", "_", base).strip(" .") or "file"
    return base[:120]


class Uploads:
    def __init__(self, root: Path):
        self.root = root

    def save(self, name: str, data: bytes) -> dict:
        name = safe_name(name)
        ext = Path(name).suffix.lower()
        if ext not in ALLOWED:
            raise ValueError(f"{ext or 'that file type'} isn't supported — send a PDF, Word "
                             "(.docx) or text file")
        if len(data) > MAX_BYTES:
            raise ValueError("the file is over 25 MB")
        self._expire()
        fid = secrets.token_urlsafe(18)
        d = self.root / fid
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_bytes(data)
        return {"id": fid, "name": name, "bytes": len(data), "text": extract_text(d / name)}

    def path(self, fid: str) -> Path | None:
        if not _ID.match(fid or ""):
            return None
        d = self.root / fid
        files = [f for f in d.iterdir() if f.is_file()] if d.is_dir() else []
        return files[0] if files else None

    def _expire(self) -> None:
        if not self.root.is_dir():
            return
        cutoff = time.time() - KEEP_S
        for d in self.root.iterdir():
            try:
                if d.is_dir() and d.stat().st_mtime < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass


def extract_text(f: Path) -> str:
    """Best-effort text of a PDF / Word / text file ('' if it can't be read here)."""
    ext = f.suffix.lower()
    try:
        if ext == ".pdf":
            try:
                from pypdf import PdfReader
            except ImportError:
                return ""                     # the PC still gets the file itself
            r = PdfReader(str(f))
            return "\n".join((pg.extract_text() or "") for pg in r.pages[:200]).strip()
        if ext == ".docx":
            import zipfile
            from xml.etree import ElementTree as ET
            ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            with zipfile.ZipFile(f) as z:
                root = ET.fromstring(z.read("word/document.xml"))
            paras = ["".join(t.text or "" for t in p.iter(f"{ns}t")) for p in root.iter(f"{ns}p")]
            return "\n".join(p for p in paras if p.strip())
        return f.read_text(encoding="utf-8", errors="replace")
    except Exception as e:                                   # noqa: BLE001
        log.info("couldn't read text from %s: %s", f.name, e)
        return ""


def attachment_block(items: list[dict], budget: int = 20000) -> str:
    """The task-prompt section describing the attached files (their text, capped)."""
    parts = []
    for a in items:
        text = (a.get("text") or "").strip()
        body = text[:min(12000, max(budget, 0))]
        budget -= len(body)
        cut = " (cut here — the full file is attached)" if len(body) < len(text) else ""
        parts.append(f"ATTACHED FILE {a['name']} — pass `upload:{a['id']}` to pc.claude in files\n"
                     + (f"CONTENT:\n{body}{cut}" if body else
                        "(its text couldn't be read on the server; pass the file on to pc.claude)"))
    return ("The user attached {} file(s) from their phone. For building or reviewing software, "
            "pass them to pc.claude in `files` exactly as given.\n\n".format(len(items))
            + "\n\n".join(parts))
