"""
Zoro DESKTOP APP UI, end to end: the real Electron app (driven by Playwright like a
user: typing, clicking cards) + its real Python engine + a real local server running the
ReAct graph and policy gate (decisions scripted, no LLM) + the CineTest window
(minimized, background-only input).

Run:  python -m tests.test_desktop_ui        (Windows + desktop/app `npm install`)
"""
from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ["AUTH_SECRET"] = "test-secret-" + "u" * 40
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["EMBEDDING_BACKEND"] = "hashing"
os.environ["GROQ_API_KEY"] = ""
os.environ["GEMINI_API_KEY"] = ""
os.environ["MCP_CONFIG_PATH"] = "does-not-exist.json"
os.environ["MEMORY_LEARN"] = "false"
os.environ["BROWSER_ENABLED"] = "false"

ROOT = Path(__file__).resolve().parents[2]
APPDIR = ROOT / "desktop" / "app"

from app.agent.state import TaskState                     # noqa: E402
from app.mobile.schema import ActionType, AgentAction     # noqa: E402
from tests.test_desktop import TITLE, app_has_focus, el, start_app, stop_app  # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    assert cond, f"FAIL: {label}"
    PASS += 1
    print(f"PASS {label}")


def free_port() -> int:
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        return so.getsockname()[1]


async def main() -> None:
    import httpx
    import uvicorn
    from app.main import app

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                           lifespan="on", timeout_graceful_shutdown=5))
    srv = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    p = start_app()
    home = Path(tempfile.mkdtemp(prefix="zoro-ui-"))
    shots = Path(os.environ.get("ZORO_TEST_SHOTS") or tempfile.mkdtemp(prefix="zoro-shots-"))
    try:
        c = app.state.controller

        async def plan(task):
            task.goal, task.skill = task.prompt, "generic"
            task.plan = ["open the app", "pick seat", "stop before payment"]
            task.set_state(TaskState.PLANNING)
        c._plan_phase = plan

        async def decide(task, skill, screen, feedback=""):
            o = screen.model_dump()
            if screen.activity.startswith("Open apps"):
                return AgentAction(type=ActionType.OPEN_APP, text=TITLE,
                                   thought="Switch to the CineTest window.")
            if el(o, "resultLabel")["text"] == "No results":
                if not any(x.startswith("type") for x in task.history):
                    return AgentAction(type=ActionType.TYPE, ref=el(o, "searchBox")["ref"],
                                       text="Scene", thought="Search for Scene.")
                return AgentAction(type=ActionType.ENTER, thought="Submit the search.")
            if not el(o, "seatA1")["checked"]:
                return AgentAction(type=ActionType.TAP, ref=el(o, "seatA1")["ref"],
                                   thought="Pick seat A1.")
            return AgentAction(type=ActionType.TAP, ref=el(o, "payBtn")["ref"],
                               thought="Proceed to pay.")
        c._decide = decide

        adm = {"Authorization": f"Bearer {app.state.auth.issue_admin()}"}
        async with httpx.AsyncClient(base_url=base, timeout=20) as h:
            code = (await h.post("/v1/devices/pair/start", headers=adm)).json()["code"]

        env = {**os.environ, "ZORO_TEST_SERVER": base, "ZORO_TEST_CODE": code,
               "ZORO_TEST_SHOTS": str(shots), "ONEPIECE_HOME": str(home)}
        proc = await asyncio.create_subprocess_exec(
            "node", str(APPDIR / "tests" / "ui-test.js"), cwd=str(APPDIR), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        ui_pass = 0
        async for line in proc.stdout:
            text = line.decode(errors="replace").rstrip()
            if text.startswith(("PASS", "FAIL", "UI ")):
                print("  ui:", text)
                ui_pass += text.startswith("PASS")
        rc = await asyncio.wait_for(proc.wait(), 30)
        check(rc == 0, f"real Zoro app driven like a user: {ui_pass} UI checks passed")

        tasks = [t for t in app.state.store.all() if t.prompt.startswith("Pick seat A1")]
        check(tasks and tasks[0].state == TaskState.CANCELLED, "server: the task was cancelled")
        recs = c.approvals_for(tasks[0].id)
        check(recs and recs[-1].decision == "rejected" and recs[-1].risk_level >= 4,
              "server: the Level-4 approval was rejected from the app")
        check(not app_has_focus(), "the test app never took focus")
        print(f"    screenshots: {shots}")
    finally:
        stop_app(p)
        server.should_exit = True
        await srv
    print(f"\nDESKTOP UI PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
