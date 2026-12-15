"""Ride out free-tier rate limits: wait and retry, then fall back to other models.

Free model tiers allow only a few requests a minute, and one chat turn takes two or three
calls. Instead of showing "rate-limited" mid-conversation, this waits a few seconds and
tries again, then moves to the next model in LLM_FALLBACK_MODELS. A model that stayed
rate-limited is skipped for a minute, so the next calls in the same turn don't wait on it
again. Only failures marked `retryable` are retried; a bad key or a rejected request fails
straight away.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

from app.llm.base import LLM, LLMError, LLMResponse, Message, TextCallback

log = logging.getLogger(__name__)

WAITS = (3.0, 8.0)  # seconds to wait before each retry on the same model
COOLDOWN = 60.0  # seconds to skip a model that stayed rate-limited


class ResilientLLM:
    """Wraps a primary model and optional fallbacks behind the same `LLM` interface."""

    def __init__(self, primary: LLM, fallbacks: list[LLM] | None = None, *,
                 waits: tuple[float, ...] = WAITS,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 cooldown: float = COOLDOWN, clock: Callable[[], float] = time.monotonic) -> None:
        self.chain = [primary, *(fallbacks or [])]
        self.waits = waits
        self.sleep = sleep
        self.cooldown = cooldown
        self.clock = clock
        self.cool_until: dict[int, float] = {}  # chain index -> when it may be tried again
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
        now = self.clock()
        ready = [i for i in range(len(self.chain)) if self.cool_until.get(i, 0.0) <= now]
        cooling = [i for i in range(len(self.chain)) if i not in ready]
        for i in ready + cooling:  # cooling models still get a turn if nothing else answers
            llm = self.chain[i]
            waits = self.waits if i in ready else ()  # a cooling model gets one quick try
            for wait in (*waits, None):
                try:
                    response = await llm.complete(system, messages, tools, on_text)
                    self.active = llm
                    self.cool_until.pop(i, None)
                    return response
                except LLMError as err:
                    if not err.retryable:
                        raise
                    last = err
                    if wait is None or err.slow:  # a timeout: move on rather than wait on it again
                        break
                    log.info("%s is busy; retrying in %.0f s", llm.model, wait)
                    await self.sleep(wait)
            if len(self.chain) > 1:
                self.cool_until[i] = self.clock() + self.cooldown
                log.warning("%s stayed rate-limited; trying the next model", llm.model)
        assert last is not None
        raise last
