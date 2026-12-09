"""Owner sign-in for the apps: /v1/auth/login + /v1/auth/logout.

    python -m tests.test_login
"""
from __future__ import annotations

import os

from app.auth.manager import check_password, hash_password

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    assert cond, f"FAIL: {label}"
    PASS += 1
    print(f"PASS {label}")


def main() -> None:
    h = hash_password("correct horse battery")
    check(h.startswith("scrypt:") and "correct" not in h
          and check_password("correct horse battery", h) and not check_password("wrong", h),
          "password stored only as a salted scrypt hash")
    check(hash_password("same password!") != hash_password("same password!"),
          "every hash has its own salt")

    os.environ.update({"AUTH_SECRET": "t" * 48, "OWNER_USERNAME": "Gowrav",
                       "OWNER_PASSWORD_HASH": h, "DATABASE_URL": "", "REDIS_URL": ""})
    from app.config import get_settings
    get_settings.cache_clear()
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as cl:
        url = "/v1/auth/login"
        r = cl.post(url, json={"username": "gowrav", "password": "correct horse battery",
                               "device_id": "desktop-test"})
        check(r.status_code == 200 and r.json()["token"] and r.json()["expires_in"] == 30 * 86400,
              "right username (any case) + password -> a 30-day session for this device")
        tok = {"Authorization": "Bearer " + r.json()["token"]}
        check(cl.get("/v1/tasks", headers=tok).status_code == 200, "the session token works")
        bad_user = cl.post(url, json={"username": "someone", "password": "correct horse battery",
                                      "device_id": "x1"})
        bad_pw = cl.post(url, json={"username": "gowrav", "password": "nope", "device_id": "x1"})
        check(bad_user.status_code == bad_pw.status_code == 401
              and bad_user.json()["detail"] == bad_pw.json()["detail"],
              "wrong username and wrong password look the same (no hint which)")
        check(cl.post(url, json={"username": "gowrav", "password": "correct horse battery",
                                 "device_id": "admin"}).status_code == 401,
              "reserved device ids can't be claimed by signing in")
        check(cl.post("/v1/auth/logout", headers=tok).status_code == 200
              and cl.get("/v1/tasks", headers=tok).status_code == 401,
              "sign out: the token stops working at once")
        for _ in range(10):
            cl.post(url, json={"username": "gowrav", "password": "guess", "device_id": "x2"})
        r = cl.post(url, json={"username": "gowrav", "password": "correct horse battery",
                               "device_id": "desktop-test"})
        check(r.status_code == 429, "10 wrong passwords lock sign-in (15 min), even for the right one")
    print(f"\nLOGIN PASS  ({PASS} checks)")


if __name__ == "__main__":
    main()
