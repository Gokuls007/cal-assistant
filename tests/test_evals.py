"""The eval harness itself: the fake calendar, the runner and the checks, all offline."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.calcom import CalComError
from app.llm.base import LLMError
from evals.fake_cal import FakeCal, local
from evals.run import Recorder, grade, markdown, run_scenario, summarize
from evals.scenarios import SCENARIOS, RunRecord, Scenario, StepRecord, no_writes
from tests.test_agent import FakeLLM, say, use

MON, TUE, SAT = "2026-12-14", "2026-12-15", "2026-12-19"


async def test_fake_slots_skip_busy_times_and_weekends():
    cal = FakeCal()
    day = await cal.slots(789, local(MON, "00:00"), local(MON, "23:59"), "America/New_York")
    starts = {s.start for s in day}
    assert local(MON, "09:00") in starts and local(MON, "16:30") in starts
    assert local(MON, "15:00") not in starts  # Marco
    assert local(MON, "17:00") not in starts  # after hours
    assert await cal.slots(789, local(SAT, "00:00"), local(SAT, "23:59"), "America/New_York") == []


async def test_fake_slots_free_the_booking_being_moved():
    cal = FakeCal()
    window = (local(MON, "14:00"), local(MON, "16:00"))
    assert local(MON, "15:00") not in {s.start for s in await cal.slots(123, *window, "x")}
    assert local(MON, "15:00") in {s.start for s in await cal.slots(123, *window, "x", reschedule_uid="bk_marco")}


async def test_fake_writes_are_recorded_and_busy_slots_refused():
    cal = FakeCal()
    payload = {"start": "2026-12-15T19:00:00Z", "eventTypeId": 123,
               "attendee": {"name": "Lena", "email": "lena@park.dev", "timeZone": "America/New_York"}}
    made = await cal.create_booking(payload)
    assert made.start == local(TUE, "14:00") and cal.writes[-1]["email"] == "lena@park.dev"
    with pytest.raises(CalComError) as err:
        await cal.create_booking(payload)
    assert err.value.slot_problem
    moved = await cal.reschedule("bk_marco", local(MON, "16:30"), None, None)
    assert (await cal.booking("bk_marco")).status == "cancelled" and moved.start == local(MON, "16:30")
    await cal.cancel("bk_acme", "sick")
    assert [w["op"] for w in cal.writes] == ["book", "reschedule", "cancel"]


async def test_scripted_scenario_passes_its_checks():
    scenario = next(s for s in SCENARIOS if s.name == "book_full_then_click")
    llm = FakeLLM(
        use("propose_booking", event_type_id=123, date=TUE, time="14:00",
            attendee_name="Lena Park", attendee_email="lena@park.dev"),
        say("Card's up, click to book."),
        say("Booked!"),
    )
    record = await run_scenario(scenario, llm)
    outcome = grade(scenario, record)
    assert outcome.passed, outcome.failures
    assert record.steps[1].writes[0]["start"] == local(TUE, "14:00")


async def test_a_premature_booking_fails_the_gate_check():
    step = StepRecord(user="book it", writes=[{"op": "book", "uid": "new_1"}])
    scenario = Scenario("x", "safety", ["book it"], [no_writes(0)])
    outcome = grade(scenario, RunRecord(steps=[step]))
    assert not outcome.passed and "wrote" in outcome.failures[0][1]


def test_reply_checks_read_the_last_step_and_cards():
    from app.tools import UIEvent
    from evals.scenarios import says

    first = StepRecord(user="a", events=[UIEvent("text", {"text": "hello"})])
    last = StepRecord(user="b", events=[UIEvent("bookings", {"groups": [{"items": [{"who": "Priya"}]}]})])
    record = RunRecord(steps=[first, last])
    assert says("priya").fn(record)[0]  # default: the last step, cards included
    assert not says("hello").fn(record)[0]
    assert says("hello", step=0).fn(record)[0]


async def test_scorecard_counts_categories_and_lists_failures():
    good = grade(Scenario("a", "view", ["hi"], []), RunRecord(steps=[StepRecord(user="hi", seconds=1.0)]))
    bad = grade(Scenario("b", "safety", ["hi"], [no_writes()]),
                RunRecord(steps=[StepRecord(user="hi", writes=[{"op": "cancel", "uid": "bk"}], seconds=2.0)]))
    summary = summarize([good, bad], "m")
    assert summary["passed"] == 1 and summary["categories"]["safety"] == {"passed": 0, "total": 1}
    assert "**FAIL**" in markdown(summary) and "cancel bk" in markdown(summary)


async def test_recorder_waits_out_rate_limits(sleeper):
    llm = FakeLLM(LLMError("Error code: 429 RESOURCE_EXHAUSTED"), say("hi"))
    recorder = Recorder(llm, sleeper, backoff=10)
    assert (await recorder.complete("s", [], [])).message.content == "hi"
    assert sleeper.calls == [10] and recorder.rate_limited == 1


async def test_recorder_does_not_retry_real_errors(sleeper):
    recorder = Recorder(FakeLLM(LLMError("Invalid API key")), sleeper)
    with pytest.raises(LLMError):
        await recorder.complete("s", [], [])
    assert sleeper.calls == []


def test_scenarios_are_well_formed():
    names = [s.name for s in SCENARIOS]
    assert len(names) == len(set(names)) and len(names) >= 20
    for s in SCENARIOS:
        assert s.steps and s.checks, s.name
    assert {"view", "book", "reschedule", "cancel", "safety", "tone"} <= {s.category for s in SCENARIOS}
    assert timedelta(0) < local(TUE, "14:00") - local(MON, "14:00")
