"""
Mock Android device — a scripted movie-ticket phone.

It connects to the backend exactly like the real Kotlin client would (same WebSocket
protocol), serves accessibility-style screens, applies the brain's actions to a small
state machine, and auto-approves the payment handoff so you can watch the full
observe -> plan -> act -> policy-pause -> verify loop run end to end with no hardware.

Run the backend first, then:  python -m simulator.mock_device
"""
from __future__ import annotations

import argparse
import asyncio
import json

import httpx
import websockets

PKG = "com.bt.bms"


def el(ref, role, text="", desc="", rid="", clickable=False, editable=False,
       scrollable=False, checked=None, enabled=True):
    return {"ref": ref, "role": role, "text": text, "desc": desc, "resource_id": rid,
            "clickable": clickable, "editable": editable, "scrollable": scrollable,
            "checked": checked, "enabled": enabled, "bounds": [0, 0, 0, 0]}


class MoviePhone:
    """A tiny scripted model of a movie-ticket booking flow."""

    def __init__(self):
        self.screen = "search"
        self.fields = {"movie": "", "city": "", "date": ""}

    # ---- render current screen as an accessibility tree ----
    def observe(self) -> dict:
        s = self.screen
        if s == "search":
            els = [
                el(0, "EditText", self.fields["movie"], "Search movies", "bms:id/search_movie", editable=True),
                el(1, "EditText", self.fields["city"], "City", "bms:id/city", editable=True),
                el(2, "EditText", self.fields["date"], "Show date", "bms:id/show_date", editable=True),
                el(3, "Button", "Search Shows", "", "bms:id/search", clickable=True),
            ]
            activity = "MovieSearchActivity"
        elif s == "shows":
            els = [
                el(0, "TextView", "PVR Inorbit · 7:15 PM · Recliner ₹450 · 42 seats left"),
                el(1, "TextView", "Executive ₹250 · 80 seats left", "", "bms:id/avl_exec"),
                el(2, "Button", "Select", "Select 7:15 PM show at PVR Inorbit", "bms:id/select_1", clickable=True),
                el(3, "TextView", "AMB Cinemas · 9:30 PM · Executive ₹300"),
                el(4, "Button", "Select", "Select 9:30 PM show at AMB Cinemas", "bms:id/select_2", clickable=True),
            ]
            activity = "ShowListActivity"
        elif s == "seats":
            els = [
                el(0, "TextView", "Best available: F7, F8 (2 seats together)"),
                el(1, "CheckBox", "Executive", "Seat type Executive", "bms:id/type_exec",
                   clickable=True, checked=True),
                el(2, "Button", "Continue", "Continue to review", "bms:id/continue", clickable=True),
            ]
            activity = "SeatLayoutActivity"
        elif s == "review":
            els = [
                el(0, "TextView", "PVR Inorbit · 7:15 PM · Executive · 2 seats (F7, F8)"),
                el(1, "TextView", "Total: ₹500", "", "bms:id/total"),
                el(2, "Button", "Proceed to Pay ₹500", "Proceed to payment",
                   "bms:id/pay", clickable=True),
            ]
            activity = "ReviewActivity"
        else:  # confirmed
            els = [
                el(0, "TextView", "Booking Confirmed!", "", "bms:id/status"),
                el(1, "TextView", "Booking ID BMS7781234 · PVR Inorbit · F7, F8", "", "bms:id/booking_id"),
                el(2, "TextView", "Transaction ID TXN99812 · ₹500 paid"),
            ]
            activity = "ConfirmationActivity"
        return {"screen": {"app_package": PKG, "activity": activity, "elements": els,
                           "is_keyboard_open": False}}

    # ---- apply a brain action ----
    def act(self, action: dict) -> dict:
        t = action.get("type")
        ref = action.get("ref")
        if self.screen == "search":
            if t == "type" and ref in (0, 1, 2):
                self.fields[{0: "movie", 1: "city", 2: "date"}[ref]] = action.get("text", "")
            elif t == "tap" and ref == 3 and all(self.fields.values()):
                self.screen = "shows"
        elif self.screen == "shows" and t == "tap" and ref in (2, 4):
            self.screen = "seats"
        elif self.screen == "seats" and t == "tap" and ref == 2:
            self.screen = "review"
        # On the review screen a tap on "Proceed to Pay" is intercepted by the policy
        # engine and never reaches us as an `act`; the user completes it via `handoff`.
        return {"ok": True, "screen": self.screen}

    def handoff(self) -> dict:
        # The user "paid" — advance to the verified confirmation screen.
        self.screen = "confirmed"
        return {"ok": True}


async def run(base_url: str, prompt: str, device_id: str):
    ws_url = base_url.replace("http", "ws", 1) + f"/ws/device/{device_id}"
    phone = MoviePhone()
    async with websockets.connect(ws_url) as ws:
        print(f"[sim] connected to {ws_url}")

        # Kick off the task via REST.
        async with httpx.AsyncClient() as client:
            r = await client.post(f"{base_url}/tasks",
                                  json={"prompt": prompt, "device_id": device_id})
            task_id = r.json()["task_id"]
        print(f"[sim] created task {task_id}: {prompt!r}")

        async for raw in ws:
            msg = json.loads(raw)
            mtype = msg.get("type")
            rid = msg.get("rid")

            if mtype == "observe":
                payload = phone.observe()
                print(f"[sim] observe -> screen '{phone.screen}'")
                await ws.send(json.dumps({"rid": rid, "payload": payload}))
            elif mtype == "act":
                action = msg.get("action", {})
                print(f"[sim] act <- {action.get('type')} ref={action.get('ref')} "
                      f"text={action.get('text')!r}")
                payload = phone.act(action)
                await ws.send(json.dumps({"rid": rid, "payload": payload}))
            elif mtype == "handoff":
                print("[sim] >>> PAYMENT HANDOFF: user completes payment (auto-simulated) <<<")
                payload = phone.handoff()
                await ws.send(json.dumps({"rid": rid, "payload": payload}))
            elif mtype == "ask_user":
                questions = msg.get("questions", [])
                print(f"[sim] >>> AGENT ASKS: {questions} <<<")
                print("[sim] auto-answering with a seat preference")
                await ws.send(json.dumps({
                    "type": "answer", "task_id": msg.get("task_id"),
                    "facts": {"seats": "2 together, middle rows"}}))
            elif mtype == "approval_request":
                print(f"[sim] >>> APPROVAL REQUESTED: {msg.get('title')} — "
                      f"{msg.get('reason')} (amount={msg.get('amount')}) <<<")
                print("[sim] auto-approving (user tapped 'I'll take over')")
                await ws.send(json.dumps({"type": "approval_response",
                                          "task_id": msg.get("task_id"), "approved": True}))
            else:
                # status / summary pushes
                if mtype == "status":
                    print(f"[sim] status: {msg}")

            # Stop once the task is done.
            if phone.screen == "confirmed":
                # Give the brain a moment to observe the confirmation and verify.
                await asyncio.sleep(1.0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--device-id", default="sim-device")
    ap.add_argument("--prompt", default=(
        "Book two movie tickets for Dune in Hyderabad for tomorrow. "
        "Compare shows, pick seats and stop before payment."))
    args = ap.parse_args()
    try:
        asyncio.run(run(args.url, args.prompt, args.device_id))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
