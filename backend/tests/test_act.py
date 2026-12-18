"""
Fixes from the live BookMyShow run on the phone (2026-11-26):
- scroll on a custom-drawn screen (no scrollable node) failed in a loop -> swipe fallback
- admin tokens minted on another machine were intermittently "not yet valid" -> leeway

Run:  python -m tests.test_act
"""
from __future__ import annotations

import asyncio
import os
import time

os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("GROQ_API_KEY", "")

import jwt                                                # noqa: E402

from app.agent.controller import AgentController          # noqa: E402
from app.agent.memory import MemoryManager                # noqa: E402
from app.agent.state import Task                          # noqa: E402
from app.auth.manager import ALG, ISSUER, AuthManager     # noqa: E402
from app.config import Settings                           # noqa: E402
from app.llm.router import LLMRouter                      # noqa: E402
from app.mobile.schema import ActionType, AgentAction     # noqa: E402
from app.policy.engine import PolicyEngine                # noqa: E402
from app.store import TaskStore                           # noqa: E402
from app.ws import DeviceRegistry                         # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    assert cond, f"FAIL: {label}"
    PASS += 1
    print(f"PASS {label}")


class SeatMapPhone:
    """Like the BMS seat map: no scrollable node, but gestures work."""
    kind = "phone"
    device_id = "p1"

    def __init__(self):
        self.sent: list[dict] = []

    async def request(self, type_, timeout=60.0, **data):
        a = data.get("action") or {}
        self.sent.append(a)
        if a.get("type") == "scroll":
            return {"ok": False, "error": "failed"}
        return {"ok": True}

    async def push(self, *a, **k): ...
    def on_message(self, m): ...
    def fail_all(self, e): ...


async def scroll_fallback() -> None:
    c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                        PolicyEngine(0), DeviceRegistry(), TaskStore(), MemoryManager())
    phone, task = SeatMapPhone(), Task(prompt="x")
    await c._act(phone, AgentAction(type=ActionType.SCROLL, direction="down"), task)
    check([a.get("type") for a in phone.sent] == ["scroll", "swipe"] and
          phone.sent[1]["direction"] == "up",
          "failed scroll down -> swipe with the finger moving UP (content scrolls down)")
    check(not any("REFUSED" in h for h in task.history),
          "the model isn't told it failed when the swipe worked")
    phone.sent.clear()
    await c._act(phone, AgentAction(type=ActionType.SCROLL, direction="up"), task)
    check(phone.sent[1]["direction"] == "down", "scroll up -> swipe down")


def jwt_leeway() -> None:
    secret = "s" * 48
    auth = AuthManager(secret)
    now = int(time.time())
    future = jwt.encode({"iss": ISSUER, "sub": "admin", "scope": "admin", "jti": "j1",
                         "iat": now + 5, "nbf": now + 5, "exp": now + 3600}, secret, algorithm=ALG)
    check(auth.verify(future).is_admin, "token minted on a clock 5 s ahead is accepted")
    far = jwt.encode({"iss": ISSUER, "sub": "admin", "scope": "admin", "jti": "j2",
                      "iat": now + 600, "nbf": now + 600, "exp": now + 3600}, secret, algorithm=ALG)
    try:
        auth.verify(far)
        ok = False
    except Exception:
        ok = True
    check(ok, "...but one 10 minutes in the future is still rejected")


class BmsListPhone:
    """BookMyShow's Now Showing list (the live movies check, 2026-11-26)."""
    kind = "phone"
    device_id = "p2"

    async def request(self, type_, timeout=60.0, **data):
        if type_ == "observe":
            els = [{"ref": i, "role": "TextView", "text": t} for i, t in enumerate(
                ["Now Showing", "Gunmaaster G9", "Bhogi", "ENE Repeat", "Ramayana"])]
            return {"screen": {"app_package": "com.bt.bms", "activity": "list", "elements": els}}
        return {"ok": True}

    async def push(self, *a, **k): ...
    def on_message(self, m): ...
    def fail_all(self, e): ...


async def answer_in_summary() -> None:
    from app.agent.state import TaskState
    devices = DeviceRegistry()
    c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                        PolicyEngine(0), devices, TaskStore(), MemoryManager())
    devices.add(BmsListPhone())                         # type: ignore[arg-type]
    answer = "Now showing in Hyderabad: Gunmaaster G9, Bhogi, ENE Repeat, Ramayana."

    async def decide(task, skill, screen, feedback=""):
        return AgentAction(type=ActionType.DONE, text=answer, thought="list visible")
    c._decide = decide
    task = Task(prompt="which movies are showing in Hyderabad today?", device_id="p2",
                executor="mobile", goal="List movies showing in Hyderabad today",
                skill="generic", plan=["open BookMyShow", "read the list"])
    c.store.create(task)
    await asyncio.wait_for(c._execute_phase(task), 30)
    check(answer in task.summary and task.summary.startswith(("[OK] ", "[UNVERIFIED] ")),
          f"the agent's answer is the task result, honestly labelled ({task.state.value})")
    check(task.state in (TaskState.COMPLETED, TaskState.WAITING_FOR_USER),
          "read-only answer ends the task (no further steps)")

    # Second live run: the model put the list in `thought` and left `text` empty.
    async def decide_thought(task, skill, screen, feedback=""):
        return AgentAction(type=ActionType.DONE, text=None,
                           thought="The Now Showing screen lists: Gunmaaster G9, Bhogi.")
    c._decide = decide_thought
    t2 = Task(prompt="which movies?", device_id="p2", executor="mobile", goal="List movies",
              skill="generic", plan=["read"])
    c.store.create(t2)
    await asyncio.wait_for(c._execute_phase(t2), 30)
    check("Gunmaaster G9, Bhogi" in t2.summary,
          "answer left in `thought` (text empty) still becomes the result")


class FrozenScreen:
    """Live Canva run: actions 'succeed' but the screen never changes."""
    kind = "desktop"
    device_id = "desktop-frozen"

    def __init__(self):
        self.pushes = []

    async def request(self, type_, timeout=60.0, **data):
        if type_ == "observe":
            return {"screen": {"app_package": "chrome.exe", "activity": "Canva editor",
                               "elements": [{"ref": 0, "role": "Button", "text": "Back",
                                             "clickable": True}]}}
        return {"ok": True}

    async def push(self, type_, **data):
        self.pushes.append((type_, data))

    def on_message(self, m): ...
    def fail_all(self, e): ...


class TextBoxScreen(FrozenScreen):
    async def request(self, type_, timeout=60.0, **data):
        if type_ == "observe":
            return {"screen": {"app_package": "chrome.exe", "activity": "Canva editor",
                               "elements": [{"ref": 0, "role": "Button",
                                             "text": "Add a text box", "clickable": True},
                                            {"ref": 1, "role": "Text", "text": "Your design"}]}}
        return {"ok": True}


async def history_names_elements_and_outcomes() -> None:
    """Live: history was bare 'tap #42' (refs renumber every screen) and the model re-clicked
    'Add a text box' 6x. History must name the element and say when nothing changed."""
    from app.llm.prompts import build_action_user
    devices = DeviceRegistry()
    c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                        PolicyEngine(0), devices, TaskStore(), MemoryManager())
    dev = TextBoxScreen()
    dev.device_id = "desktop-tb"
    devices.add(dev)                                   # type: ignore[arg-type]
    prompts: list[str] = []

    async def decide(task, skill, screen, feedback=""):
        prompts.append(build_action_user(task.goal, task.facts, "", task.history, screen,
                                         executor="desktop"))
        if len(prompts) <= 2:
            return AgentAction(type=ActionType.TAP, ref=0, thought="add a box")
        return AgentAction(type=ActionType.DONE, text="done", thought="done")
    c._decide = decide
    task = Task(prompt="card", device_id="desktop-tb", executor="desktop", goal="card",
                skill="generic", plan=["add text"])
    c.store.create(task)
    await asyncio.wait_for(c._execute_phase(task), 60)
    first = task.history[0] if task.history else ""
    check("'Add a text box'" in first, f"history names the element ({first!r})")
    check("no visible change" in first, "...and records that the click changed nothing")
    check(len(prompts) >= 2 and "Add a text box'" in prompts[1].split("RECENT ACTIONS:")[1],
          "...which the model sees in RECENT ACTIONS next step")


async def replans_after_two_misses() -> None:
    """Strategist in the real loop: two no-effect actions -> the rest of the plan is
    rewritten, and the next decision sees the revised plan."""
    from app.agent import strategist
    devices = DeviceRegistry()
    c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                        PolicyEngine(0), devices, TaskStore(), MemoryManager())
    dev = TextBoxScreen()
    dev.device_id = "desktop-rp"
    devices.add(dev)                                   # type: ignore[arg-type]

    async def fake_fast(system, user, **kw):
        if system is strategist.REPLAN_SYSTEM:
            return {"steps": ["Search templates instead", "Open a template"], "why": "menu dead end"}
        raise RuntimeError("no LLM in tests")
    c.llm.complete_json_fast = c.llm.complete_json_think = fake_fast
    real_web = strategist._web_notes

    async def no_web(q):
        return ""
    strategist._web_notes = no_web                     # tests stay offline
    seen: list[str] = []

    async def decide(task, skill, screen, feedback=""):
        seen.append(strategist.plan_view(task) + "||" + feedback)
        if len(seen) <= 2:
            return AgentAction(type=ActionType.TAP, ref=0, thought="add box", plan_step=2)
        return AgentAction(type=ActionType.DONE, text="ok", thought="done")
    c._decide = decide
    task = Task(prompt="card", device_id="desktop-rp", executor="desktop", goal="card",
                skill="generic", plan=["Open Canva", "Use the Create menu", "Type text"])
    c.store.create(task)
    try:
        await asyncio.wait_for(c._execute_phase(task), 60)
    finally:
        strategist._web_notes = real_web
    check(task.replans == 1 and task.plan[:2] == ["Open Canva", "Search templates instead"],
          f"two no-effect actions -> plan rewritten from the current step ({task.plan})")
    check(any("Search templates instead" in s and "PLAN REVISED" in s for s in seen[2:]),
          "...and the next decision sees the revised plan")


class CountingTextBox(TextBoxScreen):
    def __init__(self):
        super().__init__()
        self.acts: list[str] = []

    async def request(self, type_, timeout=60.0, **data):
        if type_ == "act":
            self.acts.append((data.get("action") or {}).get("type", ""))
        return await super().request(type_, timeout, **data)


async def dead_end_is_blocked() -> None:
    """Live (Canva): the same double-tap ran 20 times on different element numbers. After
    two failures it is a dead end: not run again, the model is told to change METHOD, and
    repeated attempts trigger a replan with research on the obstacle."""
    from app.agent import strategist
    devices = DeviceRegistry()
    c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                        PolicyEngine(0), devices, TaskStore(), MemoryManager())
    dev = CountingTextBox()
    dev.device_id = "desktop-de"
    devices.add(dev)                                   # type: ignore[arg-type]
    calls: list[str] = []

    async def fake_fast(system, user, **kw):
        if system is strategist.QUERY_SYSTEM:
            calls.append("query")
            return {"queries": ["canva edit text"]}
        if system is strategist.REPLAN_SYSTEM:
            calls.append("replan")
            return {"steps": ["Select the text, press Enter, then type"], "why": "keyboard"}
        raise RuntimeError("no LLM in tests")
    c.llm.complete_json_fast = c.llm.complete_json_think = fake_fast
    real_web = strategist._web_notes
    searched: list[str] = []

    async def web(q):
        searched.append(q)
        return "Click the text once and press Enter to edit it."
    strategist._web_notes = web
    feedbacks: list[str] = []

    async def decide(task, skill, screen, feedback=""):
        feedbacks.append(feedback)
        if len(feedbacks) <= 5:                        # stubborn: keeps double-tapping
            return AgentAction(type=ActionType.DOUBLE_TAP, ref=0, thought="edit it")
        return AgentAction(type=ActionType.DONE, text="ok", thought="done")
    c._decide = decide
    task = Task(prompt="card", device_id="desktop-de", executor="desktop", goal="card",
                skill="generic", plan=["Open a template", "Edit the heading"])
    c.store.create(task)
    try:
        await asyncio.wait_for(c._execute_phase(task), 60)
    finally:
        strategist._web_notes = real_web
    check(dev.acts.count("double_tap") == 2,
          f"a dead end runs only twice ({dev.acts.count('double_tap')} double-taps reached the PC)")
    check(task.dead_ends == ["double-tap 'add a text box'"], f"...recorded ({task.dead_ends})")
    check(any("BLOCKED" in f and "DIFFERENT METHOD" in f for f in feedbacks),
          "...and the model is told it was blocked and must change method")
    check(searched and calls.count("replan") >= 2,
          f"...stuck -> obstacle research + replans ({calls}, searched {searched})")


def own_items_and_untyped_text() -> None:
    """Live (Canva): a search listed the user's OLD designs next to templates; the agent
    opened an old 'Happy Birthday Shivani' design, typed nothing, and reported success."""
    from app.agent.graph import _untyped_quotes, _users_own_item
    from app.mobile.schema import ScreenObservation, UiElement
    screen = ScreenObservation(app_package="chrome.exe", activity="Search birthday cards", elements=[
        UiElement(ref=0, role="Hyperlink", text="Blue Gold Elegant Floral Birthday Greeting Card"),
        UiElement(ref=1, role="Button", text="Rename item, Blue Gold Elegant Floral Birthday Greeting Card"),
        UiElement(ref=2, role="Hyperlink", text="Pink Floral Birthday Card")])
    tap = lambda r: AgentAction(type=ActionType.TAP, ref=r, thought="open")
    check(_users_own_item(tap(0), screen).startswith("Blue Gold"),
          "an item with a 'Rename item' control is recognised as the user's own design")
    check(_users_own_item(tap(2), screen) == "", "...a template (no rename control) is not")
    t = Task(prompt="card saying happy birthday shivani",
             goal='Create a greeting card in Canva saying "Happy Birthday Shivani"')
    t.history = ["tap #55 'Blue Gold Elegant Floral Birthday Greeting Card'",
                 "double-tap #69 'Happy Birthday Shivani'"]
    check(_untyped_quotes(t) == ["Happy Birthday Shivani"],
          "requested text that was never typed is detected (only seen on screen)")
    t.history.append("type 'Happy Birthday Shivani' into #None")
    check(_untyped_quotes(t) == [], "...and not once it was typed")


async def mid_task_instruction() -> None:
    """Live: "I said happy birthday Roshini" mid-task was ignored. Now the very next step
    sees it first (it outranks the plan) and the remaining plan is rewritten around it."""
    from app.agent import strategist
    devices = DeviceRegistry()
    c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                        PolicyEngine(0), devices, TaskStore(), MemoryManager())
    dev = TextBoxScreen()
    dev.device_id = "desktop-mt"
    devices.add(dev)                                   # type: ignore[arg-type]
    replans: list[str] = []

    async def fake(system, user, **kw):
        if system is strategist.QUERY_SYSTEM:
            return {"queries": ["x"]}
        if system is strategist.REPLAN_SYSTEM:
            replans.append(user)
            return {"steps": ["Type 'Happy Birthday Roshini' into the heading"], "why": "user"}
        raise RuntimeError("no LLM")
    c.llm.complete_json_fast = c.llm.complete_json_think = fake
    real_web = strategist._web_notes

    async def no_web(q):
        return ""
    strategist._web_notes = no_web
    seen: list[str] = []

    async def decide(task, skill, screen, feedback=""):
        seen.append(feedback)
        if len(seen) == 1:
            c.guide(task.id, "I said happy birthday Roshini")
            return AgentAction(type=ActionType.WAIT, seconds=0.1, thought="wait")
        return AgentAction(type=ActionType.DONE, text="ok", thought="done")
    c._decide = decide
    task = Task(prompt="card", device_id="desktop-mt", executor="desktop", goal="card",
                skill="generic", plan=["Open a template", "Edit the heading"])
    task.replans = strategist.MAX_REPLANS              # the agent's own budget is spent...
    c.store.create(task)
    try:
        await asyncio.wait_for(c._execute_phase(task), 60)
    finally:
        strategist._web_notes = real_web
    check(len(seen) >= 2 and "THE USER JUST SAID" in seen[1] and "Roshini" in seen[1],
          "a mid-task instruction reaches the very next step first")
    check(replans and "Roshini" in replans[0]
          and any("Roshini" in st for st in task.plan),
          "...and the plan is rewritten around it, even with the agent's replan budget spent")
    check(any(h.startswith("the user said mid-task") for h in task.history),
          "...and it stays in the history the model reads")


class CalcPhone(BmsListPhone):
    device_id = "calc"

    async def request(self, type_, timeout=60.0, **data):
        if type_ == "observe":
            els = [{"ref": 7, "role": "Text", "text": "Display is 96"},
                   {"ref": 49, "role": "Button", "text": "One"},
                   {"ref": 45, "role": "Button", "text": "Equals"}]
            return {"screen": {"app_package": "calculatorapp.exe", "activity": "Calculator",
                               "elements": els}}
        return {"ok": True}


async def done_verified_on_screen() -> None:
    """Live (Groq): Calculator showed 'Display is 96' but the task ended '[UNVERIFIED] ...
    please confirm' — a generic skill has no success markers. The strict screen check
    (proof quoted from the screen) now settles it."""
    from app.agent.state import TaskState
    for reply, want, label in (
            ({"done": True, "evidence": "Display is 96"}, TaskState.COMPLETED,
             "done with proof on screen ('Display is 96') -> COMPLETED, [OK]"),
            ({"done": True, "evidence": "Result: 96"}, TaskState.WAITING_FOR_USER,
             "claimed proof that isn't on screen -> still asks to confirm"),
            ({"done": False, "evidence": ""}, TaskState.WAITING_FOR_USER,
             "checker not convinced -> still asks to confirm")):
        devices = DeviceRegistry()
        c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                            PolicyEngine(0), devices, TaskStore(), MemoryManager())
        devices.add(CalcPhone())                            # type: ignore[arg-type]

        async def fast(system, user, reply=reply, **kw):
            return reply
        c.llm.complete_json_fast = fast

        async def decide(task, skill, screen, feedback=""):
            return AgentAction(type=ActionType.DONE, text="12 x 8 = 96", thought="display shows 96")
        c._decide = decide
        task = Task(prompt="open Calculator and calculate 12 times 8", device_id="calc",
                    executor="desktop", goal="Calculate 12 x 8 in Calculator", skill="generic",
                    plan=["open Calculator", "press 1 2 x 8 ="])
        task.history = ["open app Calculator", "tap #49 'One'", "tap #45 'Equals'"]
        c.store.create(task)
        await asyncio.wait_for(c._execute_phase(task), 30)
        ok = task.state == want and (task.summary.startswith("[OK] ") == (want == TaskState.COMPLETED))
        check(ok, f"{label} ({task.state.value}: {task.summary[:60]})")


async def no_progress_guard() -> None:
    from app.agent.state import TaskState
    devices = DeviceRegistry()
    c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                        PolicyEngine(0), devices, TaskStore(), MemoryManager())
    dev = FrozenScreen()
    devices.add(dev)                                   # type: ignore[arg-type]
    n = {"i": 0}

    async def decide(task, skill, screen, feedback=""):
        n["i"] += 1
        return AgentAction(type=ActionType.SCROLL if n["i"] % 2 else ActionType.TAP_XY,
                           direction="down", x=0.5, y=0.5, thought="guessing")
    c._decide = decide
    task = Task(prompt="make a Canva card", device_id="desktop-frozen", executor="desktop",
                goal="card", skill="generic", plan=["edit"])
    c.store.create(task)

    async def user():                                  # answers the stuck question: stop
        while True:
            fut = c._answers.get(task.id)
            if fut is not None and not fut.done():
                c.resolve_answer(task.id, {"clarification_answer": "stop"})
                return
            await asyncio.sleep(0.05)
    helper = asyncio.create_task(user())
    await asyncio.wait_for(c._execute_phase(task), 60)
    helper.cancel()
    asked = [d for t, d in dev.pushes if t == "ask_user"]
    check(asked and "stuck" in asked[0]["questions"][0],
          f"after 6 actions with no visible change Zoro ASKS the user ({n['i']} actions, not ~40)")
    check(task.state == TaskState.CANCELLED and n["i"] <= 8, "answer 'stop' -> task stops")


async def answered_question_reaches_model() -> None:
    """Live ('...pamphlet using chatgpt'): the user answered 3 times and the model kept
    asking — the answer never reached its history. It must, with a 'continue' nudge."""
    devices = DeviceRegistry()
    c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                        PolicyEngine(0), devices, TaskStore(), MemoryManager())
    dev = FrozenScreen()
    devices.add(dev)                                   # type: ignore[arg-type]
    seen: list[tuple[list[str], str]] = []

    async def decide(task, skill, screen, feedback=""):
        seen.append((list(task.history), feedback))
        if len(seen) == 1:
            return AgentAction(type=ActionType.ASK_USER, text="Which tone should it have?",
                               options=["Warm", "Funny"], thought="need tone")
        return AgentAction(type=ActionType.DONE, text="done", thought="finished")
    c._decide = decide
    task = Task(prompt="make a pamphlet", device_id="desktop-frozen", executor="desktop",
                goal="pamphlet", skill="generic", plan=["write it"])
    c.store.create(task)

    async def user():
        while True:
            fut = c._answers.get(task.id)
            if fut is not None and not fut.done():
                c.resolve_answer(task.id, {"clarification_answer": "Warm"})
                return
            await asyncio.sleep(0.05)
    helper = asyncio.create_task(user())
    await asyncio.wait_for(c._execute_phase(task), 60)
    helper.cancel()
    hist, fb = seen[1]
    check(any("Which tone" in h and "'Warm'" in h for h in hist),
          "the user's answer is in the history the model reads (question -> answer)")
    check("'Warm'" in fb and "do NOT ask" in fb, "...with feedback to continue, not ask again")


def plan_drops_unrequested_steps() -> None:
    """Live (twice): 'pamphlet using ChatGPT' plans grew copy/Docs/PDF steps -> Copy loop."""
    from app.agent.intent import _drop_unrequested
    plan = ["Open chatgpt.com", "Type the request", "Send it", "Wait for the pamphlet",
            "Copy the pamphlet text from the response",
            "Open a document editor (e.g., Google Docs) and paste the text", "Export as PDF"]
    got = _drop_unrequested(plan, "create a happy married life roshan pamphlet using chatgpt")
    check(got == plan[:4], f"copy/Docs/PDF steps dropped when not asked ({len(got)} steps left)")
    got = _drop_unrequested(plan, "write a pamphlet in chatgpt and copy it")
    check("Copy the pamphlet text from the response" in got and "Export as PDF" not in got,
          "...but kept when the user asked for it ('and copy it')")
    check(_drop_unrequested(["Open the copywriting tool"], "x") == ["Open the copywriting tool"],
          "whole words only ('copywriting' is not 'copy')")


async def main() -> None:
    plan_drops_unrequested_steps()
    own_items_and_untyped_text()
    await scroll_fallback()
    await answer_in_summary()
    await done_verified_on_screen()
    await no_progress_guard()
    await history_names_elements_and_outcomes()
    await replans_after_two_misses()
    await dead_end_is_blocked()
    await mid_task_instruction()
    await answered_question_reaches_model()
    jwt_leeway()
    print(f"\nACT PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
