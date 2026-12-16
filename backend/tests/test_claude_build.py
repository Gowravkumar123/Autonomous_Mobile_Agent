"""pc.claude: requirements -> Claude Code build -> independent check -> fix -> check again.
A fake `claude` (prints the same stream-json the real CLI does) keeps this free and offline.
Run: python tests/test_claude_build.py"""
from __future__ import annotations

import json
import sys
import tempfile
import textwrap
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "desktop"))

from onepiece_desktop import claudecode as cc   # noqa: E402

PASS = 0


def check(cond: bool, what: str) -> None:
    global PASS
    if not cond:
        raise SystemExit(f"FAIL {what}")
    PASS += 1
    print(f"  PASS {what}")


FAKE = textwrap.dedent(r'''
    import json, sys, os, pathlib
    args = sys.argv[1:]
    prompt = sys.stdin.read()
    log = pathlib.Path(os.environ["FAKE_LOG"])
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"args": args, "prompt": prompt, "cwd": os.getcwd()}) + "\n")
    review = "strict CODE REVIEW" in prompt
    fixing = "A REVIEWER found" in prompt
    def out(ev): print(json.dumps(ev), flush=True)
    sid = "sess-review" if review else "sess-build"
    out({"type": "system", "subtype": "init", "session_id": sid})
    if not review:
        pathlib.Path("SPEC.md").write_text("spec", encoding="utf-8")
        out({"type": "assistant", "session_id": sid, "message": {"content": [
            {"type": "tool_use", "name": "Write", "input": {"file_path": os.path.join(os.getcwd(), "app.py")}},
            {"type": "tool_use", "name": "Bash", "input": {"command": "npm install"}}]}})
        text = ("Fixed the input check." if fixing else
                "Built the todo app. Run: python app.py\nNEEDS_INSTALL: winget install Python.Python.3.12 — no Python 3.12")
    else:
        # FAKE_REVIEWS: one entry per check — "pass", "fail" (2 issues), "silent" (no verdict),
        # "bad" (claims PASS but lists a problem). The last one repeats.
        plan = os.environ["FAKE_REVIEWS"].split(",")
        n = sum("strict CODE REVIEW" in json.loads(x)["prompt"]
                for x in log.read_text(encoding="utf-8").splitlines())
        kind = plan[min(n, len(plan)) - 1]
        text = {"pass": "R1: pass\nVERDICT: PASS", "silent": "Looks good.",
                "bad": "ISSUE: a.py — broken — fix\nVERDICT: PASS",
                "fail": "R1: fail\nISSUE: app.py — crashes on empty input — validate it\n"
                        "ISSUE: README.md — run steps missing — add them\nVERDICT: FAIL"}[kind]
    out({"type": "result", "subtype": "success", "is_error": False, "result": text,
         "session_id": sid, "total_cost_usd": 0.25 * (1 if review else 1 + sum(
             "strict CODE REVIEW" not in json.loads(x)["prompt"]
             for x in log.read_text(encoding="utf-8").splitlines()[:-1]))})   # cumulative, like the CLI
''')


def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    ws = tmp / "workspace"
    fake = tmp / "fake_claude.py"
    fake.write_text(FAKE, encoding="utf-8")
    log = tmp / "calls.jsonl"
    import os
    os.environ["FAKE_LOG"] = str(log)
    os.environ["FAKE_REVIEWS"] = "fail,pass"

    def calls():
        return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]

    # --- sensitive commands are blocked; normal work is allowed -------------------------
    dis = cc.DISALLOWED_TOOLS
    for cmd in ("npm install -g", "winget", "choco", "msiexec", "pip install", "git push"):
        check(f"Bash({cmd}:*)" in dis and f"PowerShell({cmd}:*)" in dis, f"sensitive '{cmd}' blocked")
    check(not any(x.startswith("Bash(npm install:") for x in dis),
          "project-local `npm install` stays allowed")

    # --- project folders ------------------------------------------------------------------
    check(cc.project_dir("Todo App!", ws) == ws / "projects" / "todo-app", "a name -> workspace/projects/<slug>")
    check(isinstance(cc.project_dir("C:\\Windows\\System32", ws), str), "a system folder is refused")
    check(isinstance(cc.project_dir(str(Path.home()), ws), str), "the home folder itself is refused")
    check(isinstance(cc.project_dir(str(Path.home() / "AppData" / "x"), ws), str), "AppData is refused")

    # --- attachments: text from PDF / Word / text ---------------------------------------------
    inbox = ws / "inbox"
    src = tmp / "req.docx"
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("word/document.xml",
                   '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                   '<w:body><w:p><w:r><w:t>Todo app</w:t></w:r></w:p><w:p><w:r><w:t>Users add tasks</w:t>'
                   '</w:r></w:p></w:body></w:document>')
    a = cc.attach(str(src), inbox)
    check(a["text"] == "Todo app\nUsers add tasks" and Path(a["path"]).parent == inbox,
          "a Word file is copied to the inbox and its text read")
    from pypdf import PdfWriter
    pdf = tmp / "blank.pdf"
    w = PdfWriter()
    w.add_blank_page(100, 100)
    with pdf.open("wb") as f:
        w.write(f)
    check(cc.attach(str(pdf), inbox).get("text") == "", "a PDF without text reads as '' (no crash)")
    (tmp / "r.md").write_text("# Spec\nlogin page", encoding="utf-8")
    check("login page" in cc.attach(str(tmp / "r.md"), inbox)["text"], "markdown text is read")
    check("error" in cc.attach(str(tmp / "missing.pdf"), inbox), "a missing file is an error")

    # --- build -> review -> fix ------------------------------------------------------------------
    notes = []
    tool = cc.ClaudeCode(ws, progress=notes.append, exe=[sys.executable, str(fake)], vscode="")
    r = tool.run({"action": "build", "project": "Todo App", "requirements": "A todo app. Users add tasks.",
                  "files": [a["path"]]})
    check(r["ok"], "build finished")
    proj = ws / "projects" / "todo-app"
    c = calls()
    check(len(c) == 4, "four Claude runs: build, check, fix, check again")
    b, rv, fx, rv2 = c
    check("acceptEdits" in b["args"] and "--resume" not in b["args"], "build: edits accepted, new session")
    check("REQUIREMENTS" in b["prompt"] and "SPEC.md" in b["prompt"] and "NEEDS_INSTALL" in b["prompt"],
          "build prompt: analyse -> SPEC.md, full requirements, the install rule")
    check((proj / "docs" / "REQUIREMENTS.md").read_text(encoding="utf-8").startswith("A todo app")
          and (proj / "docs" / a["name"]).exists(), "requirements + attached file saved in the project")
    dis_arg = rv["args"][rv["args"].index("--disallowedTools") + 1]
    check("Edit" in dis_arg.split(",") and "Write" in dis_arg.split(","), "review can't edit files")
    check("--resume" not in rv["args"] and "--resume" not in rv2["args"],
          "each check is a separate, fresh session")
    check("crashes on empty input" in rv2["prompt"], "the second check re-tests what was wrong")
    check(fx["args"][fx["args"].index("--resume") + 1] == "sess-build" and "crashes on empty input" in fx["prompt"],
          "fix resumes the build session with the review's issues")
    stages = [n for n in notes if n.startswith("Stage ")]
    check(stages == ["Stage 1 of 5: Understand the request", "Stage 2 of 5: Plan and build",
                     "Stage 3 of 5: Check it works",
                     "Stage 4 of 5: Fix what the check found (2 problem(s), round 1 of 3)",
                     "Stage 3 of 5: Check it works (again, after fix 1)", "Stage 5 of 5: Ready"],
          "the build reports each stage, in order, with fix rounds")
    snap = tool.track.snapshot()
    check(snap["at"] == 4 and snap["files"] == 1 and snap["commands"] == 2,
          "how far: files written and commands run are counted")
    check(all(Path(x["cwd"]) == proj for x in c), "every run works inside the project folder")
    check("NEEDS_INSTALL" in r["text"] and "winget install Python.Python.3.12" in r["text"],
          "sensitive install reported for the user's approval")
    check(r["text"].startswith("VERIFIED") and "Fixed the input check" in r["text"]
          and "$1.00" in r["text"] and "Nothing was published" in r["text"],
          "report: verdict first, fixes, cost, nothing published")
    check(notes and notes[0] == f"Claude Code works in {proj}",
          "the chat says WHERE Claude is working, before it starts")
    check(any(n.startswith("Claude: writing app.py") for n in notes)
          and any("npm install" in n for n in notes), "live progress lines for the app")

    # --- change resumes; review of a missing project is refused ------------------------------------
    os.environ["FAKE_REVIEWS"] = "pass"
    log.write_text("", encoding="utf-8")
    r = tool.run({"action": "change", "project": "todo app", "instructions": "add dark mode"})
    c = calls()
    check(r["ok"] and len(c) == 2 and c[0]["args"][c[0]["args"].index("--resume") + 1] == "sess-build"
          and "add dark mode" in c[0]["prompt"], "change continues the same Claude session")
    check("add dark mode" in c[1]["prompt"], "the checker knows about the later change")

    r = tool.run({"action": "build", "project": "Todo App", "requirements": "another", "new": True})
    check(r["ok"] and (ws / "projects" / "todo-app-2" / "SPEC.md").exists()
          and (proj / "docs" / "REQUIREMENTS.md").read_text(encoding="utf-8").startswith("A todo app"),
          "a new project never overwrites an existing one with the same name")

    # --- "verified" is only ever an explicit PASS without problems -------------------------
    def change(reviews):
        os.environ["FAKE_REVIEWS"] = reviews
        log.write_text("", encoding="utf-8")
        out = tool.run({"action": "change", "project": "todo app", "instructions": "x"})
        return out["text"], len(calls())
    text, n = change("fail")
    check(text.startswith("NOT VERIFIED") and "STILL WRONG" in text and n == 2 + 2 * cc.MAX_FIX_ROUNDS,
          "never passes -> stops after 3 fixes and says what is still wrong")
    text, n = change("silent")
    check(text.startswith("NOT VERIFIED") and n == 2, "no verdict is not a pass")
    check(cc._issues("ISSUE: (none that must be fixed)\nISSUE: None\nVERDICT: PASS") == []
          and cc._issues("ISSUE: none of the buttons work — x — y") != [],
          "'ISSUE: none' isn't a problem; a real one starting with 'none' is")
    text, n = change("bad,pass")
    check(text.startswith("VERIFIED") and n == 4, "PASS with an open problem is fixed and re-checked")
    for cmd in ("gh repo", "vercel", "npx vercel"):
        check(f"Bash({cmd}:*)" in dis, f"building can't publish: '{cmd}' blocked")
    os.environ["FAKE_REVIEWS"] = "pass"
    r = tool.run({"action": "review", "project": "never-built"})
    check(not r["ok"] and "build it first" in r["error"], "review of a missing project is refused")
    r = tool.run({"action": "build", "project": "x", "files": [str(tmp / "r.md")]})
    check(not r["ok"] and "attached" in r["error"], "only files attached to Zoro (its inbox) are used")
    check(not cc.ClaudeCode(ws, exe="").run({"action": "build", "project": "x"})["ok"],
          "no Claude Code installed -> a clear error")

    # --- a document sent from the phone (upload:<id>) is downloaded, then used ------------
    def fetch(fid, folder):
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / f"20261211-120000-Phone Spec.docx"
        f.write_bytes(b"spec from phone")
        got.append(fid)
        return f
    got = []
    t3 = cc.ClaudeCode(ws, exe=[sys.executable, str(fake)], vscode="", fetch=fetch)
    r = t3.run({"action": "build", "project": "phone app", "requirements": "x",
                "files": ["upload:AbCdEfGhIjKlMnOpQrSt"]})
    check(r["ok"] and got == ["AbCdEfGhIjKlMnOpQrSt"]
          and (ws / "projects" / "phone-app" / "docs" / "Phone Spec.docx").read_bytes() == b"spec from phone",
          "a file sent from the phone is downloaded and given to Claude")
    r = cc.ClaudeCode(ws, exe=[sys.executable, str(fake)], vscode="").run(
        {"action": "build", "project": "p2", "requirements": "x", "files": ["upload:AbCdEfGhIjKlMnOpQrSt"]})
    check(not r["ok"] and "phone" in r["error"], "no downloader -> a clear error")

    # --- VS Code opens at the START (so the user can watch) ------------------------------
    opened = []
    t2 = cc.ClaudeCode(ws, progress=lambda n: opened.append(("note", n)), exe=[sys.executable, str(fake)],
                       vscode="code")
    t2._open_vscode = lambda d: opened.append(("vscode", d)) or True
    t2.run({"action": "change", "project": "todo app", "instructions": "x"})
    first_claude = next(i for i, o in enumerate(opened) if o[0] == "note" and o[1].startswith("Claude:"))
    check(opened.index(("vscode", proj)) < first_claude, "VS Code opens before Claude starts working")

    # --- Zoro never asks for secrets in chat ----------------------------------------------
    from app.agent.controller import _ASKS_SECRET
    for q in ("Please provide your GitHub username/email and password to sign in.",
              "What's the OTP you received?", "Enter your UPI PIN", "Share your API key"):
        check(bool(_ASKS_SECRET.search(q)), f"secret question caught: {q[:40]}")
    for q in ("What's your delivery PIN code?", "Which city?", "Should I use React or Vue?"):
        check(not _ASKS_SECRET.search(q), f"normal question kept: {q}")

    print(f"\nCLAUDE BUILD PASS  ({PASS} checks)")


if __name__ == "__main__":
    main()
