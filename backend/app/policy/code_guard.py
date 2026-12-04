"""
Server-side copy of the pc.run guard (desktop/onepiece_desktop/pcrun.py): clearly
destructive code is refused before the user is even asked to approve it. The desktop
checks again before running. tests/test_pcrun.py keeps the two lists identical.
"""
from __future__ import annotations

import re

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
