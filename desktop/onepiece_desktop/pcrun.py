"""
pc.run — Zoro runs a short PowerShell or Python script on the user's PC (the Open
Interpreter idea): files, folders, settings, installs and system info in seconds instead of
dozens of clicks.

It NEVER runs unapproved: the server shows the user the exact code and only a tap in the
app approves it (a spoken "yes" doesn't). This module adds a second, local line of defence
— clearly destructive commands are refused outright — and runs everything in the Zoro
workspace folder with a timeout and capped output.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

MAX_OUT = 8000
SPEC = {
    "name": "pc.run",
    "description": "Run a short PowerShell or Python script on the user's PC (files, folders, "
                   "settings, system info, installs). The user sees the exact code and must "
                   "approve it in the app first. Working folder: Zoro's workspace. Prefer "
                   "this over clicking for file/system jobs. Returns stdout/stderr.",
    "input_schema": {"type": "object", "properties": {
        "language": {"type": "string", "enum": ["powershell", "python"]},
        "code": {"type": "string", "minLength": 1, "maxLength": 6000},
        "timeout_s": {"type": "integer", "minimum": 5, "maximum": 300}},
        "required": ["language", "code"], "additionalProperties": False},
    "read_only": False,
}

# Never, even with approval: wiping disks/drives, the OS, boot config, power state.
_DENY = [
    r"\bformat(-volume)?\b\s+[a-z]:", r"\bformat-volume\b", r"\bclear-disk\b",
    r"\binitialize-disk\b", r"\bdiskpart\b", r"\bbcdedit\b", r"\bcipher\s+/w",
    r"\bremove-item\b[^\n;|]*\s-recurse\b[^\n;|]*\s['\"]?[a-z]:\\?['\"]?(\s|$|;)",
    r"\b(rd|rmdir)\s+/s\b[^\n]*\b[a-z]:\\?(\s|$)", r"\bdel\s+/[sq]\b[^\n]*\b[a-z]:\\\*",
    r"[a-z]:\\windows\\system32", r"\breg(\.exe)?\s+delete\s+hklm",
    r"remove-item\s+[^\n]*hklm:", r"\bstop-computer\b", r"\brestart-computer\b",
    r"\bshutdown(\.exe)?\b", r"\bvssadmin\b.*\bdelete\b", r"\bwbadmin\b.*\bdelete\b",
    r"shutil\.rmtree\(\s*['\"][a-z]:\\\\?['\"]", r"os\.system\(\s*['\"]\s*(format|shutdown)",
    r"\bset-executionpolicy\b\s+unrestricted\s+-scope\s+localmachine",
    r"\b(invoke-expression|iex)\b[^\n]*\b(downloadstring|invoke-webrequest|iwr)\b",
]


def refusal(language: str, code: str) -> str:
    """'' if allowed to ASK for approval, else why it is refused outright."""
    if language not in ("powershell", "python"):
        return "only powershell or python"
    low = (code or "").lower()
    for pat in _DENY:
        if re.search(pat, low):
            return "refused: this would wipe data, change the system or turn the PC off"
    return ""


def run(language: str, code: str, workspace: Path, timeout_s: int = 60) -> dict:
    why = refusal(language, code)
    if why:
        return {"ok": False, "error": why}
    workspace.mkdir(parents=True, exist_ok=True)
    if language == "powershell":
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-Command", "-"]
    else:
        cmd = [sys.executable, "-I", "-"]
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    t0 = time.monotonic()
    try:
        p = subprocess.run(cmd, input=code, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=str(workspace), timeout=max(5, min(timeout_s, 300)),
                           env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timed out after {timeout_s}s"}
    except OSError as e:
        return {"ok": False, "error": f"couldn't start {language}: {e}"}
    out = (p.stdout or "")[-MAX_OUT:]
    err = (p.stderr or "")[-2000:]
    text = (f"exit code {p.returncode} ({time.monotonic() - t0:.1f}s)\n" + out +
            (f"\n[stderr]\n{err}" if err.strip() else ""))
    # PowerShell reports errors on stderr but still exits 0 (live: a volume script that
    # failed came back "ok" and Zoro believed it).
    ok = p.returncode == 0 and not (language == "powershell" and err.strip())
    return {"ok": ok, "text": text.strip(),
            "error": "" if ok else (err.strip()[:500] or f"exit code {p.returncode}"),
            "structured": {"exit_code": p.returncode}}
