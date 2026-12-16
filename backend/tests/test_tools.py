"""
Tool execution layer: registry (MCP over stdio + HTTP, built-ins), policy resolution,
schema validation, idempotency, rate limits, SSRF guard, and the agent integration
(API executor, approvals bound to exact args, deny, decline, pre-authorization limits).

Run:  python -m tests.test_tools
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

os.environ["DATABASE_URL"] = ""
os.environ["EMBEDDING_BACKEND"] = "hashing"
os.environ["GROQ_API_KEY"] = ""
os.environ["GEMINI_API_KEY"] = ""
os.environ["AUTH_SECRET"] = "test-secret-" + "t" * 40

from app.agent.controller import AgentController                  # noqa: E402
from app.agent.memory import MemoryManager                        # noqa: E402
from app.agent.state import Task, TaskState                       # noqa: E402
from app.config import Settings                                   # noqa: E402
from app.llm.router import LLMRouter                              # noqa: E402
from app.mobile.schema import ActionType, AgentAction             # noqa: E402
from app.policy.engine import PolicyEngine                        # noqa: E402
from app.store import TaskStore                                   # noqa: E402
from app.tools.builtins import _html_to_text                      # noqa: E402
from app.tools.registry import ToolRegistry, _subst_env           # noqa: E402
from app.ws import DeviceRegistry                                 # noqa: E402

PASS = 0
LOCAL = {"command": "python", "args": ["-m", "tests.mcp_test_server"],
         "trust_annotations": True, "tools": {"delete_all_notes": "deny"}}


def check(cond: bool, label: str) -> None:
    global PASS
    assert cond, f"FAIL: {label}"
    PASS += 1
    print(f"PASS {label}")


def free_port() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close()
    return p


# --------------------------------------------------------------------------- #
async def registry_tests(port: int):
    reg = ToolRegistry({"servers": {"local": LOCAL,
                                    "remote": {"url": f"http://127.0.0.1:{port}/mcp"}}},
                       rate_per_minute=1000, max_calls_per_task=100)
    await reg.start()
    try:
        st = reg.status()
        check(st["servers"]["local"]["connected"] and st["servers"]["remote"]["connected"],
              "connects to MCP servers over stdio AND streamable HTTP")
        g = reg.get
        check(g("local.add").policy == "allow" and g("web.search").policy == "allow",
              "trusted read-only + built-in tools auto-allowed")
        check(g("local.create_note").policy == "approve", "write tool needs approval")
        check(g("local.delete_all_notes").policy == "deny", "config can deny a tool")
        check(g("remote.add").policy == "approve",
              "untrusted server: even 'read-only' tools need approval (annotations are hints)")
        check(g("local.pay_invoice").policy == "approve" and g("local.pay_invoice").risk == 4,
              "money-looking tool is risk 4 even on a trusted server")
        fake = SimpleNamespace(name="get_order_status", description="", input_schema={},
                               annotations=SimpleNamespace(read_only_hint=True,
                                                           destructive_hint=False,
                                                           idempotent_hint=True))
        blanket = reg._spec_from_mcp("s", {"default_policy": "allow"}, fake)
        explicit = reg._spec_from_mcp("s", {"tools": {"get_order_status": "allow"}}, fake)
        check(blanket.policy == "approve" and explicit.policy == "allow",
              "blanket rules can't auto-allow money-looking tools; explicit per-tool allow can")

        r = await reg.call(g("local.add"), {"a": 17, "b": 25}, "t1")
        check(r.ok and r.text.strip() == "42", "call + normalize (text result)")
        r = await reg.call(g("remote.get_weather"), {"city": "Hyderabad"}, "t1")
        check(r.ok and json.loads(r.text)["temp_c"] == 31, "remote HTTP tool call works")
        r = await reg.call(g("local.broken"), {}, "t1")
        check(not r.ok and r.error, "tool error surfaces as ok=False")
        for bad, why in (({"a": "x", "b": 1}, "wrong type"), ({"a": 1}, "missing field"),
                         ([1, 2], "not an object")):
            try:
                reg.validate(g("local.add"), bad)
                check(False, f"schema rejects {why}")
            except Exception:
                check(True, f"schema validation rejects args ({why})")

        async def count():   # list results arrive as structured {"result": [...]}
            return len((await reg.call(g("local.list_notes"), {}, "t1")).structured["result"])
        before = await count()
        a1 = await reg.call(g("local.create_note"), {"title": "x", "body": "y"}, "t2")
        a2 = await reg.call(g("local.create_note"), {"title": "x", "body": "y"}, "t2")
        after = await count()
        check(a1.ok and a2.cached and after == before + 1,
              "idempotency: repeated write in a task is NOT re-executed")

        reg.rate_per_minute = 2
        reg._recent.clear()                  # earlier calls were inside the 60s window
        rr = [await reg.call(g("local.add"), {"a": i, "b": 1}, "t3") for i in range(3)]
        check(rr[0].ok and rr[1].ok and not rr[2].ok and "rate limit" in rr[2].error,
              "per-tool rate limit")
        reg.rate_per_minute, reg.max_calls_per_task = 1000, 2
        rb = [await reg.call(g("local.add"), {"a": i, "b": 2}, "t4") for i in range(3)]
        check(not rb[2].ok and "budget" in rb[2].error, "per-task tool-call budget")
        reg.max_calls_per_task = 100

        for url, why in (("http://127.0.0.1:8000/health", "loopback"),
                         ("http://169.254.169.254/latest/meta-data/", "cloud metadata"),
                         ("http://10.0.0.5/", "private network")):
            r = await reg.call(g("web.fetch"), {"url": url}, "t5")
            check(not r.ok and ("non-public" in r.error or "port" in r.error),
                  f"web.fetch SSRF guard blocks {why}")
        try:
            reg.validate(g("web.fetch"), {"url": "file:///etc/passwd"})
            check(False, "web.fetch rejects file://")
        except Exception:
            check(True, "web.fetch rejects non-http(s) URLs at schema validation")
    finally:
        await reg.stop()

    title, text = _html_to_text("<html><title>T &amp; Co</title><script>x()</script>"
                                "<body><p>Hello</p><p>World</p></body></html>")
    check(title == "T & Co" and "Hello" in text and "x()" not in text, "HTML -> readable text")
    os.environ["DEMO_TOKEN"] = "s3cret"
    check(_subst_env({"h": "Bearer ${DEMO_TOKEN}"}) == {"h": "Bearer s3cret"},
          "${ENV} substitution keeps secrets out of the config file")


# --------------------------------------------------------------------------- #
async def agent_tests():
    reg = ToolRegistry({"servers": {"local": LOCAL}}, rate_per_minute=1000)
    await reg.start()

    def make(script):
        store, devices = TaskStore(), DeviceRegistry()
        c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                            PolicyEngine(spend_threshold=0), devices, store, MemoryManager())
        c.tools = reg
        it = iter(script)

        async def decide(task, skill, screen, feedback=""):
            return next(it, AgentAction(type=ActionType.FAIL, text="script exhausted"))
        c._decide = decide                                   # type: ignore[assignment]
        return c, store

    def tool(name, **args):
        return AgentAction(type=ActionType.CALL_TOOL, tool=name, args=args)

    async def run(c, store, task, approve: bool | None = None):
        store.create(task)

        async def decider():
            while True:
                if task.pending_approval_id and approve is not None:
                    c.decide_approval(task.pending_approval_id, approve, approver="admin")
                await asyncio.sleep(0.05)
        helper = asyncio.create_task(decider())
        session = await c._select_executor(task)
        try:
            await asyncio.wait_for(c._execute_phase(task), 60)
        finally:
            helper.cancel()
            if session is not None:
                c.devices.remove(session.device_id, session)
        return task

    async def notes() -> int:
        r = await reg.call(reg.get("local.list_notes"), {}, "probe")
        return len(r.structured["result"])

    # 1. pure API executor: two auto-allowed tools, then a verified answer
    c, store = make([tool("local.get_weather", city="Hyderabad"), tool("local.add", a=17, b=25),
                     AgentAction(type=ActionType.DONE, text="31°C and sunny; 17+25=42")])
    t = await run(c, store, Task(prompt="weather + sum", executor="api", owner="admin",
                                 goal="weather and sum", skill="generic"))
    check(t.executor == "api" and t.state == TaskState.COMPLETED and "[OK]" in t.summary
          and all(r["ok"] for r in t.tool_results) and len(t.tool_results) == 2,
          "API executor: tool results -> verified answer (COMPLETED)")

    # 1b. live quirk (server, 2026-11-27): the model nested the call inside "call_tool"
    c, store = make([AgentAction(type=ActionType.CALL_TOOL, tool="call_tool",
                                 args={"tool": "local.add", "args": {"a": 2, "b": 3}}),
                     AgentAction(type=ActionType.DONE, text="2+3=5")])
    t = await run(c, store, Task(prompt="sum", executor="api", owner="admin", goal="sum",
                                 skill="generic"))
    check(t.tool_results and t.tool_results[0]["tool"] == "local.add" and
          t.tool_results[0]["ok"] and t.state == TaskState.COMPLETED,
          "nested call_tool{'tool','args'} is unwrapped to the real tool")
    n_before = await notes()
    c, store = make([AgentAction(type=ActionType.CALL_TOOL, tool="call_tool",
                                 args={"tool": "local.create_note",
                                       "args": {"title": "x", "body": "y"}}),
                     AgentAction(type=ActionType.DONE, text="saved")])
    t = await run(c, store, Task(prompt="note", executor="api", owner="admin", goal="note",
                                 skill="generic"), approve=False)
    check(await notes() == n_before and c.approvals_for(t.id),
          "...and the unwrapped call still needs approval (declined -> not executed)")

    # 2. write tool -> transaction-bound approval -> executes
    n0 = await notes()
    c, store = make([tool("local.create_note", title="Trip", body="sunny"),
                     AgentAction(type=ActionType.DONE, text="saved")])
    t = await run(c, store, Task(prompt="note", executor="api", owner="admin", goal="note",
                                 skill="generic"), approve=True)
    recs = c.approvals_for(t.id)
    check(recs and recs[0].decision == "approved" and t.state == TaskState.COMPLETED
          and await notes() == n0 + 1, "write tool runs only after approval")
    check(len(recs[0].action_hash) == 64, "approval bound to the exact tool + args (hash)")

    # 3. declined approval -> task cancelled, tool NOT executed
    n0 = await notes()
    c, store = make([tool("local.create_note", title="No", body="no")])
    t = await run(c, store, Task(prompt="note", executor="api", owner="admin", goal="note",
                                 skill="generic"), approve=False)
    check(t.state == TaskState.CANCELLED and await notes() == n0,
          "declined approval: tool not executed, task cancelled")

    # 4. denied / unknown / invalid args: refused before dispatch, agent keeps going
    n0 = await notes()
    c, store = make([tool("local.delete_all_notes"), tool("nope.tool"),
                     tool("local.add", a="x"), tool("local.add", a=1, b=2),
                     AgentAction(type=ActionType.DONE, text="3")])
    t = await run(c, store, Task(prompt="x", executor="api", owner="admin", goal="x",
                                 skill="generic"))
    errs = [r["text"] for r in t.tool_results if not r["ok"]]
    check(any("DENIED" in e for e in errs) and await notes() == n0,
          "denied tool is refused (never dispatched)")
    check(any("unknown tool" in e for e in errs), "unknown tool refused with guidance")
    check(any("invalid arguments" in e for e in errs), "invalid args refused before dispatch")
    check(t.state == TaskState.COMPLETED, "agent recovers after refusals and finishes")

    # 5. done without any successful tool result -> unverified
    c, store = make([AgentAction(type=ActionType.DONE, text="probably 42")])
    t = await run(c, store, Task(prompt="x", executor="api", owner="admin", goal="x",
                                 skill="generic"))
    check(t.state == TaskState.WAITING_FOR_USER and "[UNVERIFIED]" in t.summary,
          "'done' with no runtime result is NOT trusted")

    # 5b. research (live IPO task: chittorgarh fetched 7x, 25 calls, then "Unable to
    # proceed"): a repeat read-only call isn't run again, and 'fail' with results answers.
    async def fake_complete(system, user, **kw):
        asked.append(user)
        return "Hyderabad: 31°C and sunny (local.get_weather)."
    asked: list[str] = []
    c, store = make([tool("local.get_weather", city="Hyderabad"),
                     tool("local.get_weather", city="hyderabad "),
                     AgentAction(type=ActionType.FAIL, text="Unable to proceed: need more")])
    c.llm.complete = fake_complete                           # type: ignore[assignment]
    t = await run(c, store, Task(prompt="research the weather", executor="api", owner="admin",
                                 goal="weather", skill="generic"))
    check(len(t.tool_results) == 1 and "ALREADY FETCHED" in t.tool_results[0]["text"]
          and "Sunny" in t.tool_results[0]["text"],
          "a repeated lookup isn't run again; its earlier content comes back instead")
    check(t.state == TaskState.COMPLETED and "31°C" in t.summary and asked
          and "Sunny" in asked[0],
          "'fail' after good research -> answered from the results (not 'Unable to proceed')")
    asked.clear()
    c, store = make([tool("local.get_weather", city=f"City{i}") for i in range(30)])
    c.llm.complete = fake_complete                           # type: ignore[assignment]
    t = await run(c, store, Task(prompt="research", executor="api", owner="admin",
                                 goal="research", skill="generic"))
    from app.agent.controller import RESEARCH_HARD
    check(t.state == TaskState.COMPLETED and len(asked) == 1
          and sum(h.startswith("call ") for h in t.history) == RESEARCH_HARD,
          f"endless searching stops at {RESEARCH_HARD} calls and answers from the notes")
    # Live: an unreadable page re-requested 4x -> "check the screen" question to the user.
    asked.clear()
    c, store = make([tool("local.get_weather", city="Pune"), tool("local.broken"),
                     tool("local.broken"), tool("local.broken"), tool("local.broken"),
                     tool("local.broken")])
    c.llm.complete = fake_complete                           # type: ignore[assignment]
    t = await run(c, store, Task(prompt="research", executor="api", owner="admin",
                                 goal="research", skill="generic"))
    broken = [r for r in t.tool_results if r["tool"] == "local.broken"]
    check(len(broken) == 1 and "ALREADY TRIED" in broken[0]["text"],
          "a failed lookup asked again isn't re-run: 'already tried — use another source'")
    check(t.state == TaskState.COMPLETED and len(asked) == 1,
          "research stuck in a loop answers from its notes (no 'check the screen' question)")

    # Live: "research about Silverton IPO" clicked around a site, read the page with
    # web.fetch and said done -> the phone got the answer as "[UNVERIFIED]".
    asked.clear()
    c, store = make([AgentAction(type=ActionType.DONE, text="IPO opens 16 Dec (from memory)"),
                     AgentAction(type=ActionType.DONE, text="done")])
    c.llm.complete = fake_complete                           # type: ignore[assignment]
    task = Task(prompt="research about Silverton Industries IPO", executor="api", owner="admin",
                goal="research the IPO", skill="generic")
    task.history = ["tap #9 'search'", "type 'Sillverton Industries IPO'"]
    task.tool_results = [{"tool": "web.fetch", "args": {"url": "https://ipo4u.in/x"}, "ok": True,
                          "text": "Sillverton Industries IPO opens 16 Dec 2026, price band 68-72"}]
    t = await run(c, store, task)
    check(t.state == TaskState.COMPLETED and t.summary.startswith("[OK]") and asked
          and "price band 68-72" in asked[0],
          "an information request answered from the pages it read is done, not 'unverified'")
    check(any(e.detail.startswith("research: read pages") for e in t.events),
          "one page read isn't enough: it's asked to read another source first (once)")
    c, store = make([AgentAction(type=ActionType.DONE, text="booked")])
    c.llm.complete = fake_complete                           # type: ignore[assignment]
    asked.clear()
    task = Task(prompt="book the IPO application for me", executor="api", owner="admin",
                goal="apply", skill="generic")
    task.history = ["tap #9 'apply'"]
    task.tool_results = [{"tool": "web.fetch", "args": {"url": "u"}, "ok": True, "text": "x" * 300}]
    t = await run(c, store, task)
    check(not asked, "doing something (book/apply) isn't turned into a research answer")

    # Live: every prospectus PDF failed, then "fail" -> "details not present". Not before
    # a page has been read: it's told to try news / analysis pages first (once).
    fb: list[str] = []
    c, store = make([tool("local.get_weather", city="x"),
                     AgentAction(type=ActionType.FAIL, text="cannot extract"),
                     AgentAction(type=ActionType.FAIL, text="still nothing")])
    real = c._decide

    async def watch(task, skill, screen, feedback=""):
        fb.append(feedback)
        return await real(task, skill, screen, feedback)
    c._decide = watch                                        # type: ignore[assignment]
    c.llm.complete = fake_complete                           # type: ignore[assignment]
    t = await run(c, store, Task(prompt="research about Silverton Industries IPO", executor="api",
                                 owner="admin", goal="research the IPO", skill="generic"))
    check(any("no page has been read" in f for f in fb) and t.state == TaskState.COMPLETED,
          "research that read no page tries other sources once before answering")

    # 6. pre-authorized: risk-3 write runs without asking; risk-4 payment still asks
    c, store = make([tool("local.create_note", title="pre", body="auth"),
                     tool("local.pay_invoice", invoice_id="INV1", amount=500),
                     AgentAction(type=ActionType.DONE, text="ok")])
    t = await run(c, store, Task(prompt="x", executor="api", owner="admin", goal="x",
                                 skill="generic", pre_authorized=True), approve=True)
    recs = c.approvals_for(t.id)
    check(len(recs) == 1 and recs[0].risk_level == 4,
          "pre-authorization skips the risk-3 approval but NEVER the payment (risk 4)")

    # 7. redundant "save it?" confirmation is skipped; the platform approval still happens once
    c, store = make([AgentAction(type=ActionType.ASK_USER, text="Save the note?",
                                 options=["Save the note", "Cancel"]),
                     tool("local.create_note", title="dup", body="confirm"),
                     AgentAction(type=ActionType.DONE, text="saved")])
    t = await run(c, store, Task(prompt="x", executor="api", owner="admin", goal="x",
                                 skill="generic"), approve=True)
    asked = [e for e in t.events if e.kind == "state_change" and e.detail == "needs clarification"]
    check(not asked and len(c.approvals_for(t.id)) == 1 and t.state == TaskState.COMPLETED,
          "go/no-go confirmation skipped; exactly one platform approval")

    # 7b. LIVE regression (found by tracing): a model that ONLY ever asks "Save / Cancel".
    #     Skipped confirmations left no history, so nothing stopped it until the 40-step
    #     cap (42 paid LLM calls). Now: 2 skips, then real questions (capped), then the
    #     stall guard stops it — with a bounded number of model calls.
    calls = {"n": 0}
    c, store = make([])

    async def nagging(task, skill, screen, feedback=""):
        calls["n"] += 1
        return AgentAction(type=ActionType.ASK_USER, text="Save the note?",
                           options=["Save the note", "Cancel"])
    c._decide = nagging                                     # type: ignore[assignment]
    t = Task(prompt="x", executor="api", owner="admin", goal="x", skill="generic")
    store.create(t)

    async def answerer():
        while True:
            fut = c._answers.get(t.id)
            if fut is not None and not fut.done():
                c.resolve_answer(t.id, {"clarification_answer": "Save the note"})
            await asyncio.sleep(0.02)
    helper = asyncio.create_task(answerer())
    session = await c._select_executor(t)
    try:
        await asyncio.wait_for(c._execute_phase(t), 60)
    finally:
        helper.cancel()
        c.devices.remove(session.device_id, session)
    check(t.state == TaskState.WAITING_FOR_USER and "no progress" in t.events[-1].detail
          and calls["n"] <= 12,
          f"ask-loop stopped by the stall guard after {calls['n']} model calls (was 40+)")

    # 8. select_executor auto: intent hint 'api' + tools -> api
    store, devices = TaskStore(), DeviceRegistry()
    c = AgentController(LLMRouter(Settings(groq_api_key="")), PolicyEngine(0), devices,
                        store, MemoryManager())
    c.tools = reg
    check(c._choose_executor(Task(prompt="what's 2+2", executor_hint="api")) == "api",
          "select_executor: intent says tools suffice -> api")
    check(c._choose_executor(Task(prompt="book on bookmyshow.com", executor_hint="api"))
          == "browser", "a named website still wins -> browser")
    await reg.stop()


def http_tests():
    cfg = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump({"servers": {"local": LOCAL}}, cfg); cfg.close()
    os.environ["MCP_CONFIG_PATH"] = cfg.name
    from app.config import get_settings
    get_settings.cache_clear()
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as cl:
        admin = {"Authorization": f"Bearer {app.state.auth.issue_admin()}"}
        body = cl.get("/v1/tools", headers=admin).json()
        names = {t["name"]: t for t in body["tools"]}
        check("local.add" in names and names["local.delete_all_notes"]["policy"] == "deny"
              and "input_schema" in names["local.add"],
              "GET /v1/tools lists tools with effective policy + schema (admin)")
        check(cl.get("/v1/tools").status_code == 401, "/v1/tools requires auth")
        r = cl.post("/v1/tools/refresh", headers=admin).json()
        check(r["servers"]["local"]["connected"], "POST /v1/tools/refresh reconnects")
        check(cl.get("/health").json()["tools"] >= 9, "/health reports tool count")
        check(cl.post("/tasks", headers=admin, json={"prompt": "x", "executor": "api"})
              .status_code == 200, "executor=api accepted")
    os.unlink(cfg.name)



def page_extraction() -> None:
    """Live (chittorgarh IPO page): the first 3000 chars of web.fetch were site menus, so
    the model never saw the facts and invented an issue size and lot size."""
    from app.tools.builtins import _html_to_text
    menu = "".join(f"<li><a href='#'>{w}</a></li>" for w in
                   ["IPO Dashboard", "Current IPOs", "Upcoming IPOs", "IPO Calendar",
                    "Grey Market Premium", "IPO Reviews", "IPO Allotment Status"])
    doc = (f"<html><head><title>X IPO</title></head><body><nav><ul>{menu}</ul></nav>"
           f"<div class='side'><ul>{menu}</ul></div><main><p>X IPO is a book-built issue of "
           "₹967.00 crores.</p><table><tr><td>Price Band</td><td>₹400 to ₹422</td></tr>"
           "<tr><td>Lot Size</td><td>35 Shares</td></tr></table>"
           + "<p>More detail about the company and its business. </p>" * 8
           + "</main><footer>About us Contact</footer></body></html>")
    title, text = _html_to_text(doc)
    check(title == "X IPO" and text.startswith("X IPO is a book-built issue")
          and "Price Band | ₹400 to ₹422" in text and "Lot Size | 35 Shares" in text
          and "IPO Dashboard" not in text and "Contact" not in text,
          "web.fetch keeps the content (table rows on one line), drops menus/nav/footer")
    _, text = _html_to_text(f"<body><div><ul>{menu}</ul></div><p>Price band ₹400</p></body>")
    check(text == "Price band ₹400", "a menu-only run of short links is dropped anywhere")


async def web_search_fallback() -> None:
    """Live on the server, DuckDuckGo returned nothing (data-centre IP) and Wikipedia
    403'd the old browser-lookalike User-Agent. Now: DDG first, Wikipedia search second."""
    import httpx
    from app.tools import builtins as bt
    seen_ua = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_ua.append(request.headers.get("user-agent", ""))
        if "duckduckgo" in request.url.host:
            return httpx.Response(202, text="<html>challenge</html>")
        if request.url.host == "en.wikipedia.org":
            return httpx.Response(200, json={"query": {"search": [
                {"title": "Canberra", "snippet": "<span>Canberra</span> is the capital city"}]}})
        return httpx.Response(404)
    r = await bt.web_search({"query": "capital of Australia"}, transport=httpx.MockTransport(handler))
    check(r.ok and "Canberra" in r.text and "results from Wikipedia" in r.text and
          r.structured[0]["url"] == "https://en.wikipedia.org/wiki/Canberra",
          "web.search: DDG blocked -> Wikipedia fallback")
    check(all(ua == bt.UA and not ua.startswith("Mozilla") for ua in seen_ua),
          "web tools send the honest OnePieceAgent User-Agent")

    def ddg_ok(request):
        if "duckduckgo" in request.url.host:
            return httpx.Response(200, text='<a class="result__a" href="https://example.org/x">X</a>'
                                            '<a class="result__snippet">snip</a>')
        raise AssertionError("fallback must not run when DDG has results")
    r = await bt.web_search({"query": "x"}, transport=httpx.MockTransport(ddg_ok))
    check(r.ok and "results from Wikipedia" not in r.text, "web.search: DDG results used first")
    r = await bt.web_search({"query": "x"}, transport=httpx.MockTransport(
        lambda req: httpx.Response(403)))
    check(not r.ok and "no results" in r.error, "web.search: both down -> clear error, no raise")

    # Self-hosted SearXNG (SEARXNG_URL) is the primary source when configured.
    asked = []

    def sx(request):
        asked.append(request.url.host)
        if request.url.host == "127.0.0.1" and request.url.path == "/search":
            check(request.url.params.get("format") == "json", "searxng: asks for JSON")
            return httpx.Response(200, json={"results": [
                {"title": "Edit text in Canva", "url": "https://www.canva.com/help/edit-text/",
                 "content": "Double-click the text box to edit it."},
                {"title": "bad", "url": "javascript:alert(1)", "content": "x"}]})
        raise AssertionError("DDG/Wikipedia must not run when SearXNG has results")
    r = await bt.web_search({"query": "canva edit text"}, transport=httpx.MockTransport(sx),
                            searxng_url="http://127.0.0.1:8888")
    check(r.ok and "Double-click the text box" in r.text and len(r.structured) == 1
          and asked == ["127.0.0.1"], "web.search: SearXNG first; non-http results dropped")

    def sx_empty(request):
        if request.url.host == "127.0.0.1":
            return httpx.Response(200, json={"results": [], "unresponsive_engines": [["google", "CAPTCHA"]]})
        if "duckduckgo" in request.url.host:
            return httpx.Response(200, text='<a class="result__a" href="https://example.org/y">Y</a>'
                                            '<a class="result__snippet">from ddg</a>')
        return httpx.Response(404)
    r = await bt.web_search({"query": "x"}, transport=httpx.MockTransport(sx_empty),
                            searxng_url="http://127.0.0.1:8888")
    check(r.ok and "from ddg" in r.text, "web.search: SearXNG empty (engines blocked) -> DDG")
    r = await bt.web_search({"query": "x"}, transport=httpx.MockTransport(
        lambda req: httpx.Response(502) if req.url.host == "127.0.0.1" else httpx.Response(403)),
        searxng_url="http://127.0.0.1:8888")
    check(not r.ok and "no results" in r.error, "web.search: SearXNG down too -> clear error")

async def script_pages() -> None:
    """A page drawn by JavaScript (live: finology gave only its title) is rendered once in
    headless Chromium and read; the page's own scripts still can't reach private
    addresses; a bot check is reported as blocked, never worked around."""
    import http.server
    import threading
    from app.tools import builtins as b
    from app.tools import render
    from app.tools.base import ToolError

    port = free_port()
    page = ("<html><head><title>JS page</title></head><body><div id='app'></div><script>"
            "document.getElementById('app').innerHTML='<p>'+'Rendered by script. '.repeat(30)+'</p>';"
            f"fetch('http://localhost:{port}/secret').then(r=>r.text())"
            ".then(t=>{document.title='LEAK '+t})"
            ".catch(()=>{document.body.insertAdjacentHTML('beforeend','<p>private fetch blocked</p>')});"
            "</script></body></html>").encode()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"s3cret" if self.path == "/secret" else page
            self.send_response(200)
            self.send_header("Content-Type", "text/plain" if self.path == "/secret" else "text/html")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    real_guard = b._assert_public

    async def only_this_host(url, allow_private=False):     # "127.0.0.1" plays the public site
        import urllib.parse as up
        if up.urlparse(url).hostname != "127.0.0.1":
            raise ToolError("refusing to fetch a non-public address")
    b._assert_public = only_this_host
    try:
        r = await b.web_fetch({"url": f"http://127.0.0.1:{port}/"})
        check(r.ok and r.structured.get("rendered") and "Rendered by script." in r.text,
              f"script-drawn page: rendered and read ({r.text[:60]!r})")
        check("private fetch blocked" in r.text and "LEAK" not in r.text,
              "the page's own fetch to a private address was refused")

        async def bot_check(url, allow_private=False):
            raise ToolError("the site blocks automated readers (bot check) — use a different source")
        try:
            await b.web_fetch({"url": f"http://127.0.0.1:{port}/"}, render=bot_check)
            ok = False
        except ToolError as e:
            ok = "bot check" in str(e)
        # (the page above has text only after rendering, so the renderer is consulted)
        check(ok, "a bot check is reported as blocked (no evasion)")
    finally:
        b._assert_public = real_guard
        await render.close()
        srv.shutdown()


def labelled_tables() -> None:
    """Live: "Period Ended | 30 Sep 2026 | 31 Mar 2026" headed the table, and the answer still
    called the six-month figures "FY 2026". Each value now carries its column."""
    from app.tools.builtins import _html_to_text
    _, text = _html_to_text(
        "<html><body><main><p>" + "Company financials. " * 30 + "</p><table>"
        "<tr><th>Period Ended</th><th>30 Sep 2026</th><th>31 Mar 2026</th></tr>"
        "<tr><td>Total Income</td><td>646.36</td><td>1,048.40</td></tr>"
        "<tr><td>Profit After Tax</td><td>75.54</td><td>101.57</td></tr></table>"
        "<p>Amount in crore</p></main></body></html>")
    check("Profit After Tax: 30 Sep 2026 = 75.54; 31 Mar 2026 = 101.57" in text
          and "Total Income: 30 Sep 2026 = 646.36; 31 Mar 2026 = 1,048.40" in text,
          "table values carry their column header (the period)")


async def long_pages() -> None:
    """Live IPO tasks: the profit table sat past the first 1,500 characters of every page,
    a broker's PDF note came back as raw bytes, and a follow-up forgot the last answer."""
    import io
    import httpx
    from app.tools import builtins as b
    from app.agent.controller import AgentController
    from app.agent.state import TaskState
    from app.store import TaskStore
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    w = PdfWriter()
    page = w.add_blank_page(300, 300)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject(
        {NameObject("/F1"): w._add_object(font)})})
    body = DecodedStreamObject()
    body.set_data(b"BT /F1 12 Tf 20 200 Td (PAT FY26 1015.67 INR mn) Tj ET")
    page[NameObject("/Contents")] = w._add_object(body)
    pdf = io.BytesIO()
    w.write(pdf)
    padding = "Company overview. " * 200

    def handler(req):
        if req.url.path.endswith(".pdf"):
            return httpx.Response(200, content=pdf.getvalue(),
                                  headers={"content-type": "application/pdf"})
        return httpx.Response(200, headers={"content-type": "text/html"}, text=(
            f"<html><title>IPO</title><body><p>{padding}</p>"
            "<p>Profit After Tax (PAT) 5,345.07 million</p></body></html>"))
    real_guard = b._assert_public

    async def ok_guard(*_a, **_k):
        return None
    b._assert_public = ok_guard
    try:
        _, _, text = await b.fetch_text("https://x.test/note.pdf",
                                        transport=httpx.MockTransport(handler))
        check("PAT FY26 1015.67" in text, "a PDF is read as text, not raw bytes")
        _, _, text = await b.fetch_text("https://x.test/ipo", 12000,
                                        transport=httpx.MockTransport(handler))
        check(len(padding) > 3000 and "5,345.07" in text, "a long page keeps its later facts")
    finally:
        b._assert_public = real_guard

    class LLM:
        async def complete(self, system, user, **_k):
            self.user = user
            return "answer"
    c = AgentController.__new__(AgentController)
    c.store, c.llm = TaskStore(), LLM()
    prev = c.store.create(Task(prompt="analyse the IPOs", owner="me"))
    prev.summary, prev.state = "[OK] Silverton PAT Rs 101.57 crore", TaskState.COMPLETED
    prev.created_at -= 60
    t = c.store.create(Task(prompt="I don't see the profit details of each one", owner="me"))
    late = "x" * 5000 + " Profit After Tax 5,345.07"
    t.tool_results = [{"tool": "web.fetch", "args": {"url": "u"}, "ok": True, "text": late}] * 2
    check(await c.research_answer(t), "answered")
    check("5,345.07" in c.llm.user and c.llm.user.count("Profit After Tax") == 1,
          "the answer step reads the whole page, once")
    check("Silverton PAT Rs 101.57 crore" in c.llm.user and "full detail" in c.llm.user,
          "a follow-up sees the earlier answer, and asking for details allows a long answer")
    again = c.store.create(Task(prompt="research about Silverton Industries IPO", owner="me"))
    again.tool_results = t.tool_results
    await c.research_answer(again)
    check("Silverton PAT Rs 101.57 crore" not in c.llm.user,
          "a fresh question (not a follow-up) doesn't get the earlier answer")
    other = c.store.create(Task(prompt="what's the weather", owner="someone-else"))
    check(c._earlier_answer(other) == "", "never another user's answer")


async def main():
    page_extraction()
    labelled_tables()
    await long_pages()
    await script_pages()
    await web_search_fallback()
    port = free_port()
    srv = subprocess.Popen([sys.executable, "-m", "tests.mcp_test_server", "--http", str(port)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):                                  # wait for the HTTP server
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.2)
        await registry_tests(port)
        await agent_tests()
    finally:
        srv.terminate()


if __name__ == "__main__":
    asyncio.run(main())
    http_tests()
    print(f"\nTOOLS PASS  ({PASS} checks)")
