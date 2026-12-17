"""Documents from the phone -> a task on the PC, through the real FastAPI app.
Run: python tests/test_files_to_pc.py"""
from __future__ import annotations

import os as _os
_os.environ.setdefault("DESKTOP_COMPUTER_USE", "false")   # classic agent; computer use has its own suite
import io
import os
import zipfile

os.environ["AUTH_SECRET"] = "test-secret-" + "x" * 40
os.environ["DATABASE_URL"] = ""
os.environ["EMBEDDING_BACKEND"] = "hashing"
os.environ["GROQ_API_KEY"] = ""
os.environ["GEMINI_API_KEY"] = ""

from fastapi.testclient import TestClient   # noqa: E402

from app.main import app                     # noqa: E402

PASS = 0


def check(cond: bool, what: str) -> None:
    global PASS
    if not cond:
        raise SystemExit(f"FAIL {what}")
    PASS += 1
    print(f"  PASS {what}")


def docx(text: str) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("word/document.xml",
                   '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                   f'<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>')
    return b.getvalue()


class FakePC:
    device_id, kind, connected_at = "desktop-test", "desktop", 1.0

    async def request(self, *_a, **_k):
        raise RuntimeError("not a real PC")

    async def push(self, *_a, **_k):
        return None


def main() -> None:
    with TestClient(app) as c:
        auth = app.state.auth
        admin = auth.issue_admin()
        code = c.post("/v1/devices/pair/start", headers={"Authorization": f"Bearer {admin}"}).json()["code"]
        phone = c.post("/v1/devices/pair", json={"code": code, "device_id": "phone-T"}).json()["token"]
        H = {"Authorization": f"Bearer {phone}"}

        check(c.post("/v1/files", files={"file": ("r.docx", docx("x"))}).status_code == 401,
              "upload needs a signed-in device")
        r = c.post("/v1/files", headers=H, files={"file": ("Hiring Portal.docx", docx("Recruiters post jobs"))})
        check(r.status_code == 200 and r.json()["chars"] > 0, "a Word document uploads and its text is read")
        fid = r.json()["id"]
        r = c.post("/v1/files", headers=H, files={"file": ("tool.exe", b"MZ...")})
        check(r.status_code == 422, "programs can't be uploaded")
        r = c.get(f"/v1/files/{fid}", headers=H)
        check(r.status_code == 200 and r.content == docx("Recruiters post jobs"), "the PC can download it")
        check(c.get("/v1/files/../../etc", headers=H).status_code == 404
              and c.get("/v1/files/short", headers=H).status_code == 404, "bad ids -> 404")

        r = c.post("/v1/tasks", headers=H, json={"prompt": "build this", "target": "desktop", "files": [fid]})
        check(r.status_code == 409 and "PC isn't connected" in r.json()["detail"],
              "PC offline -> a clear message, nothing started")

        app.state.devices._sessions["desktop-test"] = FakePC()
        try:
            r = c.post("/v1/tasks", headers=H, json={"prompt": "build this", "target": "desktop",
                                                     "files": [fid]})
            check(r.status_code == 200, "PC online -> the task starts")
            t = c.get(f"/v1/tasks/{r.json()['task_id']}", headers=H).json()
            check(t["device_id"] == "desktop-test" and t["owner"] == "phone-T",
                  "it runs on the PC and the phone owns it (sees it, answers it)")
            check("Recruiters post jobs" in t["prompt"] and f"upload:{fid}" in t["prompt"],
                  "the document's text and its upload id are in the task")
            r = c.post("/v1/tasks", headers=H, json={"prompt": "x", "target": "desktop",
                                                     "files": ["A" * 24]})
            check(r.status_code == 404, "an unknown/expired upload is refused")

            # Progress of a long job: only from the PC the task runs on, live + when reopened.
            from app.agent.state import Task
            tk = app.state.store.create(Task(prompt="b", owner="phone-T", device_id="desktop-B",
                                             executor="desktop"))

            def token(did):
                cd = c.post("/v1/devices/pair/start",
                            headers={"Authorization": f"Bearer {admin}"}).json()["code"]
                return c.post("/v1/devices/pair", json={"code": cd, "device_id": did}).json()["token"]
            tb, tc = token("desktop-B"), token("desktop-C")
            with c.websocket_connect("/ws/events", headers=H) as ev, \
                    c.websocket_connect("/ws/device/desktop-C",
                                        headers={"Authorization": f"Bearer {tc}"}) as wc, \
                    c.websocket_connect("/ws/device/desktop-B",
                                        headers={"Authorization": f"Bearer {tb}"}) as wb:
                import time
                wc.send_json({"type": "tool_progress", "task_id": tk.id, "text": "fake"})
                time.sleep(0.3)
                for i in range(7):
                    wb.send_json({"type": "tool_progress", "task_id": tk.id, "text": f"step {i}",
                                  "track": {"stages": ["Build", "Check"], "at": 1, "files": 3,
                                            "detail": "x" * 999, "evil": "<script>"}
                                  if i == 6 else None})
                while True:
                    e = ev.receive_json()
                    if e["task_id"] == tk.id:
                        break
                check(e["kind"] == "progress" and e["detail"] == "step 0",
                      "the phone gets the PC's steps live; another PC can't post to the task")
                time.sleep(0.3)
            v = c.get(f"/v1/tasks/{tk.id}", headers=H).json()
            check(v["progress"] == [f"step {i}" for i in range(2, 7)],
                  "opened later, the app gets the latest five")
            tr = v["track"]
            check(tr["stages"] == ["Build", "Check"] and tr["at"] == 1 and tr["files"] == 3
                  and len(tr["detail"]) == 200 and "evil" not in tr,
                  "and how far it is (stages checked and bounded)")
            plain = app.state.store.create(Task(prompt="p", owner="phone-T", plan=["a", "b"]))
            check(c.get(f"/v1/tasks/{plain.id}", headers=H).json()["track"]["stages"] == ["a", "b"],
                  "any other task: its plan is the tracker")
        finally:
            app.state.devices._sessions.pop("desktop-test", None)
    print(f"\nFILES TO PC PASS  ({PASS} checks)")


if __name__ == "__main__":
    main()
