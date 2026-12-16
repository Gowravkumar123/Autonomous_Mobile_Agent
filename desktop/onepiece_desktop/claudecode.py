"""
pc.claude — Zoro hands a software job to Claude Code (the same Claude as the user's VS Code
chat) and runs it in a project folder: BUILD from requirements, then a CHECK by a separate
Claude that runs the app against every requirement, then FIX and CHECK AGAIN until it passes
(at most MAX_FIX_ROUNDS fixes). "Passed" is only ever the checker's explicit verdict. The
project is open in VS Code, where every session can be resumed in the Claude panel.

Building never publishes anything: GitHub + Vercel is pc.deploy (deploy.py), a separate tool
that runs only when the user asks to deploy.

What Claude may do without asking (the user's choice): create/edit files in the project
folder and run commands there, including project-local installs (npm install in the
project, pip inside the project's .venv). SENSITIVE installs are blocked here — system-wide
packages (npm -g, pip outside a venv), winget/choco/scoop, .msi installers, anything as
admin — and pushing code anywhere. Claude lists what it needed under NEEDS_INSTALL; Zoro
then asks the user (pc.run approval) and continues the build.
"""
from __future__ import annotations

import hashlib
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
                   "writes SPEC.md, builds and tests the project; a separate Claude then "
                   "checks it works against every requirement, and problems are fixed and "
                   "checked again until it passes. action=review: check an existing "
                   "project. action=change: more work on a project built before (also "
                   "checked and fixed). Never publishes. The result starts with VERIFIED or "
                   "NOT VERIFIED — tell the user which. Runs for a long time. If it lists "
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
        "new": {"type": "boolean", "description": "build: never reuse an existing folder; "
                                                  "a number is added if the name is taken"},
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
              "reg delete", "setx", "git push", "npm publish", "docker push",
              # Publishing is pc.deploy's job, and only when the user asks for it.
              "gh repo", "gh release", "gh api", "vercel", "npx vercel", "npx --yes vercel",
              "npx -y vercel", "npx vercel@latest", "npx --yes vercel@latest",
              "npx -y vercel@latest", "netlify", "npx netlify"]
MAX_FIX_ROUNDS = 3
TOTAL_S = 3.7 * 3600             # everything in one call; the server waits 4 h
DISALLOWED_TOOLS = [f"{tool}({cmd}:*)" for cmd in _SENSITIVE for tool in ("Bash", "PowerShell")]

RULES = (
    "RULES FOR THIS RUN (you are working unattended for the user's assistant, Zoro):\n"
    "- Work only inside the current folder (the project). Never touch files elsewhere.\n"
    "- Project-local installs are fine: `npm install` here, Python packages only inside a "
    "virtual environment in this folder (`python -m venv .venv`, then "
    "`.venv/Scripts/python -m pip install ...`).\n"
    "- SENSITIVE commands are blocked and need the user: system-wide installs (npm -g, pip "
    "outside .venv, winget, choco, scoop, .msi), admin/elevation, registry, git push, "
    "creating repositories, deploying or publishing anywhere. If you need an install, don't "
    "work around it; finish everything else and end "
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


class Track:
    """How far a job is: its stages, the current one, and how much Claude has done.
    Sent with every progress line, so the phone and the PC app can show it."""

    BUILD = ["Understand the request", "Plan and build", "Check it works",
             "Fix what the check found", "Ready"]
    CHANGE = ["Make the change", "Check it works", "Fix what the check found", "Ready"]
    REVIEW = ["Check it works", "Ready"]
    DEPLOY = ["Check sign-ins", "Get it ready for Vercel", "Check it works",
              "Fix what the check found", "Create the Vercel project", "Put the code on GitHub",
              "Vercel settings", "Go live", "Test the live site", "Live"]

    def __init__(self) -> None:
        self.stages: list[str] = []
        self.at, self.detail, self.t0 = -1, "", time.monotonic()
        self.files: set[str] = set()
        self.commands = 0

    def start(self, stages: list[str]) -> None:
        self.__init__()
        self.stages = list(stages)

    def stage(self, name: str, detail: str = "") -> bool:
        if name not in self.stages:
            return False
        self.at, self.detail = self.stages.index(name), detail
        return True

    def saw(self, block: dict) -> None:
        if block.get("type") != "tool_use":
            return
        inp = block.get("input") or {}
        if block.get("name") in ("Write", "Edit", "MultiEdit") and inp.get("file_path"):
            self.files.add(str(inp["file_path"]))
        elif block.get("name") in ("Bash", "PowerShell"):
            self.commands += 1

    def snapshot(self) -> dict:
        return {"stages": self.stages, "at": self.at, "detail": self.detail,
                "files": len(self.files), "commands": self.commands,
                "minutes": int((time.monotonic() - self.t0) // 60)}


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
        self._timed_out = False
        self._deadline = time.monotonic() + TOTAL_S
        self._needs: set[str] = set()      # NEEDS_INSTALL lines from every Claude run
        self._lock = threading.Lock()
        self.track = Track()

    def stage(self, name: str, detail: str = "") -> None:
        if self.track.stage(name, detail):
            self.progress(f"Stage {self.track.at + 1} of {len(self.track.stages)}: {name}"
                          + (f" ({detail})" if detail else ""))

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def sh(self, cmd: list[str], cwd: Path, *, timeout_s: int = 120, stdin: str = "",
           env: dict | None = None) -> tuple[int, str]:
        """Run one command (git, gh, vercel); Stop kills it too. (exit code, output)."""
        if self._cancelled:
            return 130, "stopped"
        try:
            self._proc = p = subprocess.Popen(
                cmd, cwd=str(cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                env={**os.environ, **(env or {})},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as e:
            return 127, str(e)
        try:
            out, _ = p.communicate(stdin, timeout=timeout_s)
            return p.returncode, out or ""
        except subprocess.TimeoutExpired:
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return 124, f"timed out after {timeout_s}s"
        finally:
            self._proc = None

    def cancel(self) -> None:
        self._cancelled = True
        p = self._proc
        if p is not None and p.poll() is None:
            # claude.cmd -> node: kill the whole tree.
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    # ----------------------------------------------------------------- one Claude run
    def _claude(self, cwd: Path, prompt: str, *, review: bool = False, resume: str = "",
                timeout_s: int = 7200) -> dict:
        if self._cancelled:
            return {"ok": False, "error": "stopped"}
        timeout_s = min(timeout_s, self._deadline - time.monotonic())
        if timeout_s < 60:
            return {"ok": False, "error": "ran out of time (about 3.7 hours in total)"}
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
        def too_long() -> None:
            self._timed_out = True
            self.cancel()
        killer = threading.Timer(timeout_s, too_long)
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
                        self.track.saw(b)
                        note = _describe(b, cwd)
                        if note:
                            self.progress(note)
            p.wait()
            err = (p.stderr.read() or "")[-600:]
        finally:
            killer.cancel()
            self._proc = None
        if self._cancelled:
            return {"ok": False, "session": session, "error":
                    "it took too long and was stopped" if self._timed_out else "stopped"}
        if not final:
            return {"ok": False, "error": f"Claude Code ended without a result. {err.strip()}"[:700],
                    "session": session}
        self._needs |= {m.strip() for m in re.findall(
            r"NEEDS_INSTALL:\s*(.+)", str(final.get("result") or ""))}
        # A resumed session reports its cost since it was first started (live: $77 shown for
        # a $29 deploy): count only what this run added.
        costs_f, sid = cwd / ".zoro" / "costs.json", final.get("session_id") or session
        costs, total = _load(costs_f), float(final.get("total_cost_usd") or 0.0)
        cost = max(0.0, total - float(costs.get(resume, 0.0))) if resume else total
        _save(costs_f, {**costs, sid: total})
        return {"ok": not final.get("is_error"), "text": str(final.get("result") or ""),
                "session": sid, "cost": cost,
                "minutes": round((time.monotonic() - t0) / 60, 1),
                "error": "" if not final.get("is_error") else str(final.get("result") or
                                                                  final.get("subtype"))[:500]}

    # ----------------------------------------------------------------- the tool
    def run(self, args: dict) -> dict:
        if not self.exe:
            return {"ok": False, "error": "Claude Code isn't installed on this PC (the `claude` "
                                          "command wasn't found)"}
        with self._lock:
            self._cancelled = self._timed_out = False
            self._needs, self._deadline = set(), time.monotonic() + TOTAL_S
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
        if action == "build" and args.get("new"):
            base, n = d, 2
            while d.exists():
                d, n = base.with_name(f"{base.name}-{n}"), n + 1
        d.mkdir(parents=True, exist_ok=True)
        state_f = d / ".zoro" / "claude.json"
        state = _load(state_f)
        copied = self._copy_files(args.get("files") or [], d)
        if isinstance(copied, str):
            return {"ok": False, "error": copied}

        report: list[str] = [f"Project folder: {d}"]
        cost = 0.0
        if not getattr(self, "deploying", False):
            self.track.start({"build": Track.BUILD, "change": Track.CHANGE}.get(action, Track.REVIEW))
        # Let the user watch: the folder in the chat, and VS Code open on it from the start
        # (live: the work happened in a hidden folder and VS Code only opened at the end).
        self.progress(f"Claude Code works in {d}")
        if args.get("open_vscode", True) and self._open_vscode(d):
            self.progress("Opened the project in VS Code — files appear there as Claude writes them")
        if not getattr(self, "deploying", False):
            self.stage(self.track.stages[0])
        if action in ("build", "change"):
            if action == "build":
                (d / "docs").mkdir(exist_ok=True)
                state.pop("changes", None)
                if reqs:
                    (d / "docs" / "REQUIREMENTS.md").write_text(reqs, encoding="utf-8")
                self.progress(f"Claude Code is analysing the requirements in {d.name}…")
                self.stage("Plan and build")
                prompt = _build_prompt(reqs, extra, copied)
                res = self._claude(d, prompt)
            else:
                self.progress(f"Claude Code is working on {d.name}…")
                if extra or reqs:        # the checker must know what the user asked for later
                    state["changes"] = (state.get("changes") or [])[-19:] + [(extra or reqs)[:1500]]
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
            report.append(f"BUILD ({res['minutes']} min):\n{_clip(res['text'], 1800)}")

        q = self.quality_loop(d, state, focus=extra if action == "review" else "",
                              fix=action != "review")
        _save(state_f, state)
        if q["verified"]:
            self.stage("Ready")
        return self._finish(args, d, report + q["notes"], cost + q["cost"], q)

    def quality_loop(self, d: Path, state: dict, *, focus: str = "", fix: bool = True) -> dict:
        """CHECK (a fresh, read-only Claude runs the app against the requirements) -> FIX ->
        CHECK again, until the checker says PASS. Each check is a new session, so nobody
        marks their own work. Returns {verified, issues, notes, cost, why}."""
        notes: list[str] = []
        cost, issues, rounds = 0.0, [], 0
        state["verified"] = ""
        while True:
            self.stage("Check it works", "" if not rounds else f"again, after fix {rounds}")
            self.progress("A separate Claude is checking the app against the requirements…"
                          if not rounds else f"Checking again after fix {rounds}…")
            rev = self._claude(d, _review_prompt(focus, issues, state.get("changes")), review=True)
            cost += rev.get("cost", 0.0)
            if not rev.get("ok"):
                why = f"the check didn't finish: {rev.get('error')}"
                notes.append("CHECK failed: " + str(rev.get("error")))
                return {"verified": False, "issues": issues, "notes": notes, "cost": cost, "why": why}
            state["review_session"] = rev["session"]
            issues, verdict = _issues(rev["text"]), _verdict(rev["text"])
            notes.append(f"CHECK {rounds + 1} ({rev['minutes']} min): " +
                         (f"{len(issues)} problem(s)" if issues else verdict or "no verdict") +
                         "\n" + _clip(rev["text"], 1200))
            if verdict == "PASS" and not issues:
                state["verified"] = fingerprint(d)
                self.progress("The check passed: it works as required.")
                return {"verified": True, "issues": [], "notes": notes, "cost": cost, "why": ""}
            if not issues:
                return {"verified": False, "issues": [], "notes": notes, "cost": cost,
                        "why": "the checker didn't confirm that it works"}
            if not fix or rounds >= MAX_FIX_ROUNDS:
                return {"verified": False, "issues": issues, "notes": notes, "cost": cost,
                        "why": f"{len(issues)} problem(s) left" +
                               (f" after {rounds} fix rounds" if fix else "")}
            rounds += 1
            self.stage("Fix what the check found",
                       f"{len(issues)} problem(s), round {rounds} of {MAX_FIX_ROUNDS}")
            self.progress(f"Claude Code is fixing {len(issues)} problem(s) — round {rounds} of "
                          f"at most {MAX_FIX_ROUNDS}…")
            res = self.fix(d, state, issues)
            cost += res.get("cost", 0.0)
            if not res.get("ok"):
                notes.append(f"FIX failed: {res.get('error')}")
                return {"verified": False, "issues": issues, "notes": notes, "cost": cost,
                        "why": f"the fix didn't finish: {res.get('error')}"}
            notes.append(f"FIX {rounds} ({res['minutes']} min):\n{_clip(res['text'], 900)}")

    def fix(self, d: Path, state: dict, issues: list[str]) -> dict:
        res = self._claude(d, RULES + "\nA REVIEWER found these problems. Fix the cause of each "
                           "one (never weaken a test or drop a requirement to make it pass), add "
                           "a test that would have caught it where sensible, re-run the "
                           "build/tests, and end with what you fixed:\n" +
                           "\n".join(f"- {i}" for i in issues),
                           resume=state.get("build_session", ""))
        if res.get("ok"):
            state["build_session"] = res["session"]
        return res

    def _finish(self, args, d: Path, report: list[str], cost: float, q: dict) -> dict:
        # The verdict and anything the user must do go FIRST: the server keeps only the
        # beginning of a long result.
        head = [f"VERIFIED — a separate check confirmed it works as required. Project: {d}"
                if q["verified"] else
                f"NOT VERIFIED — {q['why']}. Tell the user it is not finished. Project: {d}"]
        if q["issues"]:
            head.append("STILL WRONG:\n" + "\n".join(f"- {_clip(i, 220)}" for i in q["issues"][:8]))
        needs = sorted(self._needs)
        if needs:
            head.append("NEEDS_INSTALL (sensitive — ask the user, run with pc.run once they "
                        "approve, then pc.claude action=change to continue):\n" +
                        "\n".join(f"- {n}" for n in needs))
        head.append(f"Claude Code cost about ${cost:.2f} on the user's Claude account. Nothing was "
                    "published; the user can say 'deploy the application' when they want that.")
        return {"ok": True, "text": "\n\n".join(head + report[1:])[:9000]}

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
             "Number every requirement (R1, R2, …) and give each one an acceptance criterion; "
             "cover ALL of them — if one truly can't be done here, say so in SPEC.md.\n"
             "2. BUILD it step by step, to the standard of a product you'd hand to a paying "
             "client: real features (no placeholders, dead buttons or fake data passed off as "
             "real), a clean consistent responsive UI with loading/empty/error states, input "
             "validation, proper authentication and permissions where there are users, secrets "
             "only in environment variables (with a .env.example). Keep the code simple and "
             "idiomatic; pick a mainstream stack unless one is specified.\n"
             "   HOSTING: the user may later deploy to Vercel (serverless, no lasting disk). "
             "Unless the requirements say otherwise choose a stack that runs there, e.g. "
             "Next.js, with data access behind one module so a hosted database can be used "
             "via DATABASE_URL. Do NOT deploy or publish anything yourself.\n"
             "   LOOK: for a website or any UI, first use WebSearch/WebFetch to study current "
             "award-level sites of this kind, then write a design direction in SPEC.md (concept, "
             "type, colour, layout, motion) that is specific to THIS subject — never a generic "
             "template. When effects are asked for, build them properly (e.g. a WebGL/three.js "
             "scene, scroll-driven storytelling, kinetic type, page and cursor interactions), "
             "smooth on a normal laptop and phone, with a fallback for reduced motion. Take "
             "screenshots (desktop and phone width, several scroll positions) in a headless "
             "browser, LOOK at them and improve until it is something you'd be proud to show.\n"
             "   FACTS: use only what the documents say — no invented clients, numbers, projects "
             "or testimonials. PRIVACY: a public site must not show a phone number, home address "
             "or date of birth from a document unless the user asks for it; a professional "
             "e-mail and profile links are fine. Don't offer the original document for download "
             "if it contains them.\n"
             "3. TEST: add tests for the core logic and run them; then start the app and use "
             "it: go through every requirement's acceptance criterion and the main user flows "
             "end to end. Fix what fails and repeat until all pass.\n"
             "4. Write README.md: what it is, how to install, run and test it.\n"
             "5. End with a short summary: what was built, how to run it, what's not done.\n"]
    if extra:
        parts.append(f"\nEXTRA DIRECTION FROM THE USER:\n{extra}\n")
    if reqs:
        parts.append(f"\nREQUIREMENTS (also saved at docs/REQUIREMENTS.md):\n{reqs}\n")
    return "".join(parts)


def _review_prompt(focus: str, previous: list[str] | None = None,
                   changes: list[str] | None = None) -> str:
    return (RULES + "\nYOUR JOB: an independent, strict CODE REVIEW and acceptance check of this "
            "project. Do NOT edit any project file. Someone else built it: believe only what you "
            "see working.\n"
            "1. Read docs/ (the user's requirements), SPEC.md, README.md, then the code. The "
            "REQUIREMENTS decide, not SPEC.md: report anything SPEC.md dropped.\n"
            "2. Follow the README from scratch: install, build, run the tests.\n"
            "3. Start the app and exercise it (HTTP requests; a browser if available): go "
            "through EVERY requirement and the main user flows, including wrong input, missing "
            "permissions and empty data. Stop the app afterwards.\n"
            "4. Look for bugs, security problems, placeholders and broken steps.\n"
            "5. If it has a UI: take screenshots at desktop and phone width and look at them. "
            "Broken layout, missing effects the user asked for, a generic template look when they "
            "asked for more, invented facts, or a private phone number/address on a public site "
            "are problems that must be fixed.\n" +
            ("These were reported before and should be fixed now — check each one again:\n" +
             "\n".join(f"- {i}" for i in previous) + "\n" if previous else "") +
            ("The user asked for these changes later; where they differ from the original "
             "requirements, the change wins:\n" + "\n".join(f"- {c}" for c in changes) + "\n"
             if changes else "") +
            (f"FOCUS: {focus}\n" if focus else "") +
            "End with one line per requirement: `R<n>: pass|fail — <what you saw>`, then "
            "exactly one line per problem that MUST be fixed:\n"
            "ISSUE: <file> — <problem> — <fix>\n"
            "(minor style points don't get ISSUE lines; no problems = no ISSUE line), and as the very last line:\n"
            "VERDICT: PASS   (only if you ran it and every requirement works)\n"
            "VERDICT: FAIL   (anything else, including when you couldn't run it)\n")


# "ISSUE: (none that must be fixed)" is not a problem (live: it cost an extra fix + check).
_NO_ISSUE = re.compile(r"^\W*(?:none|n/?a|nothing|no (?:issues?|problems?))"
                       r"(?:\s+(?:that\s+)?(?:must be fixed|to fix|found|remaining|left))?\W*$", re.I)


def _issues(text: str) -> list[str]:
    found = re.findall(r"^\s*[-*]?\s*\**ISSUE:\**\s*(.+)$", text or "", re.M)
    return [m.strip() for m in found if not _NO_ISSUE.match(m)][:25]


def _verdict(text: str) -> str:
    """The checker's explicit verdict; '' if it gave none (which is never a pass)."""
    found = re.findall(r"^\W*VERDICT:\W*(PASS|FAIL)\b", text or "", re.M)
    return found[-1] if found else ""


_NOT_SOURCE = {"node_modules", ".git", ".zoro", ".venv", "venv", ".vercel", ".next", "dist", "build",
               "out", "coverage", "__pycache__", ".pytest_cache", "data", "uploads", ".turbo"}


def fingerprint(d: Path) -> str:
    """Identifies the exact source that was checked: any later edit makes it stale."""
    h = hashlib.sha256()
    for root, dirs, files in os.walk(d):
        dirs[:] = sorted(x for x in dirs if x not in _NOT_SOURCE)
        for name in sorted(files):
            # Ignore rules and files the Vercel CLI writes don't change what was checked.
            if name in (".gitignore", ".vercelignore", ".env.local") or name.endswith((".db", ".sqlite", ".sqlite3", ".log", "-wal", "-shm", ".tsbuildinfo")):
                continue
            f = Path(root) / name
            try:
                h.update(f.relative_to(d).as_posix().encode() + b"\0" + f.read_bytes() + b"\0")
            except OSError:
                continue
    return h.hexdigest()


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
