"""
Authentication & device pairing (blueprint: API gateway & identity, device pairing).

Two kinds of signed tokens (HS256 JWT, key = AUTH_SECRET):
  - admin  : you / CLI / dashboard. Full access. Revoke by rotating AUTH_SECRET.
  - device : one paired phone, bound to its device_id. Can drive only its own socket and
             its own tasks. Revocable individually; re-pairing invalidates the old token.

Pairing: an admin asks for a short-lived 6-digit code; the phone submits it once and gets
its device token. Codes expire after 5 minutes and are single-use; 20 failed attempts in
10 minutes lock pairing entirely (brute-force guard: 1M codes vs ~20 guesses).

The device registry lives in Postgres when available (authoritative: a device token must
match the registry's current jti and not be revoked). Without a DB, device tokens are
checked by signature only, so a restart doesn't strand the phone.
"""
from __future__ import annotations

import hmac
import logging
import secrets
import time
import uuid
from dataclasses import dataclass, field

import jwt

log = logging.getLogger("agent.auth")

ALG = "HS256"
ISSUER = "onepiece"
PAIR_TTL_S = 300
PAIR_LOCK_FAILS = 20           # failed attempts (any code) ...
PAIR_LOCK_WINDOW_S = 600       # ... within this window locks pairing


LOGIN_LOCK_FAILS = 10          # failed sign-ins ...
LOGIN_LOCK_WINDOW_S = 900      # ... within 15 minutes lock sign-in for the rest of it


class AuthError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Owner password (scrypt; only the hash is ever stored)
# --------------------------------------------------------------------------- #
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 15, 8, 1


def hash_password(password: str) -> str:
    """'scrypt:N:r:p:<salt>:<hash>' (base64url) — safe to keep in .env."""
    import base64
    import hashlib
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
                        maxmem=64 * 1024 * 1024, dklen=32)
    b = lambda x: base64.urlsafe_b64encode(x).decode().rstrip("=")   # noqa: E731
    return f"scrypt:{_SCRYPT_N}:{_SCRYPT_R}:{_SCRYPT_P}:{b(salt)}:{b(dk)}"


def check_password(password: str, stored: str) -> bool:
    import base64
    import hashlib
    try:
        kind, n, r, p, salt, want = stored.strip().split(":")
        if kind != "scrypt":
            return False
        unb = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))   # noqa: E731
        dk = hashlib.scrypt(password.encode(), salt=unb(salt), n=int(n), r=int(r), p=int(p),
                            maxmem=64 * 1024 * 1024, dklen=32)
        return hmac.compare_digest(dk, unb(want))
    except (ValueError, TypeError):
        return False


@dataclass(frozen=True)
class Principal:
    sub: str           # "admin" or a device_id
    scope: str         # "admin" | "device"
    jti: str = ""

    @property
    def is_admin(self) -> bool:
        return self.scope == "admin"

    def owns_device(self, device_id: str) -> bool:
        return self.is_admin or (self.scope == "device" and self.sub == device_id)


@dataclass
class _Device:
    device_id: str
    jti: str
    revoked: bool = False
    paired_at: float = field(default_factory=time.time)


class AuthManager:
    def __init__(self, secret: str, db=None, token_days: int = 365):
        self.secret = (secret or "").strip()
        self.db = db
        self.token_days = token_days
        self._devices: dict[str, _Device] = {}
        from ..kv import MemoryKV
        self.kv = MemoryKV()          # replaced by the shared KV (Redis) when configured

    @property
    def enabled(self) -> bool:
        return bool(self.secret)

    @property
    def registry_authoritative(self) -> bool:
        return bool(self.db and getattr(self.db, "ok", False))

    # ------------------------------------------------------------------ #
    # tokens
    # ------------------------------------------------------------------ #
    def _issue(self, sub: str, scope: str, days: int | None = None) -> tuple[str, str]:
        jti = uuid.uuid4().hex
        now = int(time.time())
        claims = {"iss": ISSUER, "sub": sub, "scope": scope, "iat": now, "jti": jti,
                  "exp": now + int((days or self.token_days) * 86400)}
        return jwt.encode(claims, self.secret, algorithm=ALG), jti

    def issue_admin(self, days: int | None = None) -> str:
        if not self.enabled:
            raise AuthError("AUTH_SECRET is not set")
        return self._issue("admin", "admin", days)[0]

    def verify(self, token: str) -> Principal:
        if not self.enabled:
            raise AuthError("auth disabled")
        try:
            # leeway: tokens minted on another machine (admin CLI, a second worker) were
            # intermittently rejected as "not yet valid" over a ~1 s clock difference.
            c = jwt.decode(token, self.secret, algorithms=[ALG], issuer=ISSUER, leeway=30,
                           options={"require": ["exp", "sub", "scope", "jti"]})
        except jwt.ExpiredSignatureError:
            raise AuthError("token expired")
        except jwt.PyJWTError:
            raise AuthError("invalid token")
        scope = c.get("scope")
        if scope == "admin":
            return Principal("admin", "admin", c["jti"])
        if scope == "device":
            dev = self._devices.get(c["sub"])
            if dev is not None:
                # Known device: must be the CURRENT token (re-pairing replaces it) and live.
                if dev.revoked or not hmac.compare_digest(dev.jti, c["jti"]):
                    raise AuthError("device token revoked or superseded")
            elif self.registry_authoritative:
                raise AuthError("device not paired")
            # (no DB and unknown device, e.g. after a restart: signature is enough)
            return Principal(c["sub"], "device", c["jti"])
        raise AuthError("unknown scope")

    # ------------------------------------------------------------------ #
    # device registry
    # ------------------------------------------------------------------ #
    async def load(self) -> None:
        if not self.db:
            return
        try:
            for device_id, jti, revoked, paired_at in await self.db.load_devices():
                ts = paired_at.timestamp() if hasattr(paired_at, "timestamp") else time.time()
                self._devices[device_id] = _Device(device_id, jti, bool(revoked), ts)
            log.info("auth: %d paired device(s) loaded", len(self._devices))
        except Exception as e:
            log.warning("auth: could not load devices: %s", e)

    async def _register(self, device_id: str, days: int | None = None) -> str:
        token, jti = self._issue(device_id, "device", days)
        self._devices[device_id] = _Device(device_id, jti)
        if self.registry_authoritative:
            await self.db.upsert_device(device_id, jti)   # replaces (invalidates) any old token
        return token

    async def issue_device(self, device_id: str) -> str:
        """Admin-side direct issue (CLI / dashboard), same effect as a pairing."""
        if not self.enabled:
            raise AuthError("AUTH_SECRET is not set")
        return await self._register(device_id)

    async def revoke(self, device_id: str) -> bool:
        dev = self._devices.get(device_id)
        if dev is None:
            return False
        dev.revoked = True
        if self.registry_authoritative:
            await self.db.set_device_revoked(device_id, True)
        return True

    def list_devices(self) -> list[dict]:
        return [{"device_id": d.device_id, "revoked": d.revoked, "paired_at": d.paired_at}
                for d in sorted(self._devices.values(), key=lambda d: d.paired_at)]

    # ------------------------------------------------------------------ #
    # pairing
    # ------------------------------------------------------------------ #
    # Codes and the failure counter live in the KV (Redis when configured) so a code issued
    # by one worker can be redeemed on another — exactly once (atomic GETDEL) — and the
    # brute-force lock counts failures across ALL workers. Keys hold a hash, not the code.
    @staticmethod
    def _code_key(code: str) -> str:
        import hashlib
        return "pair:code:" + hashlib.sha256(code.encode()).hexdigest()

    async def start_pairing(self) -> tuple[str, int]:
        if not self.enabled:
            raise AuthError("AUTH_SECRET is not set")
        code = f"{secrets.randbelow(1_000_000):06d}"
        await self.kv.setex(self._code_key(code), "1", PAIR_TTL_S)
        return code, PAIR_TTL_S

    async def _locked(self) -> bool:
        return await self.kv.get_int("pair:fails") >= PAIR_LOCK_FAILS

    async def complete_pairing(self, code: str, device_id: str) -> str:
        if not self.enabled:
            raise AuthError("auth disabled")
        if await self._locked():
            raise AuthError("too many failed pairing attempts — try again later")
        device_id = (device_id or "").strip()
        if not device_id or len(device_id) > 80:
            raise AuthError("invalid device id")
        # Server-side executors register as browser-<task>/api-<task>; a paired device
        # claiming those ids could shadow a running task's session.
        if device_id.startswith(("browser-", "api-")) or device_id == "admin":
            raise AuthError("invalid device id (reserved prefix)")
        code = (code or "").strip()
        if not (len(code) == 6 and code.isdigit()) or \
                await self.kv.getdel(self._code_key(code)) is None:
            await self.kv.incr("pair:fails", PAIR_LOCK_WINDOW_S)
            raise AuthError("invalid or expired pairing code")
        token = await self._register(device_id)
        log.info("auth: paired device %s", device_id)
        return token

    # ------------------------------------------------------------------ #
    # owner sign-in (username + password -> a session token for this device)
    # ------------------------------------------------------------------ #
    async def login(self, username: str, password: str, device_id: str, *,
                    owner_username: str, owner_password_hash: str,
                    session_days: int = 30) -> str:
        """Sign the owner in on a device. Same token as pairing (bound to the device, can be
        revoked), but it expires after `session_days`. 10 failures in 15 min lock sign-in."""
        import asyncio
        if not self.enabled:
            raise AuthError("auth disabled")
        if not (owner_username and owner_password_hash):
            raise AuthError("sign-in is not set up on the server "
                            "(python -m app.auth.cli set-password <username>)")
        if await self.kv.get_int("login:fails") >= LOGIN_LOCK_FAILS:
            raise AuthError("too many failed sign-in attempts — try again in 15 minutes")
        device_id = (device_id or "").strip()
        if not device_id or len(device_id) > 80 or \
                device_id.startswith(("browser-", "api-")) or device_id == "admin":
            raise AuthError("invalid device id")
        # Always run the (slow) hash check, so a wrong username takes as long as a wrong
        # password — no hint about which one was wrong.
        ok_pw = await asyncio.get_running_loop().run_in_executor(
            None, check_password, password or "", owner_password_hash)
        ok_user = hmac.compare_digest((username or "").strip().lower().encode(),
                                      owner_username.strip().lower().encode())
        if not (ok_pw and ok_user):
            await self.kv.incr("login:fails", LOGIN_LOCK_WINDOW_S)
            log.warning("auth: failed sign-in for device %s", device_id)
            raise AuthError("wrong username or password")
        token = await self._register(device_id, days=session_days)
        log.info("auth: owner signed in on %s", device_id)
        return token
