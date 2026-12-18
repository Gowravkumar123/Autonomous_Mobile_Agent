"""Hybrid LLM routing: Claude (Sonnet) for the agent's thinking, Groq for voice/simple
calls and as Claude's fallback. No network: both providers are faked.

    cd backend && PYTHONPATH=. .venv/Scripts/python.exe tests/test_hybrid_llm.py
"""
from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import Settings                    # noqa: E402
from app.llm.base import LLMError                  # noqa: E402
from app.llm.claude_provider import ClaudeProvider  # noqa: E402
from app.llm.groq_provider import GroqProvider     # noqa: E402
from app.llm.router import LLMRouter               # noqa: E402

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    if not cond:
        print("FAIL", label)
        raise SystemExit(1)
    PASS += 1
    print("PASS", label)


class FakeMessages:
    def __init__(self, sent: list, reply=None, error=None):
        self.sent, self.reply, self.error = sent, reply, error

    async def create(self, **kw):
        self.sent.append(kw)
        if self.error:
            raise self.error
        return self.reply or SimpleNamespace(
            stop_reason="end_turn",
            content=[SimpleNamespace(type="thinking", thinking=""),
                     SimpleNamespace(type="text", text='{"who": "claude"}')],
            usage=SimpleNamespace(input_tokens=50, output_tokens=10,
                                  cache_read_input_tokens=900, cache_creation_input_tokens=0))


def fake_claude(router: LLMRouter, sent: list, **kw) -> ClaudeProvider:
    c = next(p for p in router.chain if isinstance(p, ClaudeProvider))
    msgs = FakeMessages(sent, **kw)
    c.client = SimpleNamespace(messages=msgs, beta=SimpleNamespace(messages=msgs))
    return c


def fake_groq(router: LLMRouter, calls: list) -> None:
    async def complete(self, system, user, **kw):
        calls.append((self.model, kw))
        return '{"who": "groq"}'
    for chain in (router.chain, router.fast_chain, router.think_chain):
        for p in chain:
            if isinstance(p, GroqProvider):
                p.complete = complete.__get__(p)


async def main() -> None:
    # Without an Anthropic key: Groq everywhere, as before.
    r0 = LLMRouter(Settings(groq_api_key="g", anthropic_api_key="", gemini_api_key=""))
    check(r0.active == "groq" and not any(isinstance(p, ClaudeProvider) for p in r0.think_chain),
          "no ANTHROPIC_API_KEY: Groq stays first (unchanged behaviour)")

    off = LLMRouter(Settings(groq_api_key="g", anthropic_api_key="a", gemini_api_key=""))
    check([p.name for p in off.chain] == ["groq", "mock"] and not off.look_chain
          and not any(isinstance(p, ClaudeProvider) for p in off.think_chain + off.fast_chain),
          "key set but USE_CLAUDE off (the default): Groq only, Claude never called")

    r = LLMRouter(Settings(groq_api_key="g", anthropic_api_key="a", gemini_api_key="", use_claude=True))
    check([p.name for p in r.chain] == ["claude", "groq", "mock"]
          and [p.name for p in r.fast_chain] == ["groq", "mock"]
          and [p.name for p in r.think_chain] == ["claude", "groq", "mock"],
          f"hybrid chains: main/think = Claude -> Groq, fast (voice, intent) = Groq "
          f"({[p.name for p in r.chain]}, {[p.name for p in r.fast_chain]})")
    sent, groq = [], []
    fake_claude(r, sent)
    fake_groq(r, groq)

    out = await r.complete_json("ACTION SYSTEM", "screen...", temperature=0.2, max_tokens=900)
    k = sent[-1]
    check(out == {"who": "claude"} and k["model"] == "claude-sonnet-5-5"
          and "temperature" not in k and k["output_config"] == {"effort": "low"}
          and k["system"][0]["cache_control"] == {"type": "ephemeral"}
          and "ONLY the JSON" in k["system"][0]["text"] and k["max_tokens"] >= 4096
          and k.get("fallbacks") == "default" and not groq,
          "step decision -> Claude Sonnet: cached system prompt, low effort, no temperature, "
          "room for thinking, server-side fallback")
    await r.complete_json_think("PLAN SYSTEM", "plan it", max_tokens=800)
    check(sent[-1]["output_config"] == {"effort": "medium"} and not groq,
          "plans/replans -> Claude at medium effort")
    out = await r.complete_json_fast("INTENT", "play a song", max_tokens=200)
    check(out == {"who": "groq"} and len(sent) == 2 and groq,
          "fast path (intent, voice brain, queries) -> Groq only")

    await r.complete_json("ACTION SYSTEM", "screen", image_b64="AAAA")
    blocks = sent[-1]["messages"][0]["content"]
    check(blocks[0]["type"] == "image" and blocks[0]["source"]["data"] == "AAAA"
          and blocks[1]["type"] == "text", "screenshots go to Claude as an image block")

    # Claude down / declining -> Groq answers instead.
    r2 = LLMRouter(Settings(groq_api_key="g", anthropic_api_key="a", gemini_api_key="", use_claude=True))
    sent2, groq2 = [], []
    refusal = SimpleNamespace(stop_reason="refusal", content=[], usage=SimpleNamespace(
        input_tokens=1, output_tokens=0, cache_read_input_tokens=0, cache_creation_input_tokens=0))
    fake_claude(r2, sent2, reply=refusal)
    fake_groq(r2, groq2)
    out = await r2.complete_json("S", "u")
    check(out == {"who": "groq"} and sent2 and groq2, "a Claude refusal/failure falls back to Groq")
    try:
        await ClaudeProvider.complete(next(p for p in r2.chain if isinstance(p, ClaudeProvider)),
                                      "S", "u")
        check(False, "refusal raises")
    except LLMError:
        check(True, "a refusal is an LLMError (never treated as an answer)")
    print(f"\nHYBRID LLM PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
