"""
pc.deploy — publish a project: a PRIVATE GitHub repository, then Vercel (production).

Runs only when the user asks to deploy: the server lets it through on the user's own words
and otherwise asks them first. The steps here are plain code, not a model's choice:

  1. GitHub and Vercel signed in?  (the user signs in themselves; nothing is started if not)
  2. Claude makes the project fit Vercel; the same check -> fix loop as a build must PASS.
  3. Secrets, databases and the user's requirement documents are kept out; a scan stops the
     push if a key is still in the code.
  4. Private repo created (or the project's own repo updated), pushed — never forced.
  5. A NEW Vercel project (never one the user already has with that name); generated secrets
     set; stops if a value only the user has (a database URL) is missing.
  6. Deployed, opened, and tested live; one fix + redeploy if something is wrong there.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import shutil
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

from .claudecode import (RULES, ClaudeCode, Track, _clip, _issues, _load, _save, _slug, _verdict,
                         fingerprint, project_dir)

log = logging.getLogger("onepiece.deploy")

SPEC = {
    "name": "pc.deploy",
    "description": "Deploy a project built on this PC: checks it, creates a private GitHub "
                   "repository and pushes it, then deploys to Vercel and tests the live site. "
                   "ONLY when the user asks to deploy / publish / put it online — never as part "
                   "of building. Leave `project` out for the project worked on last. Takes many "
                   "minutes; call it once. If it says the user must do something (sign in, add "
                   "a database), tell them exactly that and finish.",
    "input_schema": {"type": "object", "properties": {
        "project": {"type": "string", "maxLength": 260,
                    "description": "project name or folder; omit for the latest project"}},
        "additionalProperties": False},
    "read_only": False,
}

# Never uploaded. (.vercelignore REPLACES .gitignore for Vercel, so it gets the full list.)
IGNORE = ["node_modules/", ".env", ".env.*", "!.env.example", ".vercel", ".zoro/", ".venv/",
          "__pycache__/", "*.db", "*.db-*", "*.sqlite", "*.sqlite3", "*.pem", "*.key", "*.p12",
          "*.log", "docs/REQUIREMENTS.md", "docs/*.docx", "docs/*.pdf"]
IGNORE_VERCEL = IGNORE + [".git", "SPEC.md"]

_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bsk-[A-Za-z0-9_-]{20,}|\bgsk_[A-Za-z0-9]{20,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}|\bAKIA[0-9A-Z]{16}\b"
    r"|\bAIza[0-9A-Za-z_-]{35}|\bxox[bap]-[A-Za-z0-9-]{20,}|\b[rs]k_live_[A-Za-z0-9]{16,}"
    r"|\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^\s:/@'\"]+:"
    r"(?!password@|pass@|postgres@|secret@|example@|[<$*x])[^\s@'\"]{4,}@(?!localhost|127\.0\.0\.1)")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,60}$")
_URL = re.compile(r"https://[a-z0-9][a-z0-9.-]*\.vercel\.app", re.I)
_QUIET = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "GH_PROMPT_DISABLED": "1",
          "NO_COLOR": "1"}


# Words that don't say WHICH project ("deploy the application" = the latest one).
_GENERIC = {"the", "a", "my", "this", "that", "it", "app", "application", "project", "website",
            "site", "web", "latest", "last", "current", "our", "now", "software", "product"}


class Stop(Exception):
    """Deploying can't continue; the message says what the user should know or do."""


class Broken(Stop):
    """The site itself is at fault (build failed, page errors): Claude can fix that."""


class Deployer:
    def __init__(self, workspace: Path, progress: Callable[[str], None] | None = None,
                 cc: ClaudeCode | None = None, http: Callable[[str], int] | None = None,
                 tools: dict | None = None):
        self.workspace = workspace
        self.progress = progress or (lambda s: None)
        self.cc = cc or ClaudeCode(workspace, progress=progress)
        self.http = http or _status
        npx = shutil.which("npx")
        self.tools = tools or {"git": [shutil.which("git")] if shutil.which("git") else None,
                               "gh": [shutil.which("gh")] if shutil.which("gh") else None,
                               "vercel": [npx, "--yes", "vercel@latest", "--non-interactive"] if npx else None}
        self.done: list[str] = []          # what really happened, for the report
        self.cost = 0.0

    def cancel(self) -> None:
        self.cc.cancel()

    # ------------------------------------------------------------------ commands
    def _cmd(self, tool: str, d: Path, *args: str, timeout_s: int = 180, stdin: str = "",
             ok: bool = True, what: str = "") -> tuple[int, str]:
        if self.cc.cancelled:
            raise Stop("stopped")
        code, out = self.cc.sh([*self.tools[tool], *args], d, timeout_s=timeout_s, stdin=stdin,
                               env=_QUIET)
        if self.cc.cancelled:
            raise Stop("stopped")
        if ok and code != 0:
            raise Stop(f"{what or tool + ' ' + args[0]} failed: {_error(out)}")
        return code, out

    # ------------------------------------------------------------------ the tool
    def run(self, args: dict) -> dict:
        try:
            return {"ok": True, "text": self._run(args)}
        except Stop as e:
            msg = f"NOT DEPLOYED — {e}"
        except Exception as e:                               # noqa: BLE001
            log.exception("pc.deploy failed")
            msg = f"NOT DEPLOYED — unexpected error: {str(e)[:300]}"
        if self.done:
            msg += "\nAlready done: " + "; ".join(self.done)
        if self.cost:
            msg += f"\nClaude Code cost about ${self.cost:.2f}."
        return {"ok": False, "error": msg[:3000]}

    def _run(self, args: dict) -> str:
        d = self._project(str(args.get("project") or ""))
        self.cc.track.start(Track.DEPLOY)
        self.cc.deploying = True
        self.progress(f"Deploying {d.name} ({d})")
        self.cc.stage("Check sign-ins")
        login = self._signed_in(d)
        state_f = d / ".zoro" / "claude.json"
        state = _load(state_f)
        try:
            self._own_repo(d)
            self._ignore_files(d)
            self._make_ready(d, state)
            _save(state_f, state)
            plan = _plan(d)
            self.cc.stage("Create the Vercel project")
            self._vercel_project(d)
            self.cc.stage("Put the code on GitHub")
            repo = self._github(d, login, state)
            self.cc.stage("Vercel settings")
            self._env(d, plan)
            self.cc.stage("Go live")
            try:
                url = self._publish(d)
            except Broken as e:
                url = self._repair(d, state, e)
            self.cc.stage("Test the live site")
            self._live_check(d, state, url)
            state["url"] = url
            self.cc.stage("Live")
        finally:
            self.cc.deploying = False
            _save(state_f, state)
        live = self.live
        return (f"DEPLOYED. Live: {url}\nCode: {repo} ({self._visibility(d, repo)})\n"
                f"LIVE CHECK: {live}\nClaude Code cost about ${self.cost:.2f}.\nProject folder: {d}")

    def _project(self, name: str) -> Path:
        root = self.workspace / "projects"
        words = set(_slug(name).split("-")) - _GENERIC if name.strip() else set()
        if words:
            d = project_dir(name, self.workspace)
            if isinstance(d, str):
                raise Stop(d)
            if d.is_dir():
                return d
            have = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
            # "the recruitment portal" -> recruitment-management-portal, if only one fits.
            fits = [n for n in have if words <= set(n.split("-"))]
            if len(fits) == 1:
                return root / fits[0]
            raise Stop(f"there's no project called '{name}'. Projects here: {', '.join(have) or 'none'}")
        built = list(root.glob("*/.zoro/claude.json"))
        if not built:
            raise Stop("no project has been built yet")
        return max(built, key=lambda f: f.stat().st_mtime).parent.parent

    def _signed_in(self, d: Path) -> str:
        """Both accounts ready, checked BEFORE anything is spent or uploaded."""
        missing = []
        if not self.tools.get("git") or not self.tools.get("gh"):
            missing.append("install Git and the GitHub CLI (gh), then run `gh auth login`")
            login = ""
        else:
            code, out = self._cmd("gh", d, "api", "user", "--jq", ".login", ok=False)
            login = out.strip().splitlines()[-1].strip() if code == 0 and out.strip() else ""
            if not login:
                missing.append("sign in to GitHub: run `gh auth login` in a terminal")
        if not self.tools.get("vercel"):
            missing.append("install Node.js (Vercel needs npx)")
        elif self._cmd("vercel", d, "whoami", ok=False, timeout_s=240)[0] != 0:
            missing.append("sign in to Vercel: run `npx vercel login` in a terminal on the PC")
        if missing:
            raise Stop("the user needs to do this once, then ask again: " + "; ".join(missing))
        return login

    # ------------------------------------------------------------------ make it deployable
    def _own_repo(self, d: Path) -> None:
        code, out = self._cmd("git", d, "rev-parse", "--show-toplevel", ok=False)
        if code == 0 and Path(out.strip()).resolve() != d.resolve():
            raise Stop(f"{d.name} is inside another git repository ({out.strip()}); deploy that "
                       "folder instead")
        if code != 0:
            self._cmd("git", d, "init", "-b", "main")

    def _ignore_files(self, d: Path) -> None:
        for name, rules in ((".gitignore", IGNORE), (".vercelignore", IGNORE_VERCEL)):
            f = d / name
            text = f.read_text(encoding="utf-8", errors="replace") if f.exists() else ""
            have = {x.strip() for x in text.splitlines()}
            if name == ".vercelignore":
                # Vercel stops reading .gitignore once this file exists: repeat the project's
                # own rules here (its uploads and data folders would be uploaded otherwise).
                own = (d / ".gitignore").read_text(encoding="utf-8", errors="replace")
                rules = rules + [x.strip() for x in own.splitlines()
                                 if x.strip() and not x.startswith("#") and x.strip() not in rules]
            add = [r for r in rules if r not in have]
            # `vercel link` adds ".env*" at the end, which hides .env.example again.
            lines = [x.strip() for x in text.splitlines()]
            if ".env*" in lines and "!.env.example" in lines[:lines.index(".env*")] \
                    and "!.env.example" not in lines[lines.index(".env*"):]:
                add.append("!.env.example")
            if add:
                f.write_text((text.rstrip() + "\n\n" if text.strip() else "") +
                             "# kept out by Zoro: secrets, data, the original documents\n" +
                             "\n".join(add) + "\n", encoding="utf-8")

    def _make_ready(self, d: Path, state: dict) -> None:
        if (state.get("verified") and state.get("deploy_ready") == state["verified"] == fingerprint(d)):
            self.progress("Already checked and ready for Vercel — nothing changed since.")
            return
        self.cc.stage("Get it ready for Vercel")
        self.progress("Claude Code is getting the project ready for Vercel…")
        res = self.cc._claude(d, RULES + _READY, resume=state.get("build_session", ""))
        self.cost += res.get("cost", 0.0)
        if not res.get("ok"):
            raise Stop(f"Claude Code couldn't prepare the project: {res.get('error')}")
        state["build_session"] = res["session"]
        _plan(d)                                             # fail early if it's missing
        q = self.cc.quality_loop(d, state, focus="It is about to go live on Vercel: no lasting "
                                 "disk, no long-running server. vercel.json and .zoro/deploy.json "
                                 "must be right. A hosted database the user still has to add is "
                                 "not an issue if it is listed there under `user`.")
        self.cost += q["cost"]
        if not q["verified"]:
            left = "; ".join(_clip(i, 160) for i in q["issues"][:5])
            raise Stop(f"it didn't pass the check, so nothing was published: {q['why']}"
                       + (f". Still wrong: {left}" if left else ""))
        state["deploy_ready"] = state["verified"]

    # ------------------------------------------------------------------ GitHub
    def _commit(self, d: Path, message: str) -> None:
        self._cmd("git", d, "add", "-A")
        # Files that were tracked before they were ignored (a .env, a database).
        _, tracked = self._cmd("git", d, "ls-files", "-ci", "--exclude-standard", "-z")
        for f in [x for x in tracked.split("\0") if x]:
            self._cmd("git", d, "rm", "--cached", "-q", "--", f)
        _, files = self._cmd("git", d, "ls-files", "-z")
        leaks = []
        for f in [x for x in files.split("\0") if x]:
            p = d / f
            try:
                if p.stat().st_size < 2_000_000 and _SECRET.search(
                        p.read_text(encoding="utf-8", errors="ignore")):
                    leaks.append(f)
            except OSError:
                continue
        if leaks:
            raise Stop("a password or key is written in the code, so it was not uploaded. Files: "
                       + ", ".join(leaks[:8]) + ". Move it to an environment variable first")
        if self._cmd("git", d, "diff", "--cached", "--quiet", ok=False)[0] != 0:
            self._cmd("git", d, "commit", "-q", "-m", message)

    def _push(self, d: Path) -> None:
        # The account `gh` is signed in with — not whichever login Windows has remembered.
        self._cmd("git", d, "-c", "credential.helper=", "-c",
                  "credential.helper=!gh auth git-credential", "push", "-u", "origin", "HEAD",
                  timeout_s=600, what="pushing to GitHub")

    def _github(self, d: Path, login: str, state: dict) -> str:
        self._commit(d, "Deploy from Zoro")
        code, origin = self._cmd("git", d, "remote", "get-url", "origin", ok=False)
        if code == 0:
            self.progress("Pushing to the project's GitHub repository…")
            self._push(d)
            url = re.sub(r"\.git$", "", re.sub(r"//[^/@]+@", "//", origin.strip()))
            self.done.append(f"pushed to {url}")
            return url
        base = _slug(d.name)
        for name in [base] + [f"{base}-{i}" for i in range(2, 10)]:
            code, out = self._cmd("gh", d, "repo", "view", f"{login}/{name}", "--json", "name", ok=False)
            if code == 0:
                continue                                     # the user's own, unrelated repo
            if "could not resolve" not in out.lower() and "not found" not in out.lower():
                raise Stop(f"couldn't check GitHub for the name {name}: {_error(out)}")
            self.progress(f"Creating the private GitHub repository {login}/{name}…")
            self._cmd("gh", d, "repo", "create", f"{login}/{name}", "--private",
                      what="creating the GitHub repository")
            url = f"https://github.com/{login}/{name}"
            self.done.append(f"created the private repository {url}")
            self._cmd("git", d, "remote", "add", "origin", url + ".git")
            self._push(d)
            self.done.append("pushed the code")
            return url
        raise Stop(f"GitHub already has repositories named {base} to {base}-9")

    def _visibility(self, d: Path, repo: str) -> str:
        code, out = self._cmd("gh", d, "repo", "view", repo, "--json", "visibility",
                              "--jq", ".visibility", ok=False)
        return out.strip().lower() if code == 0 and out.strip() else "visibility unknown"

    # ------------------------------------------------------------------ Vercel
    def _vercel_project(self, d: Path) -> None:
        if (d / ".vercel" / "project.json").is_file():
            return                                           # this project's own, from before
        base = _slug(d.name)[:48]
        code, out = self._cmd("vercel", d, "project", "ls", "--all", "--json", timeout_s=240,
                              what="listing your Vercel projects")
        taken = _names(out)
        name = next((n for n in [base] + [f"{base}-{i}" for i in range(2, 30)] if n not in taken), "")
        if not name:
            raise Stop(f"Vercel already has many projects named {base}")
        self.progress(f"Creating the Vercel project {name}…")
        self._cmd("vercel", d, "project", "add", name, timeout_s=240,
                  what="creating the Vercel project")
        self.done.append(f"created the Vercel project {name}")
        self._cmd("vercel", d, "link", "--yes", "--project", name, timeout_s=240,
                  what="linking the Vercel project")
        self._ignore_files(d)                  # `link` may rewrite .gitignore

    def _env(self, d: Path, plan: dict) -> None:
        if not plan["generate"] and not plan["user"]:
            return
        _, out = self._cmd("vercel", d, "env", "ls", "--environment", "production", "--json",
                           timeout_s=240, what="reading the Vercel settings")
        have = _names(out, "key")
        for name in plan["generate"]:
            if name not in have:
                self.progress(f"Setting {name} on Vercel (a new random secret)…")
                self._cmd("vercel", d, "env", "add", name, "--environment", "production",
                          "--sensitive", "--yes", timeout_s=240, stdin=secrets.token_urlsafe(48),
                          what=f"setting {name}")
        missing = {k: v for k, v in plan["user"].items() if k not in have}
        if missing:
            raise Stop("Vercel needs values only the user has. In the project's page on vercel.com "
                       "→ Settings → Environment Variables (Production), add: "
                       + "; ".join(f"{k} ({v})" for k, v in missing.items())
                       + (". For the database, the Storage tab there can create one and fills in "
                          "DATABASE_URL itself" if "DATABASE_URL" in missing else "")
                       + ". Then say 'deploy the application' again — it continues from here")

    def _publish(self, d: Path) -> str:
        self.progress("Deploying to Vercel…")
        code, out = self._cmd("vercel", d, "deploy", "--prod", "--yes", timeout_s=1800, ok=False)
        if code != 0:
            kind = Broken if re.search(r"exited with|build failed|failed to compile|command \"",
                                       out, re.I) else Stop
            raise kind(f"the Vercel deployment failed: {_error(out)}")
        urls = list(dict.fromkeys(u.lower() for u in _URL.findall(out)))
        if not urls:
            raise Stop(f"Vercel gave no address: {_error(out)}")
        # The stable production address is the one visitors use; the per-deployment one can
        # sit behind Vercel's sign-in.
        code, more = self._cmd("vercel", d, "inspect", urls[0], ok=False, timeout_s=240)
        urls = list(dict.fromkeys(urls + [u.lower() for u in _URL.findall(more if code == 0 else "")]))
        self.done.append(f"deployed to {min(urls, key=len)}")
        codes = {u: self.http(u) for u in sorted(urls, key=len)[:6]}
        for u, c in codes.items():
            if 200 <= c < 400:
                return u
        u, c = next(iter(codes.items()))
        if c in (401, 403):
            raise Stop(f"it's uploaded ({u}) but Vercel's Deployment Protection hides it from "
                       "visitors. Turn it off in the project's Settings → Deployment Protection")
        raise (Broken if c else Stop)(
            f"it's uploaded, but {u} " + (f"answers with error {c}" if c else "doesn't answer"))

    def _repair(self, d: Path, state: dict, e: Exception) -> str:
        """The build or the page failed on Vercel: one fix, then one more try."""
        self.progress(f"Vercel reported a problem; Claude Code is fixing it… ({_clip(str(e), 120)})")
        state["verified"] = state["deploy_ready"] = ""        # changed since the full check
        fixed = self.cc.fix(d, state, [f"(deploying to Vercel) {e}"])
        self.cost += fixed.get("cost", 0.0)
        if not fixed.get("ok"):
            raise Stop(f"{e}. The fix didn't finish: {fixed.get('error')}")
        self._commit(d, "Fix the Vercel deployment")
        self._push(d)
        return self._publish(d)

    live = "not run"

    def _live_check(self, d: Path, state: dict, url: str) -> None:
        """Use the real site like a visitor; fix and redeploy once if something is broken."""
        for attempt in (1, 2):
            self.progress(f"Testing the live site {url}…")
            res = self.cc._claude(d, RULES + _LIVE.format(url=url), review=True, timeout_s=1800)
            self.cost += res.get("cost", 0.0)
            if not res.get("ok"):
                self.live = f"the page opens, but the full test didn't finish ({res.get('error')})"
                return
            issues, verdict = _issues(res["text"]), _verdict(res["text"])
            if verdict == "PASS" and not issues:
                self.live = "PASSED — the live site works"
                return
            found = "; ".join(_clip(i, 200) for i in issues[:6]) or "no clear verdict"
            self.live = f"PROBLEMS on the live site (tell the user): {found}"
            if attempt == 2 or not issues:
                return
            self.progress(f"Fixing {len(issues)} problem(s) found on the live site…")
            fixed = self.cc.fix(d, state, [f"(on the live Vercel site) {i}" for i in issues])
            self.cost += fixed.get("cost", 0.0)
            if not fixed.get("ok"):
                return
            state["verified"] = state["deploy_ready"] = ""    # changed since the full check
            try:
                self._commit(d, "Fix problems found on the live site")
                self._push(d)
                self._publish(d)
            except Stop as e:
                self.live += f". The fix is not live: {e}"
                return


_READY = """
NEXT TASK: make this project ready to run on Vercel. Do NOT deploy, create repositories or
push — that happens after you, automatically.
- Vercel has no lasting disk and no long-running server. If the app keeps data in a file
  (SQLite, JSON) or stores uploads on disk, change it to a hosted database (Postgres through
  DATABASE_URL) and storage that survives; keep it easy to run locally. Never leave data in a
  place where it silently disappears. An Express-style server must work as a Vercel Function.
- Create or update vercel.json at the project root so `vercel deploy` builds and serves the
  whole app. Set "framework" explicitly (e.g. "nextjs", "vite", or null for other).
- The database schema must be created safely on first use or during the build, and it must be
  clear how the first admin user is created: never a publicly known default password.
- Secrets only come from environment variables.
- Write .zoro/deploy.json, exactly this shape:
  {"generate": ["JWT_SECRET"], "user": {"DATABASE_URL": "Postgres connection string, e.g. from Neon"}}
  "generate": random secrets a script can make up. "user": values only the user can provide,
  each with what it is and where to get it; ONLY ones the site can't work without (document
  optional ones in README.md). Use [] and {} if there are none. Names only, never real values.
- Keep every existing feature working, update README.md, run the tests and the build.
End with a short summary of what you changed.
"""

_LIVE = """
YOUR JOB: test the LIVE site at {url} like a first-time visitor, against docs/ and SPEC.md.
Do NOT edit any file. Use HTTP requests (and a browser if available): the pages load with
their styles and scripts, the API answers, sign-in and the main flows work, errors are handled.
It is a real public site: create as little test data as possible and remove what you create,
no load tests, and only test this address. NEVER complete a first-run / "create the first
administrator" form: that account belongs to the user — seeing the form work is enough.
End with one line per problem that MUST be fixed:
ISSUE: <page or file> — <problem> — <fix>
and as the very last line `VERDICT: PASS` (you used it and it works) or `VERDICT: FAIL`.
"""


# ---------------------------------------------------------------------- helpers
def _plan(d: Path) -> dict:
    """Claude's .zoro/deploy.json, validated (names only), plus a usable vercel.json."""
    try:
        json.loads((d / "vercel.json").read_text(encoding="utf-8"))["framework"]
    except (OSError, ValueError, KeyError, TypeError):
        raise Stop("the project has no usable vercel.json (with a framework), so Vercel "
                   "couldn't serve it") from None
    try:
        raw = json.loads((d / ".zoro" / "deploy.json").read_text(encoding="utf-8"))
        gen, user = raw.get("generate") or [], raw.get("user") or {}
        gen = [str(x) for x in gen]
        user = {str(k): _clip(re.sub(r"\s+", " ", str(v)), 160) for k, v in user.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        raise Stop("Claude didn't record which settings the site needs (.zoro/deploy.json)") from None
    bad = [n for n in [*gen, *user] if not _ENV_NAME.match(n)]
    if bad:
        raise Stop(f"invalid setting names in .zoro/deploy.json: {', '.join(bad)[:120]}")
    return {"generate": gen, "user": user}


def _names(out: str, key: str = "name") -> set[str]:
    """Every `key` value in a command's JSON output (text around the JSON is ignored)."""
    start = min((i for i in (out.find("{"), out.find("[")) if i >= 0), default=-1)
    if start < 0:
        raise Stop("couldn't read Vercel's answer")
    dec = json.JSONDecoder()
    while 0 <= start < len(out):
        try:
            data, _ = dec.raw_decode(out[start:])
            if isinstance(data, (dict, list)):
                break
        except ValueError:
            pass
        nxt = [i for i in (out.find("{", start + 1), out.find("[", start + 1)) if i >= 0]
        start = min(nxt) if nxt else -1
    else:
        raise Stop("couldn't read Vercel's answer")
    found: set[str] = set()

    def walk(x) -> None:
        if isinstance(x, dict):
            if isinstance(x.get(key), str):
                found.add(x[key])
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(data)
    return found


def _error(out: str) -> str:
    """The useful end of a command's output, with anything secret-looking removed."""
    m = re.search(r'"message":\s*"([^"]{5,300})"', out or "")
    text = m.group(1) if m else " ".join((out or "").split())[-400:]
    return _SECRET.sub("[hidden]", re.sub(r"//[^/@\s]+@", "//", text)) or "no details"


def _status(url: str) -> int:
    """HTTP status as an anonymous visitor (0: no answer)."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (site check)"})
        with urllib.request.urlopen(req, timeout=40) as r:
            return 401 if "vercel.com/" in r.geturl() else r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (OSError, ValueError):
        return 0
