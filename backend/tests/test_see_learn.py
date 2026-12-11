"""The agent SEES phone screens (numbered boxes + a vision look), LEARNS per-app notes from
every run, and can open an app's own search (app.search). No real model or phone."""
import asyncio
import base64
import io
import sys
import types

from app.agent import strategist
from app.agent.controller import AgentController
from app.agent.memory import APP_NOTES, MemoryManager
from app.agent.state import Task, TaskState
from app.llm.prompts import build_action_user
from app.mobile.schema import ScreenObservation, UiElement
from app.vision.marks import annotate

N = 0


def check(cond, msg):
    global N
    if not cond:
        print("FAIL", msg)
        sys.exit(1)
    N += 1
    print("PASS", msg)


def _shot(w=360, h=780) -> str:
    from PIL import Image
    img = Image.new("RGB", (w, h), (250, 250, 250))
    out = io.BytesIO()
    img.save(out, format="JPEG")
    return base64.b64encode(out.getvalue()).decode()


def _zepto_like() -> ScreenObservation:
    # Screen 720x1560 px, screenshot 360x780 (the phone downscales). Like live Zepto: the
    # search box is labelled "Atta & More" and sits after the product cards.
    els = [UiElement(ref=0, role="FrameLayout", bounds=[0, 0, 720, 1560])]
    els += [UiElement(ref=i, role="ViewGroup", desc=f"product {i}", clickable=True,
                      bounds=[20, 400 + i * 40, 340, 430 + i * 40]) for i in range(1, 6)]
    els.append(UiElement(ref=6, role="Button", desc="Atta & More", clickable=True,
                         resource_id="homepage-search-box", bounds=[30, 200, 690, 280]))
    return ScreenObservation(app_package="com.zeptoconsumerapp", activity="Home",
                             elements=els, screenshot_b64=_shot())


def marks():
    scr = _zepto_like()
    out = annotate(scr.screenshot_b64, scr.elements)
    from PIL import Image
    img = Image.open(io.BytesIO(base64.b64decode(out))).convert("RGB")
    check(img.size == (360, 780), "marks keep the screenshot's size")
    # Search box bounds 30..690 x 200..280 px -> 15..345 x 100..140 on the image: its
    # left edge (mid-height) is a coloured box line, not the white background.
    px = img.getpixel((15, 120))
    check(px != (250, 250, 250) and max(px) - min(px) > 40,
          "a numbered box is drawn where the element is (scaled to the screenshot)")
    check(annotate(scr.screenshot_b64, [UiElement(ref=1, role="X")]) is None,
          "no bounds -> no marks (the step just goes on without them)")


class FakeLLM:
    def __init__(self, reply):
        self.reply, self.calls = reply, 0

    async def complete_json(self, system, user, **kw):
        self.calls += 1
        assert kw.get("image_b64"), "the look must send the marked screenshot"
        return self.reply

    async def complete_json_fast(self, system, user, **kw):
        self.calls += 1
        return self.reply


def look():
    scr = _zepto_like()
    llm = FakeLLM({"screen": "Zepto home with product cards",
                   "blocker": "location sheet; box 3 closes it",
                   "boxes": {"6": "search bar", "#2": "Add button", "99": "not on screen"}})
    me = types.SimpleNamespace(_looks={}, llm=llm)
    task = Task(prompt="order milk on Zepto", goal="Add milk to the Zepto cart")
    seen = asyncio.run(AgentController._look(me, task, scr, 55))
    check("#6 = search bar" in seen and "#2 = Add button" in seen and "99" not in seen,
          f"the look names boxes by element ref, drops refs not on screen: {seen!r}")
    check("BLOCKING: location sheet" in seen, "a covering popup is reported")
    asyncio.run(AgentController._look(me, task, scr, 55))
    check(llm.calls == 1, "same screen -> no second vision call (cached)")
    user = build_action_user(task.goal, {}, "(no plan)", [], scr, max_elements=55,
                             seen=seen, app_notes="- search bar is at the top")
    check("SEEN ON THE SCREENSHOT" in user and "#6 = search bar" in user
          and "NOTES ABOUT THIS APP" in user, "what was seen + app notes reach the prompt")


def app_notes():
    mem = MemoryManager()
    task = Task(prompt="order milk on Zepto", goal="Add milk to the Zepto cart",
                executor="mobile")
    task.apps_seen = {"com.quantumleap.agent": 1, "com.zeptoconsumerapp": 9,
                      "com.miui.home": 2}
    task.history = ["open_app Zepto -> ok", "tap #6 'Atta & More' -> search opened",
                    "type 'milk' -> results"]
    task.log("note", "looked at the screen: Zepto home | #6 = search bar")
    task.set_state(TaskState.CANCELLED, "user declined")
    check(strategist.main_app(task) == "com.zeptoconsumerapp",
          "the run's main app is the one it spent most steps in (not Zoro/launcher)")
    llm = FakeLLM({"notes": "- Search bar: top box 'Atta & More' (homepage-search-box)\n"
                            "- Deliver to 2nd floor, Amogh plaza road\n"
                            "- A location sheet may cover home; pick a saved address"})
    asyncio.run(strategist.learn_app_notes(task, llm, mem, "phone-1"))
    notes = asyncio.run(strategist.app_notes(mem, "phone-1", "com.zeptoconsumerapp"))
    check("Atta & More" in notes and "location sheet" in notes,
          "a CANCELLED run still teaches where things are")
    check("Amogh" not in notes, "personal details (an address) are dropped")
    llm.reply = {"notes": "- Search bar: top box 'Atta & More'\n- app.search opens results"}
    asyncio.run(strategist.learn_app_notes(task, llm, mem, "phone-1"))
    items = [m for m in asyncio.run(mem.list("phone-1")) if m.kind == APP_NOTES]
    check(len(items) == 1 and "app.search" in items[0].content,
          "notes are updated in place: one entry per app")
    check(asyncio.run(mem.relevant("phone-1", "milk")) == [],
          "app notes never show up as facts about the user")
    check(asyncio.run(strategist.app_notes(mem, "phone-1", "com.flipkart.android")) == "",
          "notes belong to their app only")


if __name__ == "__main__":
    marks()
    look()
    app_notes()
    print(f"\nSEE + LEARN PASS  ({N} checks)")
