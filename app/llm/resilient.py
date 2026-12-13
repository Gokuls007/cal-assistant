"""Ride out free-tier rate limits: wait and retry, then fall back to other models.

Free model tiers allow only a few requests a minute, and one chat turn takes two or three
calls. Instead of showing "rate-limited" mid-conversation, this waits a few seconds and
tries again, then moves to the next model in LLM_FALLBACK_MODELS. Only failures marked
`retryable` are retried; a bad key or a rejected request fails straight away.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from app.llm.base import LLM, LLMError, LLMResponse, Message, TextCallback

log = logging.getLogger(__name__)

WAITS = (3.0, 8.0)  # seconds to wait before each retry on the same model


class ResilientLLM:
    """Wraps a primary model and optional fallbacks behind the same `LLM` interface."""

    def __init__(self, primary: LLM, fallbacks: list[LLM] | None = None, *,
                 waits: tuple[float, ...] = WAITS,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.chain = [primary, *(fallbacks or [])]
        self.waits = waits
        self.sleep = sleep
        self.active = primary  # the model that answered last, shown in /api/me

    @property
    def provider(self) -> str:
        return self.active.provider

    @property
    def model(self) -> str:
        return self.active.model

    async def complete(self, system: str, messages: list[Message], tools: list[dict[str, Any]],
                       on_text: TextCallback | None = None) -> LLMResponse:
        last: LLMError | None = None
        for llm in self.chain:
            for wait in (*self.waits, None):
                try:
                    response = await llm.complete(system, messages, tools, on_text)
                    self.active = llm
                    return response
                except LLMError as err:
                    if not err.retryable:
                        raise
                    last = err
                    if wait is None:
                        break
                    log.info("%s is busy; retrying in %.0f s", llm.model, wait)
                    await self.sleep(wait)
            log.warning("%s stayed rate-limited; trying the next model", llm.model)
        assert last is not None
        raise last
