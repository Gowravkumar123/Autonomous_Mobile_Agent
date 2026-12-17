"""Claude provider (Anthropic SDK) — the agent's thinking: step decisions, planning,
research answers, drafting. Groq keeps voice and the simple, high-volume calls.

Kept cheap on purpose:
  * the system prompt is cached (cache_control on the system block): the action prompt is
    large and identical every step, so repeat steps pay ~10% for it;
  * effort "low" by default (thinking only as much as the step needs), "medium" for the
    thinking path (plans, replans) — set ANTHROPIC_EFFORT / ANTHROPIC_THINK_EFFORT;
  * no sampling parameters (current Claude models reject non-default temperature).
A refusal or API failure raises LLMError, so the router falls back to Groq.
"""
from __future__ import annotations

import logging

from .base import LLMError, LLMProvider


class FinalLLMError(LLMError):
    """Retrying the same provider won't help (refusal, bad key): go to the next one."""

log = logging.getLogger("agent.llm.claude")

JSON_ONLY = ("\n\nReply with ONLY the JSON object described above — no prose, no markdown "
             "fences.")
_EFFORTS = ("low", "medium", "high", "xhigh", "max")


class ClaudeProvider(LLMProvider):
    name = "claude"

    def __init__(self, api_key: str, model: str, effort: str = "low",
                 fallbacks: bool = True):
        import anthropic
        self._anthropic = anthropic
        self.client = anthropic.AsyncAnthropic(api_key=api_key, timeout=90.0, max_retries=2)
        self.model = model
        self.effort = effort if effort in _EFFORTS else "low"
        self.fallbacks = fallbacks

    async def complete(self, system: str, user: str, *, temperature: float = 0.2,
                       max_tokens: int = 1024, json_mode: bool = False,
                       image_b64: str | None = None, reasoning_effort: str = "") -> str:
        from .. import observability as obs
        a = self._anthropic
        effort = reasoning_effort if reasoning_effort in _EFFORTS else self.effort
        # Callers size max_tokens for answers alone; thinking shares the budget here. A
        # higher cap costs nothing unless used, and running out truncates the answer.
        cap = min(max(int(max_tokens or 1024) * 2, 4096), 16000)
        content: list[dict] = []
        if image_b64:
            content.append({"type": "image", "source": {"type": "base64",
                                                        "media_type": "image/jpeg",
                                                        "data": image_b64}})
        content.append({"type": "text", "text": user})
        kw: dict = dict(
            model=self.model, max_tokens=cap,
            system=[{"type": "text", "text": system + (JSON_ONLY if json_mode else ""),
                     "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": content}],
            output_config={"effort": effort},
        )
        with obs.span("llm.chat", **{"gen_ai.system": "anthropic",
                                     "gen_ai.operation.name": "chat",
                                     "gen_ai.request.model": self.model,
                                     "gen_ai.request.max_tokens": cap,
                                     "llm.vision": bool(image_b64), "llm.effort": effort}) as sp:
            obs.content(sp, "input.value", f"{system}\n\n{user}")
            try:
                if self.fallbacks:
                    # A safety decline is re-run on a fallback model inside the same call.
                    resp = await self.client.beta.messages.create(
                        betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kw)
                else:
                    resp = await self.client.messages.create(**kw)
            except a.BadRequestError as e:
                if self.fallbacks and "fallback" in str(e).lower():
                    self.fallbacks = False         # account without the beta: plain calls
                    return await self.complete(system, user, max_tokens=max_tokens,
                                               json_mode=json_mode, image_b64=image_b64,
                                               reasoning_effort=reasoning_effort)
                raise LLMError(f"claude bad request: {str(e)[:300]}") from e
            except a.AuthenticationError as e:
                raise FinalLLMError("claude: invalid ANTHROPIC_API_KEY") from e
            except a.RateLimitError as e:
                raise LLMError("claude: rate limited") from e
            except a.APIStatusError as e:
                raise LLMError(f"claude API error {e.status_code}") from e
            except a.APIConnectionError as e:
                raise LLMError("claude: network error") from e
            u = resp.usage
            cached = int(getattr(u, "cache_read_input_tokens", 0) or 0)
            written = int(getattr(u, "cache_creation_input_tokens", 0) or 0)
            obs.record_llm(self.model, int(u.input_tokens or 0) + cached + written,
                           int(u.output_tokens or 0), 0)
            obs.set_attrs(sp, **{"gen_ai.usage.input_tokens": int(u.input_tokens or 0),
                                 "gen_ai.usage.output_tokens": int(u.output_tokens or 0),
                                 "llm.cache_read_tokens": cached,
                                 "llm.cache_write_tokens": written,
                                 "llm.stop_reason": resp.stop_reason or ""})
            if resp.stop_reason == "refusal":
                raise FinalLLMError("claude declined this request")
            text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
            if not text.strip():
                raise LLMError(f"claude returned no text (stop: {resp.stop_reason})")
            obs.content(sp, "output.value", text)
            return text
