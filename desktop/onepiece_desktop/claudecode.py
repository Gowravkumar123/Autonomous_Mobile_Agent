"""
pc.claude — Zoro hands a software job to Claude Code (the same Claude as the user's VS Code
chat) and runs it in a project folder: BUILD from requirements, then an independent REVIEW,
then one FIX round for what the review found. Finally the project opens in VS Code, where
every session can be resumed in the Claude panel.

What Claude may do without asking (the user's choice): create/edit files in the project
folder and run commands there, including project-local installs (npm install in the
project, pip inside the project's .venv). SENSITIVE installs are blocked here — system-wide
packages (npm -g, pip outside a venv), winget/choco/scoop, .msi installers, anything as
admin — and pushing code anywhere. Claude lists what it needed under NEEDS_INSTALL; Zoro
then asks the user (pc.run approval) and continues the build.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

log = logging.getLogger("onepiece.claude")

SPEC = {
    "name": "pc.claude",
    "description": "Build, review or change a software project with Claude Code on this PC "
                   "(the user's own Claude, same as their VS Code chat). action=build: give the "
                   "FULL requirements (and attached requirement files); Claude analyses them, "
                   "writes SPEC.md, builds and tests the project, then a separate Claude "
                   "review runs and one fix round follows. action=review: review an existing "
                   "project. action=change: more work on a project built before. Runs for "
                   "minutes; the project opens in VS Code at the end. If the result lists "
                   "NEEDS_INSTALL, those system-wide installs need the user's approval (run "
                   "them with pc.run), then call action=change to continue.",
    "input_schema": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["build", "review", "change"]},
        "project": {"type": "string", "minLength": 1, "maxLength": 260,
                    "description": "a short project name (a folder in Zoro's workspace) or an "
                                   "existing folder path in the user's home folder"},
        "requirements": {"type": "string", "maxLength": 60000,
                         "description": "build: the complete requirements, in the user's words"},
        "instructions": {"type": "string", "maxLength": 8000,
                         "description": "extra direction: stack, style, what to change/review"},
        "files": {"type": "array", "items": {"type": "string"}, "maxItems": 10,
                  "description": "attached requirement files, exactly as given: a saved path, "
                                 "or `upload:<id>` for a file sent from the phone"},
        "open_vscode": {"type": "boolean"}},
        "required": ["action", "project"], "additionalProperties": False},
    "read_only": False,
}

ALLOWED_TOOLS = ["Read", "Edit", "Write", "MultiEdit", "Glob", "Grep", "Bash", "PowerShell",
                 "NotebookEdit", "TodoWrite", "WebFetch", "WebSearch", "Task"]
# Sensitive: system-wide installs, admin, and code leaving the PC. Claude can't run these;
# it reports them under NEEDS_INSTALL so the user approves them in Zoro.
_SENSITIVE = ["npm install -g", "npm i -g", "npm install --global", "npm i --global",
              "pnpm add -g", "yarn global", "pip install", "pip3 install",
              "python -m pip install", "py -m pip install", "python3 -m pip install",
              "winget", "choco", "scoop", "msiexec", "Start-Process", "runas", "sudo",
              "Install-Module", "Install-Package", "Set-ExecutionPolicy", "reg add",
              "reg delete", "setx", "git push", "npm publish", "docker push"]
DISALLOWED_TOOLS = [f"{tool}({cmd}:*)" for cmd in _SENSITIVE for tool in ("Bash", "PowerShell")]

RULES = (
    "RULES FOR THIS RUN (you are working unattended for the user's assistant, Zoro):\n"
    "- Work only inside the current folder (the project). Never touch files elsewhere.\n"
    "- Project-local installs are fine: `npm install` here, Python packages only inside a "
    "virtual environment in this folder (`python -m venv .venv`, then "
    "`.venv/Scripts/python -m pip install ...`).\n"
    "- SENSITIVE commands are blocked and need the user: system-wide installs (npm -g, pip "
    "outside .venv, winget, choco, scoop, .msi), admin/elevation, registry, git push or "
    "publishing. If you need one, don't work around it; finish everything else and end "
    "with a line `NEEDS_INSTALL: <exact command> — <why>` for each.\n"
    "- Don't start long-running servers and leave them running; start, check, stop.\n"
    "- Don't ask questions — nobody can answer. Make sensible choices and note them.\n"
)


def _find_claude() -> str | None:
    """The Claude Code executable. npm's claude.cmd wraps a native claude.exe; run that
    directly so arguments like `Bash(npm install -g:*)` aren't re-parsed by cmd.exe."""
    found = shutil.which("claude")
    if found and found.lower().endswith((".cmd", ".bat")):
        native = Path(found).parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        if native.is_file():
            return str(native)
    return found


def _safe_name(name: str) -> str:
    """A plain file name (no folders, no odd characters) for a downloaded file."""
    base = Path(name or "file").name
    return (re.sub(r"[^\w.\- ()]+", "_", base).strip(" .") or "file")[:120]


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s[:60] or "project"


def project_dir(project: str, workspace: Path) -> Path | str:
    """The project folder, or why it isn't allowed. A plain name -> workspace/projects/<name>;
    a path -> must be inside the user's home folder (never home itself or AppData)."""
    p = (project or "").strip().strip('"')
    if re.match(r"^[a-zA-Z]:[\\/]|^[\\/]{2}|^~", p):
        home = Path.home().resolve()
        try:
            d = Path(os.path.expanduser(p)).resolve()
        except OSError:
            return "that folder path isn't valid"
        if d == home or home not in d.parents:
            return f"the project folder must be inside {home} (not the home folder itself)"
        if (home / "AppData") in (d, *d.parents) or (home / ".claude") in (d, *d.parents):
            return "that folder holds app data, not a project"
        if not d.exists() and not d.parent.exists():
            return f"{d.parent} doesn't exist"
        return d
    return workspace / "projects" / _slug(p)


class ClaudeCode:
    def __init__(self, workspace: Path, inbox: Path | None = None,
                 progress: Callable[[str], None] | None = None,
                 exe: str | list | None = None, vscode: str | None = None,
                 fetch: Callable[[str, Path], Path] | None = None):
        self.workspace = workspace
        self.inbox = inbox or (workspace / "inbox")
        self.progress = progress or (lambda s: None)
        self.exe = exe if exe is not None else _find_claude()
        self.vscode = vscode if vscode is not None else shutil.which("code")
        self.fetch = fetch      # (upload id, inbox) -> local file: a document sent from the phone
        self._proc: subprocess.Popen | None = None
        self._cancelled = False
        self._lock = threading.Lock()

    def cancel(self) -> None:
        self._cancelled = True
        p = self._proc
        if p is not None and p.poll() is None:
            # claude.cmd -> node: kill the whole tree.
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    # ----------------------------------------------------------------- one Claude run
    def _claude(self, cwd: Path, prompt: str, *, review: bool = False, resume: str = "",
                timeout_s: int = 3600) -> dict:
        base = list(self.exe) if isinstance(self.exe, (list, tuple)) else [self.exe]
        cmd = base + ["-p", "--output-format", "stream-json", "--verbose"]
        if review:
            cmd += ["--permission-mode", "default",
                    "--allowedTools", ",".join(t for t in ALLOWED_TOOLS
                                               if t not in ("Edit", "Write", "MultiEdit",
                                                            "NotebookEdit")),
                    "--disallowedTools", ",".join(["Edit", "Write", "MultiEdit", "NotebookEdit"]
                                                  + DISALLOWED_TOOLS)]
        else:
            cmd += ["--permission-mode", "acceptEdits",
                    "--allowedTools", ",".join(ALLOWED_TOOLS),
                    "--disallowedTools", ",".join(DISALLOWED_TOOLS)]
        if resume:
            cmd += ["--resume", resume]
        env = dict(os.environ)
        env.pop("CLAUDECODE", None)            # a nested run must not think it's inside one
        t0 = time.monotonic()
        try:
            self._proc = p = subprocess.Popen(
                cmd, cwd=str(cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as e:
            return {"ok": False, "error": f"couldn't start Claude Code: {e}"}
        killer = threading.Timer(timeout_s, self.cancel)
        killer.start()
        try:
            p.stdin.write(prompt)
            p.stdin.close()
            final: dict = {}
            session = ""
            for line in p.stdout:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                session = ev.get("session_id") or session
                if ev.get("type") == "result":
                    final = ev
                elif ev.get("type") == "assistant":
                    for b in (ev.get("message") or {}).get("content") or []:
                        note = _describe(b, cwd)
                        if note:
                            self.progress(note)
            p.wait()
            err = (p.stderr.read() or "")[-600:]
        finally:
            killer.cancel()
            self._proc = None
        if self._cancelled:
            return {"ok": False, "error": "stopped", "session": session}
        if not final:
            return {"ok": False, "error": f"Claude Code ended without a result. {err.strip()}"[:700],
                    "session": session}
        return {"ok": not final.get("is_error"), "text": str(final.get("result") or ""),
                "session": final.get("session_id") or session,
                "cost": float(final.get("total_cost_usd") or 0.0),
                "minutes": round((time.monotonic() - t0) / 60, 1),
                "error": "" if not final.get("is_error") else str(final.get("result") or
                                                                  final.get("subtype"))[:500]}

    # ----------------------------------------------------------------- the tool
    def run(self, args: dict) -> dict:
        if not self.exe:
            return {"ok": False, "error": "Claude Code isn't installed on this PC (the `claude` "
                                          "command wasn't found)"}
        with self._lock:
            self._cancelled = False
            try:
                return self._run(args)
            except Exception as e:                           # noqa: BLE001
                log.exception("pc.claude failed")
                return {"ok": False, "error": f"pc.claude failed: {str(e)[:300]}"}

    def _run(self, args: dict) -> dict:
        action = str(args.get("action") or "")
        d = project_dir(str(args.get("project") or ""), self.workspace)
        if isinstance(d, str):
            return {"ok": False, "error": d}
        reqs = str(args.get("requirements") or "").strip()
        extra = str(args.get("instructions") or "").strip()
        if action == "build" and not reqs and not args.get("files"):
            return {"ok": False, "error": "build needs the requirements (text or files)"}
        if action in ("review", "change") and not d.exists():
            return {"ok": False, "error": f"there's no project at {d} yet — build it first"}
        d.mkdir(parents=True, exist_ok=True)
        state_f = d / ".zoro" / "claude.json"
        state = _load(state_f)
        copied = self._copy_files(args.get("files") or [], d)
        if isinstance(copied, str):
            return {"ok": False, "error": copied}

        report: list[str] = [f"Project folder: {d}"]
        cost = 0.0
        # Let the user watch: the folder in the chat, and VS Code open on it from the start
        # (live: the work happened in a hidden folder and VS Code only opened at the end).
        self.progress(f"Claude Code works in {d}")
        if args.get("open_vscode", True) and self._open_vscode(d):
            self.progress("Opened the project in VS Code — files appear there as Claude writes them")
        if action in ("build", "change"):
            if action == "build":
                (d / "docs").mkdir(exist_ok=True)
                if reqs:
                    (d / "docs" / "REQUIREMENTS.md").write_text(reqs, encoding="utf-8")
                self.progress(f"Claude Code is analysing the requirements in {d.name}…")
                prompt = _build_prompt(reqs, extra, copied)
                res = self._claude(d, prompt)
            else:
                self.progress(f"Claude Code is working on {d.name}…")
                res = self._claude(d, RULES + "\nNEXT TASK FOR THIS PROJECT:\n" +
                                   (extra or reqs or "Continue where you left off.") +
                                   "\n\nEnd with a short summary of what you changed.",
                                   resume=state.get("build_session", ""))
            cost += res.get("cost", 0.0)
            if not res.get("ok"):
                return {"ok": False, "error": f"Claude Code: {res.get('error')}",
                        "text": "\n".join(report)}
            state["build_session"] = res["session"]
            _save(state_f, state)
            report.append(f"BUILD ({res['minutes']} min):\n{_clip(res['text'], 2500)}")

        # Independent review (a fresh session, read-only).
        self.progress("A separate Claude session is reviewing the project…")
        rev = self._claude(d, _review_prompt(extra if action == "review" else ""), review=True)
        cost += rev.get("cost", 0.0)
        if not rev.get("ok"):
            report.append(f"REVIEW failed: {rev.get('error')}")
            return self._finish(args, d, report, cost, state, state_f)
        issues = _issues(rev["text"])
        state["review_session"] = rev["session"]
        report.append(f"REVIEW ({rev['minutes']} min): " +
                      (f"{len(issues)} issue(s) to fix" if issues else "no blocking issues") +
                      "\n" + _clip(rev["text"], 2000))

        if issues and action in ("build", "change"):
            self.progress(f"Claude Code is fixing {len(issues)} review finding(s)…")
            fix = self._claude(d, RULES + "\nA REVIEWER found these problems. Fix each one, "
                               "re-run the build/tests, and end with what you fixed:\n" +
                               "\n".join(f"- {i}" for i in issues),
                               resume=state.get("build_session", ""))
            cost += fix.get("cost", 0.0)
            if fix.get("ok"):
                state["build_session"] = fix["session"]
                report.append(f"FIXES ({fix['minutes']} min):\n{_clip(fix['text'], 1500)}")
            else:
                report.append(f"FIXES failed: {fix.get('error')}")
        return self._finish(args, d, report, cost, state, state_f)

    def _finish(self, args, d: Path, report: list[str], cost: float, state, state_f) -> dict:
        _save(state_f, state)
        needs = sorted({m.strip() for m in re.findall(r"NEEDS_INSTALL:\s*(.+)", "\n".join(report))})
        if needs:
            report.append("NEEDS_INSTALL (sensitive — ask the user, run with pc.run once they "
                          "approve, then pc.claude action=change to continue):\n" +
                          "\n".join(f"- {n}" for n in needs))
        if args.get("open_vscode", True) and self.vscode:
            report.append("It's open in VS Code; the Claude sessions are under the Claude "
                          "panel's past conversations for this folder.")
        report.append(f"Claude Code cost about ${cost:.2f} on the user's Claude account.")
        return {"ok": True, "text": "\n\n".join(report)[:9000]}

    def _open_vscode(self, d: Path) -> bool:
        if not self.vscode:
            return False
        try:
            subprocess.Popen([self.vscode, str(d)],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return True
        except OSError:
            return False

    def _copy_files(self, files: list, d: Path) -> list[str] | str:
        out = []
        inbox = self.inbox.resolve()
        for f in files[:10]:
            f = str(f)
            if f.startswith("upload:"):
                # Sent from the phone: download it from the server into the inbox first.
                if self.fetch is None:
                    return "can't fetch files sent from the phone here"
                try:
                    f = str(self.fetch(f[len("upload:"):], self.inbox))
                except Exception as e:                       # noqa: BLE001
                    return f"couldn't download the file sent from the phone: {str(e)[:160]}"
            try:
                src = Path(f).resolve()
            except OSError:
                return f"can't read {f}"
            if inbox not in src.parents or not src.is_file():
                return f"{f} isn't one of the files attached to Zoro"
            name = re.sub(r"^\d{8}-\d{6}-", "", src.name)     # drop the inbox time stamp
            dst = d / "docs" / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            out.append(f"docs/{name}")
        return out


def _build_prompt(reqs: str, extra: str, files: list[str]) -> str:
    parts = [RULES, "\nYOUR JOB: build this project, complete and working, from the "
             "requirements below.\n",
             "1. ANALYSE first: read the requirements" +
             (f" (also the attached files: {', '.join(files)})" if files else "") +
             " and write SPEC.md — goals, features, user flows, tech stack, data model, "
             "assumptions you made, and acceptance criteria you can check.\n"
             "2. BUILD it step by step. Keep it simple and idiomatic; pick a mainstream stack "
             "unless one is specified.\n"
             "3. TEST: add tests for the core logic and run them; build/run the app and check "
             "the acceptance criteria. Fix what fails.\n"
             "4. Write README.md: what it is, how to install, run and test it.\n"
             "5. End with a short summary: what was built, how to run it, what's not done.\n"]
    if extra:
        parts.append(f"\nEXTRA DIRECTION FROM THE USER:\n{extra}\n")
    if reqs:
        parts.append(f"\nREQUIREMENTS (also saved at docs/REQUIREMENTS.md):\n{reqs}\n")
    return "".join(parts)


def _review_prompt(focus: str) -> str:
    return (RULES + "\nYOUR JOB: an independent, strict CODE REVIEW of this project. Do NOT "
            "edit any file. Read SPEC.md, docs/ and README.md if present, then the code. Run "
            "the tests and the build. Check: requirements/acceptance criteria met, bugs, "
            "security problems, broken install/run steps, missing error handling.\n" +
            (f"FOCUS: {focus}\n" if focus else "") +
            "End with your findings, then exactly one line per problem that MUST be fixed:\n"
            "ISSUE: <file> — <problem> — <fix>\n"
            "(no ISSUE lines if it's ready). Minor style points don't get ISSUE lines.\n")


def _issues(text: str) -> list[str]:
    return [m.strip() for m in re.findall(r"^\s*[-*]?\s*ISSUE:\s*(.+)$", text or "", re.M)][:25]


def _describe(block: dict, cwd: Path) -> str:
    """A short progress line for the app from one Claude tool call."""
    if block.get("type") != "tool_use":
        return ""
    name, inp = block.get("name", ""), block.get("input") or {}
    path = str(inp.get("file_path") or inp.get("path") or "")
    if path:
        try:
            path = str(Path(path).resolve().relative_to(cwd.resolve()))
        except (ValueError, OSError):
            path = Path(path).name
    if name in ("Write",):
        return f"Claude: writing {path}"
    if name in ("Edit", "MultiEdit"):
        return f"Claude: editing {path}"
    if name in ("Bash", "PowerShell"):
        return f"Claude: running `{str(inp.get('command') or '')[:90]}`"
    return ""


def _clip(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n] + " …"


def _load(f: Path) -> dict:
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(f: Path, data: dict) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, indent=2), encoding="utf-8")


# ------------------------------------------------------------------ attachments
MAX_ATTACH = 25 * 1024 * 1024
TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".json", ".yaml", ".yml", ".html", ".htm",
            ".xml", ".rst"}


def attach(path: str, inbox: Path) -> dict:
    """Copy a file the user attached into Zoro's inbox and pull out its text.
    Returns {"path", "name", "text"} or {"error"}."""
    try:
        src = Path(path).resolve()
        if not src.is_file():
            return {"error": f"{path} isn't a file"}
        if src.stat().st_size > MAX_ATTACH:
            return {"error": f"{src.name} is over 25 MB"}
    except OSError as e:
        return {"error": f"can't read {path}: {e}"}
    inbox.mkdir(parents=True, exist_ok=True)
    dst = inbox / f"{time.strftime('%Y%m%d-%H%M%S')}-{src.name}"
    shutil.copy2(src, dst)
    return {"path": str(dst), "name": src.name, "text": extract_text(dst)}


def extract_text(f: Path) -> str:
    ext = f.suffix.lower()
    try:
        if ext == ".pdf":
            from pypdf import PdfReader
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
        if ext in TEXT_EXT or not ext:
            return f.read_text(encoding="utf-8", errors="replace")
    except Exception as e:                                   # noqa: BLE001
        log.info("couldn't read text from %s: %s", f.name, e)
        return ""
    return ""
