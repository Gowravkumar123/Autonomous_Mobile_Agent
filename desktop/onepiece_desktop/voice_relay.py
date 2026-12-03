"""
Voice relay: the Zoro window's microphone <-> the server's voice session.

The window (sandboxed, no server credentials) streams 20 ms PCM16/16 kHz mic frames to the
engine over the local link; the engine — which holds the device token — forwards them to
the server's `/v1/voice/{session}` WebSocket and relays the server's speech frames and JSON
events back. The server does speech detection, Whisper, the task, approvals and replies:
the SAME voice pipeline the phone uses, with the same safety (a spoken "yes" never approves
a payment).

The wake word runs locally in the window (Vosk, offline): nothing is streamed until the
user says "Hey Zoro" or presses the talk shortcut, and the window stops the stream again
when the conversation goes quiet.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger("onepiece.voice")

FRAME_BYTES = 640                      # 20 ms of PCM16 mono at 16 kHz


def session_id(device_id: str) -> str:
    """One ongoing conversation per desktop (reconnects continue it)."""
    sid = re.sub(r"[^A-Za-z0-9_-]", "-", f"desk-{device_id or 'local'}")
    return sid[:64]


class VoiceRelay:
    def __init__(self, server: str, token: str, device_id: str,
                 to_ui: Callable[[Any], Awaitable[None]],
                 on_event: Optional[Callable[[dict], Awaitable[None]]] = None,
                 connect=None):
        self.url = (server.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
                    + f"/v1/voice/{session_id(device_id)}?mode=duplex")
        self.token = token
        self.to_ui = to_ui                 # bytes (speech) or dict (event) -> the window
        self.on_event = on_event           # engine hook (e.g. follow a voice-started task)
        self._connect = connect
        self.ws = None
        self._reader: asyncio.Task | None = None

    @property
    def live(self) -> bool:
        return self.ws is not None

    async def start(self) -> None:
        if self.ws is not None:
            return
        connect = self._connect
        if connect is None:
            import websockets
            connect = websockets.connect
        self.ws = await connect(self.url,
                                additional_headers={"Authorization": f"Bearer {self.token}"},
                                max_size=2 ** 20)
        self._reader = asyncio.create_task(self._read())
        log.info("voice stream open")

    async def _read(self) -> None:
        ws = self.ws
        try:
            async for msg in ws:
                if isinstance(msg, (bytes, bytearray)):
                    await self.to_ui(bytes(msg))
                    continue
                try:
                    ev = json.loads(msg)
                except ValueError:
                    continue
                await self.to_ui({"type": "voice", "event": ev})
                if self.on_event is not None:
                    try:
                        await self.on_event(ev)
                    except Exception:
                        log.exception("voice event hook failed")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.info("voice stream ended: %s", e)
        finally:
            if self.ws is ws:
                self.ws = None
                await self.to_ui({"type": "voice", "event": {"type": "closed"}})

    async def audio(self, frame: bytes) -> None:
        """Mic audio from the window. Dropped unless a stream is open (wake word first)."""
        if self.ws is None or not frame or len(frame) % 2:
            return
        try:
            await self.ws.send(frame)
        except Exception as e:
            log.info("voice send failed: %s", e)

    async def control(self, msg: dict) -> None:
        """playback / interrupt / ptt / text / local_prompt / follow -> the voice session."""
        if self.ws is None or msg.get("type") not in ("playback", "interrupt", "ptt", "text",
                                                          "local_prompt", "follow", "engaged"):
            return
        try:
            await self.ws.send(json.dumps(msg))
        except Exception as e:
            log.info("voice control failed: %s", e)

    async def stop(self) -> None:
        ws, self.ws = self.ws, None
        if self._reader is not None:
            self._reader.cancel()
            self._reader = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
            await self.to_ui({"type": "voice", "event": {"type": "closed"}})
