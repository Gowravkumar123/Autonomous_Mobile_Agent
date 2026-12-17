"""Fast lane: obvious commands run directly (no intent/plan/model calls); everything else
goes to the full agent unchanged.

    python -m tests.test_fastlane
"""
from __future__ import annotations

import os as _os
_os.environ.setdefault("DESKTOP_COMPUTER_USE", "false")   # classic agent; computer use has its own suite
import asyncio
import os

os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["EMBEDDING_BACKEND"] = "hashing"
os.environ["GROQ_API_KEY"] = ""
os.environ["GEMINI_API_KEY"] = ""
os.environ["MCP_CONFIG_PATH"] = "does-not-exist.json"

from app.agent.controller import AgentController      # noqa: E402
from app.agent.fastlane import parse                  # noqa: E402
from app.agent.memory import MemoryManager            # noqa: E402
from app.agent.state import Task, TaskState           # noqa: E402
from app.config import Settings                       # noqa: E402
from app.llm.router import LLMRouter                  # noqa: E402
from app.policy.engine import PolicyEngine            # noqa: E402
from app.store import TaskStore                       # noqa: E402
from app.tools.base import ToolResult                 # noqa: E402
from app.tools.registry import ToolRegistry           # noqa: E402
from app.ws import DeviceRegistry                     # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    assert cond, f"FAIL: {label}"
    PASS += 1
    print(f"PASS {label}")


def unit_parse() -> None:
    hits = {
        "Hey Zoro, can you play a trending Telugu song on YouTube?": ("play", "trending Telugu song"),
        "play shape of you": ("play", "shape of you"),
        "What is the weather in Hyderabad?": ("weather", "Hyderabad"),
        "How is the weather in Bangalore now?": ("weather", "Bangalore"),
        "open youtube": ("open_url", "https://www.youtube.com"),
        "Open github.com please": ("open_url", "https://github.com"),
        "go to www.wikipedia.org/wiki/India": ("open_url", "https://www.wikipedia.org/wiki/India"),
        "open notepad": ("open_app", "notepad"),
    }
    for p, want in hits.items():
        c = parse(p)
        check(c is not None and (c.kind, c.arg) == want, f"fast: {p!r} -> {want}")
    for p in ("open chrome and search for IPOs", "play chess with me", "play a song on spotify",
              "open vs code", "what is the weather",
              "play songs and then open notepad", "book two movie tickets"):
        check(parse(p) is None, f"full agent: {p!r}")
    # Canva designs go to Canva's API (when connected on the PC; else the full agent).
    for p in ("design a canva card",
              "can you open Chrome and design a Canva template saying Happy Married Life"):
        c = parse(p)
        check(c is not None and c.kind == "canva_design" and "chrome" not in c.arg.lower(),
              f"canva: {p!r} -> canva_design ({c.arg if c else None})")


class FakeDesktop:
    kind = "desktop"

    def __init__(self, device_id: str, refuse: str = ""):
        self.device_id = device_id
        self.acts: list[dict] = []
        self.refuse = refuse

    async def request(self, type_, timeout=60.0, **data):
        if type_ == "act":
            self.acts.append(data.get("action") or {})
            return {"ok": False, "error": self.refuse} if self.refuse else {"ok": True}
        return {"screen": {"app_package": "desktop", "activity": "Open apps", "elements": []}}

    async def push(self, *a, **k): ...
    def on_message(self, m): ...
    def fail_all(self, e): ...


async def make(refuse: str = ""):
    devices = DeviceRegistry()
    tools = ToolRegistry({})
    await tools.start()
    calls: list[tuple] = []

    async def fake_call(spec, args, task_id=""):
        calls.append((spec.name, args))
        if spec.name == "youtube.search":
            return ToolResult(True, "1. Song — https://www.youtube.com/watch?v=abc123",
                              [{"title": "Yeshanagula | The Paradise",
                                "url": "https://www.youtube.com/watch?v=abc123"}])
        if spec.name == "web.search":
            return ToolResult(True, "1. Canberra - Wikipedia — https://en.wikipedia.org/wiki/"
                                    "Canberra\n   Canberra is the capital city of Australia.", [])
        if spec.name == "weather.current":
            return ToolResult(True, "Hyderabad, Telangana, India: overcast, 26.3 °C.", {})
        return ToolResult(False, error="unexpected")
    tools.call = fake_call                                   # type: ignore[assignment]
    c = AgentController(LLMRouter(Settings(groq_api_key="", gemini_api_key="")),
                        PolicyEngine(0), devices, TaskStore(), MemoryManager())
    c.tools = tools
    llm_calls: list[str] = []

    async def no_llm(*a, **k):
        llm_calls.append("llm")
        raise AssertionError("the fast lane must not call the model")
    c.llm.complete_json = c.llm.complete_json_fast = c.llm.complete_json_think = no_llm
    dev = FakeDesktop("desktop-fl", refuse)
    devices.add(dev)                                         # type: ignore[arg-type]
    return c, dev, calls, llm_calls


async def controller_fast_lane() -> None:
    c, dev, calls, llm = await make()
    t = Task(prompt="Hey Zoro, play a trending Telugu song on YouTube", executor="desktop",
             device_id="desktop-fl", owner="desktop-fl")
    c.store.create(t)
    await asyncio.wait_for(c.run_task(t), 20)
    check(t.state == TaskState.COMPLETED and not llm
          and calls == [("youtube.search", {"query": "trending Telugu song", "max_results": 5})]
          and dev.acts and dev.acts[0]["type"] == "open_app"
          and dev.acts[0]["text"] == "https://www.youtube.com/watch?v=abc123",
          f"play: one search + open the top video, no model calls ({t.history})")
    check("Yeshanagula" in t.summary and t.summary.startswith("[OK]"),
          f"...and says what is playing ({t.summary})")

    c, dev, calls, llm = await make()
    t = Task(prompt="What is the weather in Hyderabad?", executor="desktop",
             device_id="desktop-fl", owner="desktop-fl")
    c.store.create(t)
    await asyncio.wait_for(c.run_task(t), 20)
    check(t.state == TaskState.COMPLETED and not dev.acts and not llm
          and "26.3" in t.summary, "weather: answered from the tool, desktop untouched")

    c, dev, calls, llm = await make(refuse="refused: the user did not allow Zoro to use chrome.exe")
    t = Task(prompt="open youtube", executor="desktop", device_id="desktop-fl", owner="desktop-fl")
    c.store.create(t)
    await asyncio.wait_for(c.run_task(t), 20)
    check(t.state == TaskState.FAILED and "did not allow" in t.summary,
          f"permission denied -> an honest failure, no retries ({t.summary})")

    c, dev, calls, llm = await make()
    planned: list[str] = []

    async def plan(task):
        planned.append(task.prompt)
        task.set_state(TaskState.FAILED, "stop here (test)")
    c._plan_phase = plan
    t = Task(prompt="open chrome and design a Canva card", executor="desktop",
             device_id="desktop-fl", owner="desktop-fl")
    c.store.create(t)
    await asyncio.wait_for(c.run_task(t), 20)
    check(planned == [] and not calls and not dev.acts and t.state == TaskState.WAITING_FOR_USER
          and "Connect Canva" in (t.summary or ""),
          "Canva design without the Canva connection -> asks to connect it, no browser run")


async def questions() -> None:
    """Plain questions: one web search + ONE fast model call; no answer -> full agent."""
    for p, q in (("What is the capital of Australia?", "What is the capital of Australia"),
                 ("search for the latest ISRO news", "the latest ISRO news"),
                 ("tell me about the Chandrayaan 4 mission",
                  "tell me about the Chandrayaan 4 mission")):
        c = parse(p)
        check(c is not None and c.kind == "ask" and c.arg == q, f"question: {p!r}")
    for p in ("What is on my screen?", "Did I get any emails?", "what is the weather",
              "what time is it", "Tell me my schedule"):
        check(parse(p) is None, f"not a web question: {p!r}")

    c, dev, calls, llm = await make()
    asked: list[str] = []

    async def answer(system, user, **kw):
        asked.append(user)
        return {"answer": "Canberra is the capital of Australia.",
                "source": "https://en.wikipedia.org/wiki/Canberra", "found": True}
    c.llm.complete_json_fast = answer
    t = Task(prompt="What is the capital of Australia?", executor="desktop",
             device_id="desktop-fl", owner="desktop-fl")
    c.store.create(t)
    await asyncio.wait_for(c.run_task(t), 20)
    check(t.state == TaskState.COMPLETED and len(asked) == 1 and not dev.acts
          and t.summary == "[OK] Canberra is the capital of Australia. (source: en.wikipedia.org)",
          f"question: 1 search + 1 answer call, spoken-friendly ({t.summary})")
    check("TODAY:" in asked[0] and "SEARCH RESULTS" in asked[0],
          "...the answer call gets today's date (old news is not 'latest')")

    c, dev, calls, llm = await make()
    planned: list[str] = []

    async def no_answer(system, user, **kw):
        return {"answer": "", "source": "", "found": False}
    c.llm.complete_json_fast = no_answer

    async def plan(task):
        planned.append(task.prompt)
        task.set_state(TaskState.FAILED, "stop here (test)")
    c._plan_phase = plan
    t = Task(prompt="Who won yesterday's IPL match?", executor="desktop",
             device_id="desktop-fl", owner="desktop-fl")
    c.store.create(t)
    await asyncio.wait_for(c.run_task(t), 20)
    check(planned == ["Who won yesterday's IPL match?"],
          "no clear (dated) answer in the results -> the full agent takes over, no guess")


def canva_first_step() -> None:
    """Canva designs start at the template RESULTS (live: typing 'wedding card' into
    Canva's search 5 times left birthday templates on screen)."""
    from app.agent.intent import canva_template_steps as steps
    cases = {
        "Can you open Chrome and design a Canva template saying Happy Marry Life, Roshan?":
            "q=wedding%20card",
        "create a best design greeting card in canva saying happy birthday shivani":
            "q=birthday%20card",
        "make a diwali poster in canva": "q=diwali%20poster",
    }
    for p, q in cases.items():
        s = steps(p)
        check(s and s[0].startswith("Open https://www.canva.com/search/templates?") and q in s[0],
              f"canva: {p[:40]!r} -> {q}")
    check(steps("open notepad") == [] and steps("make a birthday card") == [],
          "not a Canva design -> the model plans as usual")


async def instant_controls() -> None:
    """Live: 'increase the volume' mid-song became PowerShell approvals and 7 blind taps at
    the taskbar; 'Yeah. Go to YouTube and play a song.' became a three-song quiz."""
    from app.agent.fastlane import parse, side_command
    cases = {"Yeah. Go to YouTube and play a song.": ("play", "trending songs India this week"),
             "Can you increase the volume?": ("volume", "up:10"),
             "Meanwhile can you increase the system volume?": ("volume", "up:10"),
             "I meant increase the volume.": ("volume", "up:10"),
             "turn the volume down a bit": ("volume", "down:10"),
             "increase the volume by 20": ("volume", "up:20"),
             "set the volume to 60%": ("volume", "set:60"),
             "mute": ("volume", "mute"), "next song": ("media", "next"),
             "pause the music": ("media", "play_pause"),
             "Zoro, can you clear all the tabs?": ("tabs", "close_all")}
    got = {t: (lambda c: (c.kind, c.arg) if c else None)(parse(t)) for t in cases}
    check(got == cases, f"volume / media / tabs / 'play a song' parse instantly ({got})")
    check(side_command("Song play hodgkin. Can you increase the volume?").kind == "volume"
          and side_command("make it say Happy Birthday") is None,
          "a control is found inside a longer mid-task sentence")

    c, dev, calls, llm = await make()
    used: list = []

    async def dev_tools(task):
        return [{"name": "pc.volume"}, {"name": "pc.media"}, {"name": "pc.tabs"}]

    async def dev_call(task, name, args):
        used.append((name, args))
        return {"ok": True, "text": "Volume is now 29%."}
    c._device_tools, c._call_device_tool = dev_tools, dev_call
    t = Task(prompt="Can you increase the volume?", executor="desktop",
             device_id="desktop-fl", owner="desktop-fl")
    c.store.create(t)
    await asyncio.wait_for(c.run_task(t), 20)
    check(t.state == TaskState.COMPLETED and used == [("pc.volume", {"action": "up", "step": 10})]
          and "29%" in t.summary and not llm and not dev.acts,
          f"'increase the volume' -> one instant pc.volume call, no code, no clicks ({t.summary})")
    used.clear()
    song = Task(prompt="play Roshni Roshni", executor="desktop", device_id="desktop-fl",
                owner="desktop-fl")
    song.set_state(TaskState.RUNNING)
    c.store.create(song)
    check(c.guide(song.id, "Meanwhile can you increase the system volume?"), "guide accepted")
    await asyncio.sleep(0.05)
    check(used == [("pc.volume", {"action": "up", "step": 10})] and not c.take_guidance(song.id),
          "mid-task: the volume changes at once and the running task's plan is left alone")

    from app.main import _with_correction, app
    from app.store import TaskStore as _TS
    saved = getattr(app.state, "store", None)
    app.state.store = _TS()
    try:
        prev = Task(prompt="Go to YouTube and play a song. Roshini", owner="me")
        prev.summary = "[OK] Playing 'Sajanka x Krodax - Roshini' on YouTube"
        app.state.store.create(prev)
        p = _with_correction("I meant it is Roshni, Roshni.", "me")
        check("corrects the user's previous request" in p and "Sajanka" in p
              and _with_correction("play Roshni Roshni", "me") == ""
              and _with_correction("I meant it is Roshni.", "someone-else") == "",
              "'I meant …' right after a task corrects THAT task (hidden context, not the "
              "user's visible message)")
        check(_with_correction("I meant, do you know telugu language?", "me") == "",
              "'I meant, do you know Telugu?' is a question to Zoro, not a correction (live)")
    finally:
        app.state.store = saved

    from app.agent.fastlane import chat_question
    chats = ["I meant, do you know telugu language?", "Do you know Telugu?", "Who are you?",
             "Zoro, what can you do?", "thank you", "can you speak Hindi"]
    not_chat = ["do you know how to open Canva", "can you play Roshni Roshni",
                "what is the capital of Australia", "who is the prime minister of India"]
    check(all(chat_question(x) for x in chats) and not any(chat_question(x) for x in not_chat)
          and parse("Do you know Telugu?").kind == "chat",
          "questions ABOUT Zoro get a direct answer; requests and world questions don't")
    p1, p2 = parse("Play. Roshani. Roshani."), parse("Song play hodgkin. Can you increase the volume?")
    check(p1.kind == "play" and p1.arg == "Roshani Roshani" and p2.kind == "volume"
          and parse("open google.com").arg == "https://google.com",
          "speech-to-text full stops don't hide the command (live: a menu question)")
    from app.agent.intent import _menu_question
    check(_menu_question("What would you like to do?", ["Check weather", "Search the web",
                                                        "Search YouTube", "Other"])
          and not _menu_question("Who should I send it to?", ["Mom", "Roshan"]),
          "a generic 'what would you like to do?' feature menu is never asked")
    check(parse("Can you play the song Roshni Roshini?").arg == "Roshni Roshini",
          "'play the song X' searches for X (live: 'song Roshni Roshini')")
    from app.agent.controller import _best_title
    vids = [{"title": "Roshni Se Official Audio Song - Asoka | Shah Rukh Khan", "url": "u1"},
            {"title": "Kesariya | Brahmastra", "url": "u2"},
            {"title": "Roshni Roshni Full Video Song | Telugu", "url": "u3"}]
    check(_best_title("Roshni Roshini", vids)["url"] == "u3"
          and _best_title("trending songs", vids)["url"] == "u1",
          "play: the title that matches what was asked wins (else YouTube's first)")


async def camera() -> None:
    """'take a photo in 5 seconds' / 'record a 10 second video' -> one camera.capture call on
    the user's device (desktop OR phone), no model calls; never a screenshot."""
    from app.agent.fastlane import camera_args
    cases = {
        "take a photo": "photo:3:0:",
        "Take a photo in 5 seconds": "photo:5:0:",
        "take a photo 10 sec": "photo:10:0:",
        "Hey Zoro, take a selfie": "photo:3:0:front",
        "take a selfie in 5 seconds": "photo:5:0:front",
        "take a photo of me with the front camera": "photo:3:0:front",
        "can you take a picture after ten seconds": "photo:10:0:",
        "take a pic with a 5 second timer": "photo:5:0:",
        "click a photo with the back camera": "photo:3:0:back",
        "take a photo using the rear camera in 10 seconds": "photo:10:0:back",
        "take a photo with the main camera": "photo:3:0:back",
        "record a 10 second video": "video:3:10:",
        "record a 10 second video with the back camera": "video:3:10:back",
        "take a video for 30 seconds": "video:3:30:",
        "record a video in 5 seconds for 20 seconds": "video:5:20:",
        "record a 2 minute video": "video:3:60:",
        "take a photo right away": "photo:0:0:",
    }
    got = {p: (lambda c: c.arg if c and c.kind == "camera" else None)(parse(p)) for p in cases}
    check(got == cases, f"photo / video requests parse with timer + length ({got})")
    for p in ("take a screenshot", "take a photo of my screen", "take me to google",
              "take a shot of espresso"):
        c = parse(p)
        check(c is None or c.kind != "camera", f"not a camera request: {p!r}")
    check(camera_args("video:5:20:back") == {"mode": "video", "delay_s": 5, "duration_s": 20,
                                             "camera": "back"}
          and camera_args("photo:3:0:front") == {"mode": "photo", "delay_s": 3, "camera": "front"}
          and camera_args("photo:3:0:") == {"mode": "photo", "delay_s": 3},
          "camera args for the device tool")

    for executor, dev_id in (("desktop", "desktop-fl"), ("android", "phone-1")):
        c, dev, calls, llm = await make()
        if dev_id != "desktop-fl":
            phone = FakeDesktop(dev_id)
            phone.kind = "android"
            c.devices.add(phone)                             # type: ignore[arg-type]
        used: list = []

        async def dev_tools(task):
            return [{"name": "camera.capture"}]

        async def dev_call(task, name, args, _u=used):
            _u.append((name, args))
            return {"ok": True, "text": "Took a photo; saved to Pictures/Zoro/zoro-1.jpg"}
        c._device_tools, c._call_device_tool = dev_tools, dev_call
        c._choose_executor = lambda task, _e=executor: _e
        t = Task(prompt="take a photo in 5 seconds", executor=executor, device_id=dev_id,
                 owner=dev_id)
        c.store.create(t)
        await asyncio.wait_for(c.run_task(t), 20)
        check(t.state == TaskState.COMPLETED and not llm
              and used == [("camera.capture", {"mode": "photo", "delay_s": 5})]
              and "Pictures/Zoro" in t.summary,
              f"{executor}: 'take a photo in 5 seconds' -> one camera.capture ({t.summary})")

    # Live: the user pressed Cancel and the full agent took over and recorded anyway.
    for err, want in (("cancelled by the user", TaskState.CANCELLED),
                      ("no camera found on this PC", TaskState.FAILED)):
        c, dev, calls, llm = await make()
        used2: list = []

        async def dev_tools3(task):
            return [{"name": "camera.capture"}]

        async def dev_call3(task, name, args, _e=err, _u=used2):
            _u.append(name)
            return {"ok": False, "error": _e}
        planned2: list = []

        async def plan2(task, _p=planned2):
            _p.append(task.prompt)
            task.set_state(TaskState.FAILED, "full agent (test)")
        c._device_tools, c._call_device_tool, c._plan_phase = dev_tools3, dev_call3, plan2
        t = Task(prompt="record a 5 second video", executor="desktop", device_id="desktop-fl",
                 owner="desktop-fl")
        c.store.create(t)
        await asyncio.wait_for(c.run_task(t), 20)
        check(t.state == want and used2 == ["camera.capture"] and not planned2 and not llm,
              f"camera '{err}' -> {want.value}, no retry by the full agent ({t.summary})")

    # The model reaching for the camera when the user never asked: needs a yes.
    c, dev, calls, llm = await make()
    asked: list = []

    async def dev_tools2(task):
        return [{"name": "camera.capture"}]

    async def dev_call2(task, name, args):
        return {"ok": True, "text": "Took a photo"}

    async def pause(task, device, decision, action, screen):
        asked.append(decision.reason)
        return "denied", None
    c._device_tools, c._call_device_tool, c._approval_pause = dev_tools2, dev_call2, pause
    from app.mobile.schema import ActionType, AgentAction
    t = Task(prompt="check my email", executor="desktop", device_id="desktop-fl",
             owner="desktop-fl")
    c.store.create(t)
    await c.run_tool(t, AgentAction(type=ActionType.CALL_TOOL, tool="camera.capture",
                                    args={"mode": "photo"}, thought="x"), None)
    check(asked and "camera" in asked[0] and not t.tool_results[-1]["ok"],
          f"model-invoked camera without the user asking -> approval first ({asked})")
    asked.clear()
    t2 = Task(prompt="take a selfie and send it to mom", executor="desktop",
              device_id="desktop-fl", owner="desktop-fl")
    c.store.create(t2)
    await c.run_tool(t2, AgentAction(type=ActionType.CALL_TOOL, tool="camera.capture",
                                     args={"mode": "photo"}, thought="x"), None)
    check(not asked and t2.tool_results[-1]["ok"], "the user asked for a selfie -> no extra approval")


class FakeLockable:
    """A PC or phone that records lock requests (nothing real is locked)."""

    def __init__(self, device_id: str, old: bool = False):
        self.device_id = device_id
        self.kind = "desktop" if device_id.startswith("desktop-") else "phone"
        self.locked: list[str] = []
        self.acts: list = []
        self.old = old

    async def request(self, type_, timeout=60.0, **data):
        if type_ == "tool":
            if self.old:
                return {"ok": False, "error": f"unknown tool {data.get('name')}"}
            self.locked.append(data.get("name"))
            return {"ok": True, "text": "Locked your " +
                    ("PC." if self.kind == "desktop" else "phone.")}
        return {"screen": {"app_package": "x", "activity": "", "elements": []}}

    async def push(self, *a, **k): ...
    def on_message(self, m): ...
    def fail_all(self, e): ...


async def lock() -> None:
    """'Zoro, lock my PC / phone' by voice: the OS lock screen on the right device, from
    either device, mid-task too; never unlock, never a model call, never clicking."""
    from app.agent.fastlane import parse, side_command
    cases = {"Zoro, lock my PC": "pc", "lock the computer": "pc", "lock my laptop": "pc",
             "Hey Zoro, can you lock my phone please": "phone", "lock the mobile": "phone",
             "lock my phone screen": "phone", "lock the screen": "here", "lock it": "here",
             "lock": "here", "lock my pc now": "pc"}
    got = {t: (lambda c: (c.kind, c.arg) if c else None)(parse(t)) for t in cases}
    check(got == {t: ("lock", v) for t, v in cases.items()}, f"lock commands parse ({got})")
    for t in ("unlock my pc", "unlock my phone", "lock the door", "lock screen wallpaper",
              "how do I lock my pc", "set a lock screen password"):
        c = parse(t)
        check(c is None or c.kind != "lock", f"not a lock command: {t!r}")
    check(side_command("Play a song. Lock my PC.").kind == "lock", "lock found mid-sentence")
    check(parse("unlock my phone").kind == "unlock" and parse("Zoro unlock my PC").kind == "unlock",
          "'unlock' gets an honest answer, never an attempt")

    c, _dev, calls, llm = await make()
    pc, phone = FakeLockable("desktop-home"), FakeLockable("android-p1")
    c.devices.add(pc)                                        # type: ignore[arg-type]
    c.devices.add(phone)                                     # type: ignore[arg-type]
    c.devices.remove("desktop-fl") if hasattr(c.devices, "remove") else None

    async def run(prompt, device_id, owner):
        t = Task(prompt=prompt, device_id=device_id, owner=owner)
        c.store.create(t)
        await asyncio.wait_for(c.run_task(t), 20)
        return t
    t = await run("Zoro, lock my PC", "android-p1", "android-p1")
    check(t.state == TaskState.COMPLETED and pc.locked == ["pc.lock"] and not phone.locked
          and "Locked your PC" in t.summary and not llm,
          f"said to the phone: 'lock my PC' locks the PC ({t.state}, {t.summary})")
    t = await run("lock my phone", "desktop-home", "desktop-home")
    check(phone.locked == ["phone.lock"] and pc.locked == ["pc.lock"]
          and t.state == TaskState.COMPLETED,
          f"said to the PC: 'lock my phone' locks the phone ({t.summary})")
    t = await run("unlock my PC", "android-p1", "android-p1")
    check(t.state == TaskState.COMPLETED and "can't unlock" in t.summary and len(pc.locked) == 1
          and not llm, f"'unlock my PC': explained, nothing touched ({t.summary})")
    t = await run("lock the screen", "android-p1", "android-p1")
    check(phone.locked == ["phone.lock", "phone.lock"] and len(pc.locked) == 1,
          "'lock the screen' locks the device the user is talking to")

    song = Task(prompt="play Roshni Roshni", executor="desktop", device_id="desktop-home",
                owner="desktop-home")
    song.set_state(TaskState.RUNNING)
    c.store.create(song)
    check(c.guide(song.id, "Lock my PC."), "mid-task lock accepted")
    await asyncio.sleep(0.05)
    check(pc.locked == ["pc.lock", "pc.lock"] and song.state == TaskState.RUNNING
          and not c.take_guidance(song.id),
          "mid-task: the PC locks and the running task is left alone")

    old = FakeLockable("android-old", old=True)
    c2, _d, _c, _l = await make()
    c2.devices.add(old)                                      # type: ignore[arg-type]
    t = Task(prompt="lock my phone", device_id="android-old", owner="android-old")
    c2.store.create(t)
    await asyncio.wait_for(c2.run_task(t), 20)
    check(t.state == TaskState.FAILED and "too old" in t.summary and not old.acts,
          f"an old app can't lock: honest failure, no improvising ({t.summary})")
    c3, _d, _c, _l = await make()                  # only desktop-fl (no phone connected)
    t = Task(prompt="lock my phone", device_id="desktop-fl", owner="desktop-fl")
    c3.store.create(t)
    await asyncio.wait_for(c3.run_task(t), 20)
    check(t.state == TaskState.FAILED and "isn't connected" in t.summary,
          f"no phone connected: says so ({t.summary})")


async def main() -> None:
    await lock()
    await camera()
    await instant_controls()
    canva_first_step()
    await questions()
    unit_parse()
    await controller_fast_lane()
    print(f"\nFAST LANE PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
