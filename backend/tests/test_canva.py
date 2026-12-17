"""Canva connector (desktop) + its server side — offline, simulated Canva.

    python -m tests.test_canva
"""
from __future__ import annotations

import os as _os
_os.environ.setdefault("DESKTOP_COMPUTER_USE", "false")   # classic agent; computer use has its own suite
import asyncio
import json
import os
import sys
import tempfile
import time
import urllib.parse as up
from pathlib import Path

os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["EMBEDDING_BACKEND"] = "hashing"
os.environ["GROQ_API_KEY"] = ""
os.environ["GEMINI_API_KEY"] = ""
os.environ["MCP_CONFIG_PATH"] = "does-not-exist.json"

ROOT = Path(__file__).resolve().parents[2]
sys.path.append(str(ROOT / "desktop"))

import httpx                                           # noqa: E402

from onepiece_desktop import canva as cv               # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    assert cond, f"FAIL: {label}"
    PASS += 1
    print(f"PASS {label}")


async def signin() -> None:
    seen: dict = {"token_calls": []}

    def canva(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/register":
            body = json.loads(req.content)
            seen["register"] = body
            return httpx.Response(201, json={"client_id": "cid123", **body})
        if req.url.path == "/token":
            form = dict(up.parse_qsl(req.content.decode()))
            seen["token_calls"].append(form)
            if form["grant_type"] == "authorization_code":
                ok = form["code"] == "code-xyz" and len(form.get("code_verifier", "")) >= 43
                return httpx.Response(200 if ok else 400, json={
                    "access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600})
            return httpx.Response(200, json={"access_token": "at-2", "expires_in": 3600})
        return httpx.Response(404)

    home = Path(tempfile.mkdtemp())

    async def browser_redirect(url: str):
        """The user's browser: signs in and Canva redirects to the local callback."""
        q = dict(up.parse_qsl(up.urlparse(url).query))
        seen["authorize"] = q
        await asyncio.sleep(0.1)
        async with httpx.AsyncClient() as c:
            r = await c.get(q["redirect_uri"], params={"code": "code-xyz", "state": q["state"]})
            seen["callback_page"] = r.text

    def open_browser(url: str):
        asyncio.get_running_loop().create_task(browser_redirect(url))

    con = cv.CanvaConnector(home, open_browser=open_browser,
                            transport=httpx.MockTransport(canva))
    check(not con.connected, "fresh install: Canva not connected")
    err = await con.connect(timeout_s=10)
    check(err == "" and con.connected, f"sign-in completes ({err!r})")
    a = seen["authorize"]
    check(a["code_challenge_method"] == "S256" and a["client_id"] == "cid123"
          and a["redirect_uri"].startswith("http://127.0.0.1:") and a["resource"] == cv.MCP_URL,
          "PKCE S256, registered public client, local callback, MCP resource")
    check(seen["register"]["token_endpoint_auth_method"] == "none",
          "dynamic registration as a public client (no secret anywhere)")
    for _ in range(30):                                   # the fake browser reads the page
        if "callback_page" in seen:
            break
        await asyncio.sleep(0.05)
    check("connected to Canva" in seen.get("callback_page", ""), "the browser tab says it worked")
    stored = json.loads((home / "canva.json").read_text())
    check(stored["refresh_token"] == "rt-1", "tokens stored on THIS PC (~/.onepiece/canva.json)")

    stored["expires_at"] = time.time() - 5
    (home / "canva.json").write_text(json.dumps(stored))
    tok = await con._token()
    check(tok == "at-2" and seen["token_calls"][-1]["grant_type"] == "refresh_token",
          "an expired token is refreshed silently")
    con.disconnect()
    check(not con.connected, "disconnect forgets the tokens")

    # Wrong state (CSRF) on the callback is ignored -> times out, nothing stored.
    con2 = cv.CanvaConnector(Path(tempfile.mkdtemp()), transport=httpx.MockTransport(canva),
                             open_browser=lambda url: asyncio.get_running_loop().create_task(
                                 _bad_state(url)))
    err = await con2.connect(timeout_s=2)
    check(err and not con2.connected, f"a callback with the wrong state is refused ({err!r})")


async def _bad_state(url: str):
    q = dict(up.parse_qsl(up.urlparse(url).query))
    async with httpx.AsyncClient() as c:
        await c.get(q["redirect_uri"], params={"code": "stolen", "state": "not-the-state"})


def parsing() -> None:
    job_done = {"job": {"status": "success", "design": {
        "id": "DAGxyz12345", "title": "Happy Married Life Roshan",
        "urls": {"edit_url": "https://www.canva.com/design/DAGxyz12345/edit",
                 "view_url": "https://www.canva.com/design/DAGxyz12345/view"}}}}
    d = cv._design(job_done)
    check(d and d["design_id"] == "DAGxyz12345" and d["edit_url"].endswith("/edit")
          and d["title"].startswith("Happy"), "a finished job yields the new design + edit link")
    check(cv._design({"job_id": "J123", "status": "in_progress"}) is None,
          "a running job is not mistaken for a design")


async def server_side() -> None:
    from app.agent.controller import AgentController
    from app.agent.memory import MemoryManager
    from app.agent.state import Task, TaskState
    from app.config import Settings
    from app.llm.router import LLMRouter
    from app.policy.engine import PolicyEngine
    from app.store import TaskStore
    from app.tools.registry import ToolRegistry
    from app.ws import DeviceRegistry

    class Desk:
        kind = "desktop"

        def __init__(self, tools=True):
            self.device_id, self.calls, self.acts, self.tools = "desktop-cv", [], [], tools

        async def request(self, type_, timeout=60.0, **data):
            if type_ == "tools":
                return {"tools": [{"name": "canva.make-design", "read_only": False,
                                   "input_schema": {"properties": {"brief": {"type": "string"}},
                                                    "required": ["brief"]}},
                                  {"name": "canva.edit-design", "read_only": False,
                                   "input_schema": {}}] if self.tools else []}
            if type_ == "tool":
                self.calls.append((data["name"], data["args"]))
                return {"ok": True, "text": "made", "structured": {
                    "design_id": "DAGxyz12345", "title": "Happy Married Life",
                    "edit_url": "https://www.canva.com/design/DAGxyz12345/edit"}}
            if type_ == "act":
                self.acts.append(data.get("action") or {})
                return {"ok": True}
            return {"screen": {"app_package": "desktop", "activity": "Open apps", "elements": []}}

        async def push(self, *a, **k): ...
        def on_message(self, m): ...
        def fail_all(self, e): ...

    async def make(tools=True):
        devices = DeviceRegistry()
        c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                            PolicyEngine(0), devices, TaskStore(), MemoryManager())
        reg = ToolRegistry({})
        await reg.start()
        c.tools = reg

        async def no_llm(*a, **k):
            raise AssertionError("no model call expected")
        c.llm.complete_json = c.llm.complete_json_fast = c.llm.complete_json_think = no_llm
        d = Desk(tools)
        devices.add(d)                                   # type: ignore[arg-type]
        return c, d

    c, d = await make()
    t = Task(prompt="Can you open Chrome and design a Canva template saying Happy Married Life, Roshan?",
             executor="desktop", device_id="desktop-cv", owner="desktop-cv")
    c.store.create(t)
    await asyncio.wait_for(c.run_task(t), 20)
    check(t.state == TaskState.COMPLETED and d.calls and d.calls[0][0] == "canva.make-design"
          and "Happy Married Life, Roshan" in d.calls[0][1]["brief"]
          and d.acts and d.acts[0]["text"].endswith("/DAGxyz12345/edit"),
          f"Canva design: make-design on the PC, then the new design opens ({t.summary[:80]})")

    c, d = await make()
    t2 = Task(prompt="x", executor="desktop", device_id="desktop-cv", owner="desktop-cv")
    r = await c._call_device_tool(t2, "canva.edit-design",
                                  {"transaction_id": "tx1", "finalize": "commit"})
    check(not r["ok"] and "ask them" in r["error"] and not d.calls,
          "saving edits to a design Zoro didn't create in this task is refused")
    await c._call_device_tool(t2, "canva.make-design", {"brief": "a card"})
    c._task_txn[t2.id]["tx2"] = "DAGxyz12345"
    r = await c._call_device_tool(t2, "canva.edit-design",
                                  {"transaction_id": "tx2", "finalize": "commit"})
    check(r["ok"], "...but allowed on the design it just made")

    c, d = await make(tools=False)
    planned: list[str] = []

    async def plan(task):
        planned.append(task.prompt)
        task.set_state(TaskState.FAILED, "stop (test)")
    c._plan_phase = plan
    t3 = Task(prompt="design a Canva poster for Diwali", executor="desktop",
              device_id="desktop-cv", owner="desktop-cv")
    c.store.create(t3)
    await asyncio.wait_for(c.run_task(t3), 20)
    check(planned == [] and not d.calls and t3.state == TaskState.WAITING_FOR_USER
          and "Connect Canva" in (t3.summary or ""),
          "Canva not connected on the PC -> says how to connect it (no blind browser run)")


async def main() -> None:
    parsing()
    await signin()
    await server_side()
    print(f"\nCANVA PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
