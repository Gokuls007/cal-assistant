"""Ride out free-tier rate limits: wait and retry, then fall back to other models.

Free model tiers allow only a few requests a minute (and Gemini's only 20 a day), and one
chat turn takes two or three calls. Instead of showing "rate-limited" mid-conversation, a busy
model hands over to the next model in LLM_FALLBACK_MODELS straight away; only the last model
left gets a short wait and a retry. A busy model is skipped for a minute, or for as long as the
provider said to wait (a used-up daily quota means hours), so later turns don't try it again.
Only failures marked `retryable` move on; a bad key or a rejected request fails straight away.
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
MAX_COOLDOWN = 24 * 3600.0  # never skip a model for longer than a day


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
        order = ready + cooling  # cooling models still get a turn if nothing else answers
        for i in order:
            llm = self.chain[i]
            asked_to_wait: float | None = None
            # Waiting only pays off on the last model left; otherwise the next one is faster.
            waits = self.waits if i in ready and i == ready[-1] else ()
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
                    asked_to_wait = err.retry_after
                    long_wait = err.retry_after is not None and err.retry_after > max(self.waits, default=0)
                    if wait is None or err.slow or long_wait:  # no point waiting here: move on
                        break
                    log.info("%s is busy; retrying in %.0f s", llm.model, wait)
                    await self.sleep(wait)
            if len(self.chain) > 1:
                pause = min(max(self.cooldown, asked_to_wait or 0.0), MAX_COOLDOWN)
                self.cool_until[i] = self.clock() + pause
                log.warning("%s is rate-limited; skipping it for %s", llm.model,
                            f"{pause / 3600:.1f} h" if pause >= 3600 else f"{pause:.0f} s")
        assert last is not None
        raise last
