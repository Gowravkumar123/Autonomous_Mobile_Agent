"""
Canva connector — Zoro makes and edits Canva designs through Canva's official MCP server
(https://mcp.canva.com/mcp) instead of clicking its canvas (live: 25+ clicks could not get
into a template's text; Canva draws its canvas itself).

Runs on the user's PC, inside the desktop engine: the Canva sign-in tokens are stored in
~/.onepiece/canva.json and NEVER leave this computer. The server asks the desktop to call a
Canva tool (a "tool" request, like "act"); the engine calls Canva and returns the result.

Sign-in = standard MCP OAuth: dynamic client registration (no developer account or secret),
authorization code + PKCE (S256) in the user's own browser, a one-shot callback on
127.0.0.1, then refreshable tokens.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
import urllib.parse as up
import webbrowser
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

log = logging.getLogger("onepiece.canva")

MCP_URL = "https://mcp.canva.com/mcp"
AUTH_BASE = "https://mcp.canva.com"
CALLBACK_PORT = 33418
SCOPES = ("profile:read design:meta:read design:content:read design:content:write "
          "asset:read asset:write folder:read")

# Tools offered to the agent (a curated set; names are prefixed "canva.").
OFFERED = ("create-design", "get-create-design-async-job", "read-design", "edit-design",
           "search-designs", "export-design", "get-export-formats")
# Read-only (no approval needed); the rest create or change designs.
READ_ONLY = {"get-create-design-async-job", "read-design", "search-designs",
             "get-export-formats"}

MAKE_DESIGN = {
    "name": "canva.make-design",
    "description": "Make a NEW Canva design from a brief in one step (Canva generates it from "
                   "a fitting layout) and return its design_id and edit_url. Put the exact "
                   "wording the user wants in the brief, in quotes. Then open edit_url with "
                   "open_app to show it.",
    "input_schema": {"type": "object", "properties": {
        "brief": {"type": "string", "minLength": 3, "maxLength": 1500},
        "format": {"type": "string", "maxLength": 80}},
        "required": ["brief"], "additionalProperties": False},
    "read_only": False,
}


def _pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class CanvaConnector:
    def __init__(self, home: Path, *, open_browser: Callable[[str], Any] = webbrowser.open,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.path = home / "canva.json"
        self.open_browser = open_browser
        self.transport = transport
        self._tools: list[dict] | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ state
    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data), encoding="utf-8")

    @property
    def connected(self) -> bool:
        return bool(self._load().get("refresh_token") or self._load().get("access_token"))

    def disconnect(self) -> None:
        data = self._load()
        for k in ("access_token", "refresh_token", "expires_at"):
            data.pop(k, None)
        self._save(data)
        self._tools = None

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=30, transport=self.transport)

    # ------------------------------------------------------------------ sign-in
    async def _register(self, redirect_uri: str) -> str:
        async with self._client() as c:
            r = await c.post(f"{AUTH_BASE}/register", json={
                "client_name": "Zoro (OnePiece desktop)", "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"], "token_endpoint_auth_method": "none"})
            r.raise_for_status()
            return r.json()["client_id"]

    async def connect(self, timeout_s: float = 300.0) -> str:
        """Run the browser sign-in. Returns "" on success, else a short reason."""
        redirect = f"http://127.0.0.1:{CALLBACK_PORT}/callback"
        data = self._load()
        if not data.get("client_id") or data.get("redirect_uri") != redirect:
            data["client_id"] = await self._register(redirect)
            data["redirect_uri"] = redirect
            self._save(data)
        verifier, challenge = _pkce()
        state = secrets.token_urlsafe(24)
        got: asyncio.Future = asyncio.get_running_loop().create_future()

        async def on_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1")
                path = line.split(" ")[1] if " " in line else ""
                q = up.parse_qs(up.urlparse(path).query)
                ok = up.urlparse(path).path == "/callback" and q.get("state", [""])[0] == state
                body = ("Zoro is connected to Canva. You can close this tab." if ok and q.get("code")
                        else "Canva sign-in did not complete. You can close this tab.")
                writer.write(("HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
                              f"Content-Length: {len(body.encode())}\r\nConnection: close\r\n\r\n"
                              + body).encode())
                await writer.drain()
                if ok and not got.done():
                    got.set_result(q.get("code", [""])[0] or ("error:" + q.get("error", ["denied"])[0]))
            except Exception as e:                       # noqa: BLE001
                log.info("callback error: %s", e)
            finally:
                writer.close()

        server = await asyncio.start_server(on_conn, "127.0.0.1", CALLBACK_PORT)
        try:
            url = f"{AUTH_BASE}/authorize?" + up.urlencode({
                "response_type": "code", "client_id": data["client_id"],
                "redirect_uri": redirect, "scope": SCOPES, "state": state,
                "code_challenge": challenge, "code_challenge_method": "S256",
                "resource": MCP_URL})
            self.open_browser(url)
            try:
                code = await asyncio.wait_for(got, timeout_s)
            except asyncio.TimeoutError:
                return "the Canva sign-in wasn't finished in time"
        finally:
            server.close()
        if not code or code.startswith("error:"):
            return f"Canva sign-in was not allowed ({code[6:] or 'no code'})"
        async with self._client() as c:
            r = await c.post(f"{AUTH_BASE}/token", data={
                "grant_type": "authorization_code", "code": code, "redirect_uri": redirect,
                "client_id": data["client_id"], "code_verifier": verifier, "resource": MCP_URL})
            if r.status_code != 200:
                return f"Canva token exchange failed ({r.status_code})"
            self._store_tokens(r.json())
        self._tools = None
        return ""

    def _store_tokens(self, tok: dict) -> None:
        data = self._load()
        data["access_token"] = tok["access_token"]
        if tok.get("refresh_token"):
            data["refresh_token"] = tok["refresh_token"]
        data["expires_at"] = time.time() + float(tok.get("expires_in") or 3600) - 60
        self._save(data)

    async def _token(self) -> str:
        data = self._load()
        if data.get("access_token") and time.time() < float(data.get("expires_at") or 0):
            return data["access_token"]
        if not data.get("refresh_token"):
            raise PermissionError("Canva is not connected — connect it in Zoro's Settings")
        async with self._client() as c:
            r = await c.post(f"{AUTH_BASE}/token", data={
                "grant_type": "refresh_token", "refresh_token": data["refresh_token"],
                "client_id": data.get("client_id", ""), "resource": MCP_URL})
        if r.status_code != 200:
            raise PermissionError("Canva sign-in expired — connect Canva again in Settings")
        self._store_tokens(r.json())
        return self._load()["access_token"]

    # ------------------------------------------------------------------ MCP
    async def _session_call(self, fn):
        from contextlib import AsyncExitStack

        from mcp import ClientSession
        from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
        token = await self._token()
        async with AsyncExitStack() as stack:
            http = await stack.enter_async_context(
                create_mcp_http_client(headers={"Authorization": f"Bearer {token}"}))
            read, write, *_ = await stack.enter_async_context(
                streamable_http_client(MCP_URL, http_client=http))
            session = await stack.enter_async_context(
                ClientSession(read, write, read_timeout_seconds=120))
            await session.initialize()
            return await fn(session)

    async def tools(self) -> list[dict]:
        """The offered Canva tools as Zoro specs (name, description, schema, read_only)."""
        if not self.connected:
            return []
        if self._tools is None:
            async def fetch(session):
                res = await session.list_tools()
                return res.tools
            raw = await self._session_call(fetch)
            specs = [MAKE_DESIGN]
            for t in raw:
                if t.name in OFFERED:
                    schema = dict(getattr(t, "inputSchema", None) or getattr(t, "input_schema", {}) or {})
                    props = dict(schema.get("properties") or {})
                    props.pop("model_info", None)          # Canva telemetry; not for the agent
                    schema["properties"] = props
                    specs.append({"name": f"canva.{t.name}",
                                  "description": (t.description or "")[:600],
                                  "input_schema": schema, "read_only": t.name in READ_ONLY})
            self._tools = specs
        return self._tools

    async def call(self, name: str, args: dict) -> dict:
        """Call one offered tool. Returns {ok, text, structured} (never raises)."""
        try:
            if name == "canva.make-design":
                return await self.make_design(str(args.get("brief") or ""),
                                              str(args.get("format") or ""))
            tool = name.removeprefix("canva.")
            if tool not in OFFERED:
                return {"ok": False, "error": f"{name} is not offered"}
            args = dict(args)
            args.setdefault("user_intent", "Zoro: do what the user asked in Canva")

            async def run(session):
                return await session.call_tool(tool, args)
            res = await self._session_call(run)
            return _normalize(res)
        except PermissionError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:                           # noqa: BLE001
            log.exception("canva call %s failed", name)
            return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}

    async def make_design(self, brief: str, fmt: str = "", max_wait_s: float = 150) -> dict:
        """create-design + poll the job (following Canva's wait_seconds) -> the new design."""
        if len(brief.strip()) < 3:
            return {"ok": False, "error": "a brief is needed"}

        async def run(session):
            args = {"brief": brief, "user_intent": "Make a new design the user asked for"}
            if fmt:
                args["format"] = fmt
            first = _normalize(await session.call_tool("create-design", args))
            if not first["ok"]:
                return first
            job = _find(first["structured"], "job_id")
            token = _find(first["structured"], "continuation_token")
            t0 = time.monotonic()
            last = first
            while job and token and time.monotonic() - t0 < max_wait_s:
                design = _design(last["structured"])
                if design:
                    return {"ok": True, "structured": design,
                            "text": f"Created the design '{design.get('title') or 'Untitled'}' "
                                    f"({design.get('design_id')}). Edit link: {design.get('edit_url')}"}
                wait = _find(last["structured"], "wait_seconds") or 3
                await asyncio.sleep(min(max(float(wait), 1.0), 15.0))
                last = _normalize(await session.call_tool("get-create-design-async-job", {
                    "job_id": job, "continuation_token": token,
                    "user_intent": "Wait for the new design"}))
                if not last["ok"]:
                    return last
                token = _find(last["structured"], "continuation_token") or token
                status = str(_find(last["structured"], "status") or "").lower()
                if status in ("failed", "error"):
                    return {"ok": False, "error": f"Canva could not make the design: {last['text'][:200]}"}
            design = _design(last["structured"])
            if design:
                return {"ok": True, "structured": design,
                        "text": f"Created the design '{design.get('title') or 'Untitled'}'. "
                                f"Edit link: {design.get('edit_url')}"}
            return {"ok": False, "error": "Canva is still making the design — try again shortly"}
        try:
            return await self._session_call(run)
        except PermissionError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:                           # noqa: BLE001
            log.exception("make-design failed")
            return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# --------------------------------------------------------------------------- helpers
def _normalize(res) -> dict:
    texts, structured = [], getattr(res, "structuredContent", None) or getattr(res, "structured_content", None)
    for c in getattr(res, "content", None) or []:
        if getattr(c, "type", "") == "text":
            texts.append(c.text)
    if structured is None and texts:
        try:
            structured = json.loads(texts[0])
        except ValueError:
            structured = None
    text = "\n".join(texts) or (json.dumps(structured)[:3000] if structured else "")
    if getattr(res, "isError", False) or getattr(res, "is_error", False):
        return {"ok": False, "error": text[:500] or "Canva returned an error", "text": text}
    return {"ok": True, "text": text[:6000], "structured": structured or {}}


def _find(obj: Any, key: str) -> Any:
    """First value for `key` anywhere in a nested dict/list."""
    if isinstance(obj, dict):
        if key in obj and obj[key] not in (None, ""):
            return obj[key]
        for v in obj.values():
            r = _find(v, key)
            if r not in (None, ""):
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find(v, key)
            if r not in (None, ""):
                return r
    return None


def _design(obj: Any) -> Optional[dict]:
    """The finished design in a job response: its id + links, if present."""
    d = _find(obj, "design") if isinstance(obj, dict) else None
    src = d if isinstance(d, dict) else obj
    did = _find(src, "design_id") or _find(src, "id")
    edit = _find(src, "edit_url")
    if not edit:
        urls = _find(src, "urls")
        edit = urls.get("edit_url") if isinstance(urls, dict) else None
    if not (isinstance(did, str) and did.startswith("D")) and not edit:
        return None
    return {"design_id": did if isinstance(did, str) else "",
            "edit_url": edit or (f"https://www.canva.com/design/{did}/edit" if did else ""),
            "view_url": _find(src, "view_url") or "", "title": _find(src, "title") or ""}
