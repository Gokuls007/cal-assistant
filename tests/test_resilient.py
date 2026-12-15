"""Rate-limit retries and model fallback."""

from __future__ import annotations

import pytest

from app.config import Settings
from app.llm import create_llm
from app.llm.base import LLMError
from app.llm.resilient import ResilientLLM
from tests.test_agent import FakeLLM, say

BUSY = LLMError("The model is rate-limited right now.", retryable=True)


def named(model: str, *script) -> FakeLLM:
    llm = FakeLLM(*script)
    llm.model = model
    return llm


async def test_waits_and_retries_the_same_model(sleeper):
    primary = named("a", BUSY, say("hi"))
    llm = ResilientLLM(primary, [named("b", say("from b"))], waits=(3, 8), sleep=sleeper)
    assert (await llm.complete("s", [], [])).message.content == "hi"
    assert sleeper.calls == [3] and llm.model == "a"


async def test_falls_back_when_the_primary_stays_busy(sleeper):
    backup = named("b", say("from b"))
    llm = ResilientLLM(named("a", BUSY, BUSY, BUSY), [backup], waits=(3, 8), sleep=sleeper)
    assert (await llm.complete("s", [], [])).message.content == "from b"
    assert sleeper.calls == [3, 8] and llm.model == "b"


async def test_gives_up_with_the_last_error_when_all_are_busy(sleeper):
    llm = ResilientLLM(named("a", BUSY, BUSY), [named("b", BUSY, BUSY)], waits=(1,), sleep=sleeper)
    with pytest.raises(LLMError) as err:
        await llm.complete("s", [], [])
    assert err.value.retryable and sleeper.calls == [1, 1]


async def test_does_not_retry_errors_that_wont_pass(sleeper):
    backup = named("b", say("never"))
    llm = ResilientLLM(named("a", LLMError("The API key was rejected.")), [backup], sleep=sleeper)
    with pytest.raises(LLMError):
        await llm.complete("s", [], [])
    assert sleeper.calls == [] and backup.calls == []


def test_factory_builds_the_fallback_chain():
    settings = Settings(cal_api_key="cal_test_key", llm_provider="openai", openai_api_key="sk-test",
                        openai_base_url="https://example.invalid/v1", llm_model="m1",
                        llm_fallback_models=" m2, m1 ,m2,, m3", _env_file=None)
    llm = create_llm(settings)
    assert isinstance(llm, ResilientLLM)
    assert [x.model for x in llm.chain] == ["m1", "m2", "m3"] and llm.model == "m1" and llm.provider == "openai"


async def test_a_model_that_stayed_busy_is_skipped_for_a_while(sleeper):
    clock = [100.0]
    primary = named("a", BUSY, BUSY, BUSY, say("a is back"))
    backup = named("b", say("b1"), say("b2"))
    llm = ResilientLLM(primary, [backup], waits=(3, 8), sleep=sleeper, cooldown=60, clock=lambda: clock[0])
    assert (await llm.complete("s", [], [])).message.content == "b1"
    assert (await llm.complete("s", [], [])).message.content == "b2"  # straight to b: no new waits on a
    assert sleeper.calls == [3, 8] and len(primary.calls) == 3
    clock[0] += 61
    assert (await llm.complete("s", [], [])).message.content == "a is back" and llm.model == "a"


async def test_a_timeout_moves_straight_to_the_next_model(sleeper):
    slow = LLMError("The model took too long to answer.", slow=True)
    llm = ResilientLLM(named("a", slow), [named("b", say("from b"))], waits=(3, 8), sleep=sleeper)
    assert (await llm.complete("s", [], [])).message.content == "from b"
    assert sleeper.calls == []
