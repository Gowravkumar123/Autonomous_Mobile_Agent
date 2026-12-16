"""Strategist: research guide, live plan + replanning, compaction, learned playbooks.
No real LLM or network: a scripted fake model answers each kind of call."""
import asyncio
import os
import sys
from pathlib import Path

os.environ.setdefault("GROQ_API_KEY", "")
os.environ.setdefault("GEMINI_API_KEY", "")
os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("REDIS_URL", "")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent import strategist                       # noqa: E402
from app.agent.memory import PLAYBOOK, MemoryManager   # noqa: E402
from app.agent.state import Task                       # noqa: E402
from app.mobile.schema import ScreenObservation, UiElement  # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    assert cond, f"FAIL: {label}"
    PASS += 1
    print(f"PASS {label}")


class FakeLLM:
    def __init__(self):
        self.calls: list[str] = []
        self.queries: list[str] = []       # search-query requests (not counted in calls)
        self.replan_user = ""

    async def complete_json_fast(self, system, user, **kw):
        if system is strategist.RESEARCH_SYSTEM:
            self.calls.append("research")
            return {"guide": "1. Search 'birthday card' in Canva's search box. 2. Open a "
                             "template, click 'Customise this template'. 3. Double-click the "
                             "heading and type the message.", "app": "Canva"}
        if system is strategist.QUERY_SYSTEM:
            self.queries.append(user)
            return {"queries": ["canva edit text in template", "canva birthday card template"]}
        if system is strategist.REPLAN_SYSTEM:
            self.calls.append("replan")
            self.replan_user = user
            return {"steps": ["Use Canva's search box for 'birthday card'",
                              "Open the first template",
                              "Click Share and Download the card as PDF"],
                    "why": "the menu was a dead end"}
        if system is strategist.COMPACT_SYSTEM:
            self.calls.append("compact")
            return {"summary": "Opened Canva home; 'Create a design' menu was a dead end."}
        if system is strategist.PLAYBOOK_SYSTEM:
            self.calls.append("playbook")
            kind = user.split("GOAL: ")[1].split("\n")[0]
            if "duplicate" in kind or "birthday" in kind:
                return {"playbook": "To make a birthday card in Canva: 1. search '<occasion> "
                                    "card' 2. open a template, 'Customise this template' 3. "
                                    "double-click the heading, type <message>. Pitfall: blank "
                                    "designs look bad."}
            return {"playbook": f"{kind.upper()} workflow — Templates tab, filter {kind}, "
                                f"size A4 portrait, recolour palette, export none, {kind} done."}
        if system is strategist.PLAYBOOK_MATCH_SYSTEM:
            self.calls.append("match")
            new = user.split("SAVED HOW-TOS:")[0].lower()
            howtos = user.split("SAVED HOW-TOS:\n")[1].split("\n")
            # Same app named in both -> applies (a stand-in for the model's judgement).
            return {"applies": [i + 1 for i, h in enumerate(howtos)
                                if "canva" in h.lower() and "canva" in new]}
        raise AssertionError("unexpected call")


def task(**kw) -> Task:
    base = dict(prompt="create a birthday card in canva for shivani", goal="birthday card in Canva",
                app_hint="Canva", executor="desktop", device_id="desktop-x", owner="desktop-x")
    base.update(kw)
    return Task(**base)


async def research_and_playbooks() -> None:
    llm, mem = FakeLLM(), MemoryManager()
    real_web = strategist._web_notes

    async def no_web(q):
        return ""
    strategist._web_notes = no_web
    try:
        t = task()
        await strategist.prepare_guide(t, llm, mem, "desktop-x")
        check("RESEARCH" in t.guide and "Customise this template" in t.guide and
              llm.calls == ["research"], "no playbook yet -> research writes a task guide")

        # "Tools could do it" is only a hint: a desktop run still researches; a real
        # tools-only task doesn't.
        llm.calls.clear()
        ta = task(prompt="find the python 3.15 release notes and list the new features",
                  goal="Python 3.15 release notes", app_hint="", executor_hint="api")
        await strategist.prepare_guide(ta, llm, MemoryManager(), "desktop-y")
        check(llm.calls == ["research"] and ta.guide, "api hint + desktop run -> still researches")
        llm.calls.clear()

        # Everyday requests take the quick path: no research delay.
        tq = task(prompt="Can you play trending video song in YouTube?", goal="play a song",
                  app_hint="YouTube")
        await strategist.prepare_guide(tq, llm, MemoryManager(), "desktop-q")
        check(llm.calls == [] and not tq.guide, "quick request (play a song) -> no research delay")
        check(all(strategist.is_quick(p) for p in (
                  "What is the weather in Hyderabad?", "open notepad",
                  "Can you open Chrome and search for any active IPOs in India?"))
              and not any(strategist.is_quick(p) for p in (
                  "design a Canva template saying Happy Married Life", "book two movie tickets")),
              "quick vs. real work: weather/search/open/play quick; Canva/booking researched")
        llm.calls.clear()
        tb = task(prompt="what's the latest python release", goal="latest Python release",
                  app_hint="", executor_hint="api", executor="", device_id="", owner="u")
        await strategist.prepare_guide(tb, llm, MemoryManager(), "u")
        check(llm.calls == [] and not tb.guide, "tools-only task -> no UI research")
        llm.calls.clear()

        # The task worked (verified): learn a playbook, approved.
        t.history = ["tap #3 'Search'", "type 'birthday card' into #3", "tap #9 'Template A'",
                     "tap #12 'Customise this template'", "double-tap #20 'Happy Birthday'",
                     "type 'Happy Birthday Shivani' into #None"]
        t.summary = "[OK] card made"
        await strategist.learn_playbook(t, llm, mem, "desktop-x", verified=True)
        items = await mem.list("desktop-x")
        check(any(m.kind == PLAYBOOK for m in items) and t.learned_playbook_id,
              "a verified success is saved as a playbook")
        check(not [m for m in await mem.relevant("desktop-x", "birthday card") if m.kind == PLAYBOOK],
              "playbooks never leak into USER MEMORY (facts about the user)")

        # Next similar task: the playbook is used and research is skipped.
        llm.calls.clear()
        t2 = task(prompt="make a greeting card in canva for ravi", goal="greeting card in Canva")
        await strategist.prepare_guide(t2, llm, mem, "desktop-x")
        check("LEARNED FROM A PAST SUCCESS" in t2.guide and "research" not in llm.calls
              and t2.playbook_ids, "next time the learned playbook is used (no research call)")

        # Live: a similar-sounding playbook for a DIFFERENT kind of task was used. The
        # model's match check rejects it, and the task researches instead.
        llm.calls.clear()
        t4 = task(prompt="open wikipedia in chrome and tell me iceland's population",
                  goal="greeting card population lookup", app_hint="Chrome")
        await strategist.prepare_guide(t4, llm, mem, "desktop-x")
        check("match" in llm.calls and "research" in llm.calls and not t4.playbook_ids
              and "LEARNED" not in t4.guide,
              "a similar playbook for a different task/app is rejected -> research")

        # Unverified success -> pending until the user says it worked.
        t3 = task(goal="poster in Canva", prompt="make a poster")
        t3.history = ["tap #1 'Templates'"]
        await strategist.learn_playbook(t3, llm, mem, "desktop-x", verified=False)
        pid = t3.learned_playbook_id
        check(pid and (await mem.get(pid)).status == "pending",
              "an unconfirmed success is learned as PENDING (not used yet)")
        await strategist.apply_feedback(t3, mem, "desktop-x", worked=True)
        check((await mem.get(pid)).status == "approved", "'Worked' approves it")
        t4 = task(goal="flyer in Canva", prompt="make a flyer")
        t4.history = ["tap #1 'Templates'"]
        await strategist.learn_playbook(t4, llm, mem, "desktop-x", verified=False)
        pid4 = t4.learned_playbook_id
        await strategist.apply_feedback(t4, mem, "desktop-x", worked=False)
        check(await mem.get(pid4) is None, "'Didn't work' deletes it")

        # A run that re-learns the SAME playbook must not be able to delete the proven one.
        proven = t.learned_playbook_id
        t5 = task(goal="duplicate run", prompt="birthday card again")
        t5.history = ["tap #1 'Templates'"]
        await strategist.learn_playbook(t5, llm, mem, "desktop-x", verified=False)
        await strategist.apply_feedback(t5, mem, "desktop-x", worked=False)
        check(not t5.learned_playbook_id and (await mem.get(proven)) is not None,
              "a duplicate isn't linked to the new task; 'Didn't work' can't delete the proven one")

        # Search-and-read only: nothing about an app to learn (live: a "DRHP PDF" how-to from
        # one run sent the next IPO research to a year-old draft prospectus).
        t6 = task(goal="research an IPO", prompt="research about Silverton IPO")
        t6.history = ['call web.search({"query": "x"}) -> ok', 'call web.fetch({"url": "u"}) -> ok']
        await strategist.learn_playbook(t6, llm, mem, "desktop-x", verified=True)
        check(not t6.learned_playbook_id, "a search-and-read task doesn't become a how-to")
    finally:
        strategist._web_notes = real_web


async def live_plan_and_compaction() -> None:
    llm = FakeLLM()
    real_web = strategist._web_notes

    async def no_web(q):
        return ""
    strategist._web_notes = no_web
    try:
        await _live_plan_and_compaction(llm)
    finally:
        strategist._web_notes = real_web


async def dead_ends_and_obstacle_research() -> None:
    """Live (Canva): 20 double-taps on 'Happy' with different element numbers, three
    replans that reworded the same idea, and research only at the start."""
    k = strategist.approach_key
    check(k("double-tap #136 'Happy' -> no visible change") == k("double-tap #60 'Happy'")
          == "double-tap 'happy'", "the approach key ignores element numbers and outcomes")
    check(k("tap (0.72,0.38)") == k("tap (0.74,0.31) -> no visible change"),
          "...and nearby coordinate taps count as the same approach")
    t = task(plan=["Open a template", "Edit the heading"], plan_step=1)
    t.history = ["double-tap #60 'Happy' -> no visible change",
                 "double-tap #68 'Happy' -> REFUSED: couldn't double-click it safely (not "
                 "visible, or the window isn't in front) -> no visible change",
                 "tap #42 'Add a text box'",
                 "double-tap #136 'Happy' -> no visible change"]
    new = strategist.update_dead_ends(t)
    check(new == ["double-tap 'happy'"] and strategist.is_dead_end(t, "double-tap #999 'Happy'"),
          "2 failures of the same approach (different refs) = a dead end")
    t2 = task(history=["tap #1 'Go' -> REFUSED: couldn't click it: the window isn't in front"] * 3)
    check(strategist.update_dead_ends(t2) == [],
          "'window isn't in front' (user busy on the PC) is not a failed method")

    seen: list[str] = []
    real_web = strategist._web_notes

    async def web(q):
        seen.append(q)
        return "To edit text in a Canva template: click the text once, then press Enter "                "(or use the Text panel)."
    strategist._web_notes = web
    try:
        llm = FakeLLM()
        screen = ScreenObservation(app_package="chrome.exe", activity="Canva editor",
                                   elements=[UiElement(ref=0, role="Group", text="Happy")])
        ok = await strategist.replan(t, llm, screen, "two actions changed nothing")
        check(ok and seen == ["canva edit text in template", "canva birthday card template"],
              "stuck -> searches the web for THIS obstacle with short generic queries")
        check("STUCK ON STEP: Edit the heading" in llm.queries[0]
              and "double-tap 'happy'" in llm.queries[0] and "shivani" not in llm.queries[0].lower(),
              "...the query writer is told the stuck step and what failed")
        u = llm.replan_user
        check("DEAD ENDS" in u and "double-tap 'happy'" in u and "press Enter" in u,
              "the replan sees the dead ends AND the obstacle research")
        check("AFTER GETTING STUCK" in t.guide, "the new method is added to the task guide")
        from app.llm.prompts import build_action_user
        p = build_action_user(t.goal, {}, strategist.plan_view(t), t.history, screen,
                              executor="desktop", dead_ends=t.dead_ends)
        check("DEAD ENDS" in p and "double-tap 'happy'" in p, "every step's prompt lists dead ends")

        seen.clear(); llm2 = FakeLLM()
        await strategist.research(task(prompt="create a card in canva saying happy birthday shivani",
                                       goal="Greeting card saying Happy Birthday Shivani"), llm2)
        check(seen == ["canva edit text in template", "canva birthday card template"]
              and llm2.calls == ["research"], "up-front research also uses written search queries")
    finally:
        strategist._web_notes = real_web


async def _live_plan_and_compaction(llm) -> None:
    t = task(plan=["Open Canva", "Create a design", "Pick a card size", "Type the text"])
    strategist.note_progress(t, 2)
    view = strategist.plan_view(t)
    check("1. [done] Open Canva" in view and "2. [NOW] Create a design" in view and
          "3. [todo]" in view, "plan shows progress (done / NOW / todo)")
    screen = ScreenObservation(app_package="chrome.exe", activity="Canva",
                               elements=[UiElement(ref=0, role="Edit", text="Search")])
    ok = await strategist.replan(t, llm, screen, "two actions changed nothing")
    check(ok and t.plan[0] == "Open Canva" and t.plan[1].startswith("Use Canva's search")
          and t.plan_step == 1 and t.replans == 1,
          "replan keeps finished steps and rewrites the rest from the current screen")
    check(not any("Download" in st for st in t.plan),
          "a rewritten plan drops steps the user didn't ask for (Download)")
    t.replans = strategist.MAX_REPLANS
    check(not await strategist.replan(t, llm, screen, "again"), "replanning is capped")

    # Compaction: 30 actions, window 12 -> the oldest 18 folded into a summary.
    t.history = [f"tap #{i} 'Thing {i}'" for i in range(30)]
    did = await strategist.compact(t, llm, keep=12)
    check(did and t.summarized_upto == 18 and "dead end" in t.history_summary,
          "long history is compacted into a progress summary")
    check(not await strategist.compact(t, llm, keep=12), "...not again until 8 more pile up")
    from app.llm.prompts import build_action_user
    p = build_action_user(t.goal, {}, strategist.plan_view(t), t.history[t.summarized_upto:],
                          screen, executor="desktop", progress=t.history_summary)
    recent = p.split("RECENT ACTIONS:")[1]
    check("PROGRESS SO FAR" in recent and "Thing 29" in recent and "Thing 3'" not in recent,
          "prompt = summary + recent actions only (small context)")


async def main() -> None:
    await research_and_playbooks()
    await live_plan_and_compaction()
    await dead_ends_and_obstacle_research()
    print(f"\nSTRATEGIST PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
