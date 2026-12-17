"""
LLM router — hybrid. With ANTHROPIC_API_KEY: Claude (Sonnet) first for the agent's
thinking (complete / complete_json / complete_json_think), Groq for the fast path (voice
brain, intent, queries, compaction) and as Claude's fallback. Without it: Groq first.
Heuristic mock as the last-resort fallback.

Gemini is only used if explicitly enabled (USE_GEMINI=true); by default it is OFF because
its free tier is too slow for a real-time per-step action loop. The agent runs on Groq's
fast gpt-oss model, reading the screen from the accessibility tree + OCR (no LLM vision).
"""
from __future__ import annotations

import logging

from ..config import Settings
from .base import LLMError, LLMProvider, extract_json
from .claude_provider import ClaudeProvider
from .gemini_provider import GeminiProvider
from .groq_provider import GroqProvider
from .mock_provider import MockProvider

log = logging.getLogger("agent.llm")


class LLMRouter(LLMProvider):
    name = "router"

    def __init__(self, settings: Settings):
        self.chain: list[LLMProvider] = []        # capable model: per-step action loop
        self.fast_chain: list[LLMProvider] = []   # cheaper model: intent + planning
        self.think_chain: list[LLMProvider] = []  # plans / replans / research
        self.think_effort = settings.anthropic_think_effort
        if settings.has_anthropic:
            claude = ClaudeProvider(settings.anthropic_api_key, settings.anthropic_model,
                                    settings.anthropic_effort, settings.anthropic_fallbacks)
            self.chain.append(claude)
            self.think_chain.append(claude)
        self.look_chain: list[LLMProvider] = []   # per-step screen description (vision)
        if settings.has_anthropic and settings.anthropic_look_model.strip():
            # No server-side fallback here: a plain call (Haiku has no fallback option).
            self.look_chain.append(ClaudeProvider(settings.anthropic_api_key,
                                                  settings.anthropic_look_model.strip(),
                                                  "low", False))
        if settings.has_groq:
            self.chain.append(GroqProvider(settings.groq_api_key, settings.groq_model,
                                           settings.groq_vision_model))
            self.fast_chain.append(GroqProvider(settings.groq_api_key, settings.groq_fast_model,
                                                settings.groq_vision_model,
                                                reasoning_effort=settings.fast_reasoning_effort))
        if settings.has_gemini and settings.use_gemini:
            gem = GeminiProvider(settings.gemini_api_key, settings.gemini_model)
            self.chain.append(gem)
            self.fast_chain.append(gem)
        self.think_chain.extend(p for p in self.fast_chain if p not in self.think_chain)
        self.chain.append(MockProvider())       # never fully down
        self.fast_chain.append(MockProvider())
        self.think_chain.append(MockProvider())
        log.info("LLM chain: %s | fast: %s | think: %s",
                 " -> ".join(p.name for p in self.chain),
                 " -> ".join(p.name for p in self.fast_chain),
                 " -> ".join(p.name for p in self.think_chain))

    @property
    def active(self) -> str:
        return self.chain[0].name if self.chain else "none"

    async def _run(self, chain: list[LLMProvider], system: str, user: str, **kw) -> str:
        last: Exception | None = None
        effort = kw.pop("reasoning_effort", None)
        claude_effort = kw.pop("claude_effort", "")
        # real_only: never answer with the heuristic mock when a real model is configured
        # (live: one Groq json_validate_failed made the MOCK pick the agent's next step —
        # "No actionable control found" -> ask_user, and the research task hung).
        if kw.pop("real_only", False) and any(not isinstance(p, MockProvider) for p in chain):
            chain = [p for p in chain if not isinstance(p, MockProvider)]
        for provider in chain:
            # A real model gets one retry: its failures are mostly transient (a malformed
            # JSON generation, a 5xx, a timeout) and the next sample is usually fine.
            for attempt in range(1 if isinstance(provider, MockProvider) else 2):
                try:
                    if effort and isinstance(provider, GroqProvider):
                        return await provider.complete(system, user, reasoning_effort=effort, **kw)
                    if isinstance(provider, ClaudeProvider):
                        return await provider.complete(system, user,
                                                       reasoning_effort=claude_effort, **kw)
                    return await provider.complete(system, user, **kw)
                except LLMError as e:
                    last = e
                    log.warning("provider %s failed (attempt %d): %s", provider.name,
                                attempt + 1, e)
                    if getattr(e, "__class__", None).__name__ == "FinalLLMError":
                        break                       # refusal / bad key: next provider
        raise LLMError(f"All providers failed: {last}")

    async def complete(self, system: str, user: str, **kw) -> str:
        return await self._run(self.chain, system, user, **kw)

    async def complete_json(self, system: str, user: str, **kw) -> dict:
        return extract_json(await self._run(self.chain, system, user, json_mode=True, **kw))

    # Screen description: the look model if set, then the main chain as fallback.
    async def complete_json_look(self, system: str, user: str, **kw) -> dict:
        chain = self.look_chain + [p for p in self.chain if p not in self.look_chain]
        return extract_json(await self._run(chain, system, user, json_mode=True, **kw))

    # Cheaper model path for the simpler structured calls (intent, queries, compaction).
    async def complete_json_fast(self, system: str, user: str, **kw) -> dict:
        return extract_json(await self._run(self.fast_chain, system, user, json_mode=True, **kw))

    # Groq chain at THINKING effort/budget (research guide when RESEARCH_ON_FAST): depth
    # without spending Claude credits on a how-to write-up.
    async def complete_json_think_fast(self, system: str, user: str, **kw) -> dict:
        from ..config import get_settings
        s = get_settings()
        kw["max_tokens"] = max(int(kw.get("max_tokens") or 0), s.think_max_tokens)
        kw.setdefault("reasoning_effort", s.think_reasoning_effort)
        return extract_json(await self._run(self.fast_chain, system, user, json_mode=True, **kw))

    # THINKING path: research, planning, replanning, playbooks — the calls where depth pays.
    # Same gpt-oss model at a higher reasoning effort (low effort there was backwards: the
    # agent's hardest decisions got the least thought). Hidden reasoning tokens count
    # against max_tokens, so the budget is raised to match.
    async def complete_json_think(self, system: str, user: str, **kw) -> dict:
        from ..config import get_settings
        s = get_settings()
        kw["max_tokens"] = max(int(kw.get("max_tokens") or 0), s.think_max_tokens)
        kw.setdefault("reasoning_effort", s.think_reasoning_effort)
        kw.setdefault("claude_effort", self.think_effort)
        return extract_json(await self._run(self.think_chain, system, user, json_mode=True, **kw))
