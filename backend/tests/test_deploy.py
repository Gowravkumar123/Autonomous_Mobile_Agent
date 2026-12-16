"""pc.deploy: only on the user's words; GitHub + Vercel in a fixed order; nothing leaks.
Fake git/gh/vercel/claude — no account is touched. Run: python tests/test_deploy.py"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "desktop"))

from app.agent import fastlane                                             # noqa: E402
from app.agent.deploy_intent import (build_args, build_job, deploy_intent,   # noqa: E402
                                     is_software_job)
from onepiece_desktop import claudecode as ccmod                           # noqa: E402
from onepiece_desktop.deploy import Deployer                               # noqa: E402

PASS = 0


def check(cond: bool, what: str) -> None:
    global PASS
    if not cond:
        raise SystemExit(f"FAIL {what}")
    PASS += 1
    print(f"  PASS {what}")


def intent() -> None:
    for t in ("Zoro deploy the application", "deploy it", "Build a todo app and then deploy it",
              "can you deploy the portal to vercel?", "Please put the website online",
              "Yes, deploy", "build it and deploy to vercel",
              "deploy the application\n\nThe user attached 1 file(s) from their phone."):
        check(deploy_intent(t) == "yes", f"asked: {t[:50]!r}")
    for t in ("build me a todo app", "Build it but don't deploy it", "don’t deploy yet",
              "fix the login page",
              "Build this.\n\nThe user attached 1 file(s) from their phone.\n\nDeploy to Vercel."):
        check(deploy_intent(t) == "no", f"not asked: {t[:50]!r}")
    for t in ("how does vercel work", "Build an app where managers create and deploy models",
              "Requirements: " + "users can log in. " * 40 + "Deploy on AWS."):
        check(deploy_intent(t) == "unclear", f"unclear -> asks first: {t[:50]!r}")
    for t, arg in (("Zoro deploy the application", "the application"), ("deploy", ""),
                   ("Zoro, please deploy the recruitment portal to Vercel.", "the recruitment portal"),
                   ("deploy it again", "it")):
        c = fastlane.parse(t)
        check(c is not None and (c.kind, c.arg) == ("deploy", arg), f"direct command: {t!r}")
    for t in ("build a todo app and deploy it", "deploy the backend on my server", "how do I deploy",
              "don't deploy"):
        c = fastlane.parse(t)
        check(c is None or c.kind != "deploy", f"not the direct command: {t!r}")
    for t in ("build me a todo app", "Zoro, create a recruitment management portal", "deploy the application"):
        check(is_software_job(t), f"runs on the PC: {t!r}")
    for t in ("make a call on the whatsapp app", "open the settings app", "create a poster",
              "make a note in the notes app"):
        check(not is_software_job(t), f"stays on the phone: {t!r}")


PORTFOLIO = (
    "Based on this resume, can you create my personal portfolio website with the new trending "
    "animation effects not a simple one research about the new gen websites and deploy in vercel"
    "\n\nThe user attached 1 file(s). For building or reviewing software, pass the saved paths to "
    "pc.claude in `files`.\n\nATTACHED FILE My Resume (1).pdf — saved at C:\\w\\inbox\\1-My Resume (1).pdf"
    "\nCONTENT:\nPython developer. Don't deploy on Fridays.")


def building() -> None:
    check(build_job(PORTFOLIO) == "personal portfolio website" and deploy_intent(PORTFOLIO) == "yes",
          "live: 'based on this resume create my portfolio website ... and deploy' = build + deploy")
    a = build_args(PORTFOLIO, "personal portfolio website")
    check(a["files"] == ["C:\\w\\inbox\\1-My Resume (1).pdf"] and "Python developer" in a["requirements"]
          and a["requirements"].startswith("Based on this resume") and a["new"], "words, text and file are passed on")
    up = "Build it as a project\n\nATTACHED FILE Spec.docx — pass `upload:AbCdEfGhIjKlMnOpQrSt` to pc.claude in files\nCONTENT:\nx"
    check(build_args(up, "")["files"] == ["upload:AbCdEfGhIjKlMnOpQrSt"] and build_args(up, "")["project"] == "Spec",
          "a file sent from the phone is passed on; the project is named after it")
    for t in ("build me a todo app", "Analyse the attached requirements and build the project.",
              "design a landing page for my bakery", "I want to build a snake game", "make me a chatbot"):
        check(build_job(t) is not None, f"build: {t!r}")
    for t in ("make the app faster", "create a project in Jira", "how do I build a website",
              "design a website banner", "create my website in wix", "make my website load faster",
              "open the app and create a note", "research new portfolio website trends"):
        check(build_job(t) is None, f"not a build: {t!r}")


class FakeCC:
    """ClaudeCode with scripted commands instead of real programs."""

    def __init__(self, world):
        self.w, self.cancelled = world, False
        from onepiece_desktop.claudecode import Track
        self.track, self.stages = Track(), []

    def stage(self, name, detail=""):
        if self.track.stage(name, detail):
            self.stages.append(name)

    def cancel(self):
        self.cancelled = True

    def sh(self, cmd, cwd, *, timeout_s=120, stdin="", env=None):
        self.w["calls"].append((" ".join(cmd), stdin))
        return self.w["sh"](cmd, Path(cwd), stdin)

    def _claude(self, d, prompt, *, review=False, resume="", timeout_s=0):
        self.w["claude"].append(prompt)
        if "test the LIVE site" in prompt:
            return {"ok": True, "text": self.w["live"].pop(0), "cost": 0.1, "session": "s"}
        (d / "vercel.json").write_text('{"framework": "nextjs"}')
        (d / ".zoro").mkdir(exist_ok=True)
        (d / ".zoro" / "deploy.json").write_text(json.dumps(self.w["plan"]))
        return {"ok": True, "text": "", "cost": 0.1, "session": "s", "minutes": 1}

    def quality_loop(self, d, state, *, focus="", fix=True):
        ok = self.w["quality"]
        state["verified"] = ccmod.fingerprint(d) if ok else ""
        return {"verified": ok, "issues": [] if ok else ["login broken"], "notes": [], "cost": 0.1,
                "why": "" if ok else "1 problem(s) left"}

    def fix(self, d, state, issues):
        self.w["fixes"].append(issues)
        (d / "app.js").write_text("fixed")
        return {"ok": True, "text": "", "cost": 0.1, "session": "s", "minutes": 1}


def world(**kw):
    ws = Path(tempfile.mkdtemp())
    d = ws / "projects" / "recruitment-management-portal"
    (d / ".zoro").mkdir(parents=True)
    (d / ".zoro" / "claude.json").write_text('{"build_session": "s"}')
    (d / "app.js").write_text("hello")
    (d / ".gitignore").write_text("# mine\nserver/uploads/\n")
    w = {"ws": ws, "d": d, "calls": [], "claude": [], "fixes": [], "quality": True, "vercel_in": True,
         "repos": set(), "projects": ["other"], "env": [], "origin": "", "deploys": ["ok"],
         "live": ["VERDICT: PASS"], "http": 200, "plan": {"generate": ["JWT_SECRET"], "user": {}}, **kw}

    def sh(cmd, cwd, stdin):
        tool, a = cmd[0], cmd[1:]
        s = " ".join(a)
        if tool == "git":
            if a[0] == "-c":
                return 0, "pushed"
            if s.startswith("rev-parse"):
                return (0, str(cwd)) if (cwd / ".git").exists() else (128, "not a repo")
            if a[0] == "init":
                (cwd / ".git").mkdir()
            if s == "ls-files -z":
                return 0, "\0".join(p.name for p in cwd.iterdir() if p.is_file())
            if s.startswith("diff --cached"):
                return 1, ""
            if s.startswith("remote get-url"):
                return (0, w["origin"]) if w["origin"] else (2, "no such remote")
            if s.startswith("remote add"):
                w["origin"] = a[3]
            return 0, ""
        if tool == "gh":
            if a[0] == "api":
                return 0, "me\n"
            if a[:2] == ["repo", "view"]:
                if "visibility" in s:
                    return 0, "PRIVATE\n"
                return (0, "{}") if a[2] in w["repos"] else (1, "Could not resolve to a Repository")
            return 0, ""
        if a[0] == "whoami":
            return (0, "me") if w["vercel_in"] else (1, "login_required")
        if a[:2] == ["project", "ls"]:
            return 0, "Fetching…\n" + json.dumps({"projects": [{"name": n} for n in w["projects"]]})
        if a[0] == "link":
            (cwd / ".vercel").mkdir()
            (cwd / ".vercel" / "project.json").write_text("{}")
            with (cwd / ".gitignore").open("a") as f:
                f.write(".env*\n")                          # as the real CLI does
        if a[:2] == ["env", "ls"]:
            return 0, json.dumps({"envs": [{"key": k} for k in w["env"]]})
        if a[:2] == ["env", "add"]:
            w["env"].append(a[2])
        if a[0] == "deploy":
            r = w["deploys"].pop(0)
            return (0, "https://portal-abc123.vercel.app") if r == "ok" else (1, r)
        if a[0] == "inspect":
            return 0, "Aliases https://portal.vercel.app"
        return 0, ""
    w["sh"] = sh
    return w


def deploy(w, project=""):
    t = {"git": ["git"], "gh": ["gh"], "vercel": ["vercel"]}
    http = w["http"] if callable(w["http"]) else (lambda _u: w["http"])
    w["cc"] = FakeCC(w)
    return Deployer(w["ws"], cc=w["cc"], http=http, tools=t).run({"project": project})


def ran(w, text):
    return [i for i, (c, _) in enumerate(w["calls"]) if text in c]


def flow() -> None:
    w = world()
    r = deploy(w, "the application")
    check(r["ok"] and r["text"].startswith("DEPLOYED. Live: https://portal.vercel.app")
          and "github.com/me/recruitment-management-portal (private)" in r["text"]
          and "PASSED" in r["text"], "deployed: live address, private repo, live check")
    check(w["cc"].stages == ["Check sign-ins", "Get it ready for Vercel", "Create the Vercel project", "Put the code on GitHub",
                             "Vercel settings", "Go live", "Test the live site", "Live"],
          "the deploy reports its stages in order")
    check(ran(w, "repo create")[0] < ran(w, "push -u origin")[0] < ran(w, "deploy --prod")[0],
          "order: create repo -> push -> deploy")
    check("--private" in w["calls"][ran(w, "repo create")[0]][0]
          and not ran(w, "--force"), "repo is private; never forced")
    secret = w["calls"][ran(w, "env add JWT_SECRET")[0]]
    check(len(secret[1]) > 40 and secret[1] not in secret[0] and secret[1] not in r["text"],
          "a generated secret goes in on stdin, never in a command line or the report")
    ig = (w["d"] / ".gitignore").read_text()
    check(all(x in ig.splitlines() for x in (".env", ".env.*", ".zoro/", "docs/*.docx", "node_modules/")),
          "secrets, data and the user's documents are kept out")
    check("server/uploads/" in (w["d"] / ".vercelignore").read_text().splitlines(),
          "the project's own ignore rules also apply to the Vercel upload")
    lines = (w["d"] / ".gitignore").read_text().split()
    check(lines[-1] == "!.env.example", ".env.example stays in the repo after `vercel link`")
    n = len(w["claude"])
    w["deploys"], w["live"] = ["ok"], ["VERDICT: PASS"]
    r = deploy(w, "recruitment portal")
    check(r["ok"] and len(ran(w, "repo create")) == 1 and len(ran(w, "project add")) == 1
          and len(w["claude"]) == n + 1, "deploy again: same repo and project, unchanged code not re-checked")

    w = world(vercel_in=False)
    r = deploy(w)
    check(not r["ok"] and "npx vercel login" in r["error"] and not w["claude"] and not ran(w, "repo create"),
          "not signed in to Vercel -> told how, nothing spent or uploaded")
    w = world(quality=False)
    r = deploy(w)
    check(not r["ok"] and "login broken" in r["error"] and not ran(w, "repo create")
          and not ran(w, "project add"), "fails the check -> nothing is published")
    w = world()
    (w["d"] / "config.js").write_text('const k = "gsk_' + "a1B2" * 8 + '"')
    r = deploy(w)
    check(not r["ok"] and "config.js" in r["error"] and "gsk_" not in r["error"]
          and not ran(w, "repo create") and not ran(w, "push -u"),
          "a key in the code -> not uploaded; the file is named, the key isn't")
    w = world(repos={"me/recruitment-management-portal"}, projects=["recruitment-management-portal"])
    r = deploy(w)
    check(r["ok"] and ran(w, "repo create me/recruitment-management-portal-2")
          and ran(w, "project add recruitment-management-portal-2"),
          "same names already exist -> new ones, the user's own are untouched")
    w = world(plan={"generate": [], "user": {"DATABASE_URL": "Postgres address"}})
    r = deploy(w)
    check(not r["ok"] and "DATABASE_URL" in r["error"] and "again" in r["error"]
          and not ran(w, "deploy --prod"), "database address missing -> says where to add it, stops")
    w["env"].append("DATABASE_URL")
    check(deploy(w)["ok"] and len(ran(w, "repo create")) == 1, "after adding it, 'deploy' continues")

    w = world(deploys=['Error: Command "npm run build" exited with 1', "ok"])
    r = deploy(w)
    check(r["ok"] and len(w["fixes"]) == 1 and len(ran(w, "push -u")) == 2,
          "the Vercel build fails -> fixed, pushed, deployed again")
    w = world(deploys=["Error: plan limit reached"])
    r = deploy(w)
    check(not r["ok"] and not w["fixes"] and "limit" in r["error"] and "Already done" in r["error"],
          "an account problem isn't 'fixed' in code; the report says what was done")
    w = world(http=401)
    r = deploy(w)
    check(not r["ok"] and "Deployment Protection" in r["error"], "hidden site -> not called deployed")
    w = world(deploys=["ok", "ok"], live=["ISSUE: /login — 500 — fix\nVERDICT: FAIL", "VERDICT: PASS"])
    r = deploy(w)
    check(r["ok"] and len(w["fixes"]) == 1 and "PASSED" in r["text"], "live problem -> fixed and redeployed")
    w = world(live=["ISSUE: /x — bad — fix\nVERDICT: FAIL"] * 2, deploys=["ok", "ok"])
    check("PROBLEMS on the live site" in deploy(w)["text"], "still broken live -> the report says so")
    w = world()
    r = deploy(w, "shopping site")
    check(not r["ok"] and "recruitment-management-portal" in r["error"], "unknown project -> lists them")


class Ctl:
    """The real gate in the controller's tool path, with the device faked."""

    @staticmethod
    async def run(prompt, approve="approved", result=None, kind="lane"):
        from app.agent.controller import AgentController
        from app.agent.state import Task
        c = AgentController.__new__(AgentController)
        called, states = [], []
        task = Task(prompt=prompt, owner="desktop-me", device_id="desktop-me", executor="desktop")

        async def tools(_t):
            return [{"name": "pc.deploy"}]

        async def call(_t, name, args):
            called.append((name, args))
            return result or {"ok": True, "text": "DEPLOYED. Live: x"}

        async def pause(*_a):
            states.append("asked")
            return approve, ""

        async def nothing(_t):
            return object()

        class Store:
            db = None

            def publish(self, *_a, **_k):
                return None

            def __getattr__(self, _n):
                return lambda *a, **k: None

        class Tools:
            def get(self, _n):
                return None
        c.tools, c.store, c.devices = Tools(), Store(), {}
        c._device_tools, c._call_device_tool, c._approval_pause = tools, call, pause
        c._select_executor = c._await_device = nothing
        c._emit = lambda _t: None
        if kind == "software":
            async def both(_t):
                return [{"name": "pc.claude"}, {"name": "pc.deploy"}]
            c._device_tools = both
            handled = await c._software_lane(task)
            return task, called, states, handled
        if kind == "lane":
            handled = await c._fast_lane(task)
            return task, called, states, handled
        from app.mobile.schema import ActionType, AgentAction
        act = AgentAction(type=ActionType.CALL_TOOL, tool="pc.deploy", args={})
        await c.run_tool(task, act, None)
        return task, called, states, None


async def gate() -> None:
    t, called, _, handled = await Ctl.run("Zoro deploy the application")
    check(handled and called == [("pc.deploy", {"project": "the application"})]
          and "DEPLOYED" in t.summary, "'deploy the application' runs it directly")
    t, called, _, handled = await Ctl.run("deploy", result={"ok": False, "error": "NOT DEPLOYED — sign in"})
    check(handled and t.state.value == "FAILED" and "sign in" in t.summary,
          "a failed deploy ends with the reason (no clicking through GitHub instead)")
    V, N = {"ok": True, "text": "VERIFIED — works"}, {"ok": True, "text": "NOT VERIFIED — broken"}
    t, called, _, handled = await Ctl.run(PORTFOLIO, result=V, kind="software")
    check(handled and [x[0] for x in called] == ["pc.claude", "pc.deploy"] and t.state.value == "COMPLETED",
          "portfolio request: builds, then deploys")
    t, called, _, _ = await Ctl.run(PORTFOLIO, result=N, kind="software")
    check([x[0] for x in called] == ["pc.claude"] and t.state.value == "FAILED",
          "a build that fails its check is never deployed")
    t, called, _, _ = await Ctl.run("build me a todo app", result=V, kind="software")
    check([x[0] for x in called] == ["pc.claude"], "build only -> not deployed")
    t, called, _, handled = await Ctl.run("build me a todo app", kind="software",
                                          result={"ok": True, "text": "VERIFIED\nNEEDS_INSTALL: x"})
    check(not handled and "ALREADY BUILT" in t.facts["build_result"] and len(called) == 1,
          "a sensitive install -> the agent asks the user, without rebuilding")
    for prompt, approve, runs, asks in (("build a todo app", "approved", 0, 0),
                                        ("build a todo app and deploy it", "approved", 1, 0),
                                        ("what would vercel cost me", "rejected", 0, 1),
                                        ("what would vercel cost me", "approved", 1, 1)):
        _, called, asked, _ = await Ctl.run(prompt, approve, kind="tool")
        check(len(called) == runs and len(asked) == asks,
              f"agent wants to deploy, user said {prompt!r}: runs={runs} asks={asks}")


if __name__ == "__main__":
    intent()
    building()
    flow()
    asyncio.run(gate())
    print(f"\nDEPLOY PASS  ({PASS} checks)")
