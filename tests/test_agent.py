"""The agent loop with a scripted FakeLLM and a respx-mocked cal.com.

Same fixed clock and fixtures as test_tools_actions: Mon 2026-12-14 10:02 AM New York.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import httpx

from app.agent import STUCK_REPLY, Agent
from app.llm.base import LLMError, LLMResponse, Message, ToolCall
from app.prompts import build_system_prompt
from app.sessions import Session, trim_history
from app.timeutil import TimeFmt, zone
from tests.conftest import booking_json
from tests.test_tools_actions import MARCO, NOW, api, priya, slots_json  # noqa: F401  (api is a fixture)


def say(text: str) -> LLMResponse:
    return LLMResponse(Message(role="assistant", content=text), "end")


def use(name: str, **args: Any) -> LLMResponse:
    use.n += 1  # type: ignore[attr-defined]
    return LLMResponse(Message(role="assistant", tool_calls=[ToolCall(id=f"c{use.n}", name=name, arguments=args)]),  # type: ignore[attr-defined]
                       "tool_use")


use.n = 0  # type: ignore[attr-defined]


class FakeLLM:
    """Returns scripted responses in order and records what it was sent."""

    provider, model = "fake", "fake-1"

    def __init__(self, *script: LLMResponse | Exception) -> None:
        self.script = list(script)
        self.calls: list[tuple[str, list[Message]]] = []

    def add(self, *script: LLMResponse | Exception) -> None:
        self.script.extend(script)

    async def complete(self, system, messages, tools, on_text=None) -> LLMResponse:
        self.calls.append((system, copy.deepcopy(messages)))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        if on_text and step.message.content and len(self.calls) % 2:  # stream some replies, not others
            await on_text(step.message.content)
        return copy.deepcopy(step)


class Events(list):
    async def __call__(self, event) -> None:
        self.append(event)

    def types(self) -> list[str]:
        return [e.type for e in self]

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [e.data for e in self if e.type == kind]

    def text(self) -> str:
        return "".join(d.get("delta") or d.get("text", "") for d in self.of("text"))


def make(cal, *script) -> tuple[Agent, FakeLLM, Session]:
    llm = FakeLLM(*script)
    return Agent(llm, cal, now_fn=lambda: NOW), llm, Session(id="s")


def bookings_route(api, *items: dict) -> Any:
    return api.get("/bookings").respond(200, json={"status": "success", "data": list(items),
                                                   "pagination": {"hasNextPage": False}})


# ---------------------------------------------------------------- the four flows


async def test_view_tomorrow(api, cal) -> None:
    demo = booking_json("d1", title="Product demo", start="2026-12-15T21:00:00Z", end="2026-12-15T21:30:00Z")
    bookings_route(api, demo)
    agent, llm, session = make(cal, use("list_bookings", start_date="2026-12-15"), say("One meeting tomorrow."))
    ev = Events()
    await agent.chat(session, "What's on my calendar tomorrow?", ev)
    assert ev.types() == ["status", "bookings", "status", "text", "suggest", "done"]
    assert ev.of("status")[0] == {"id": "t1-1", "text": "Checking Tue, Dec 15", "state": "running"}
    assert ev.of("status")[1]["state"] == "done"
    assert ev.of("bookings")[0]["groups"][0]["label"] == "Tomorrow · Tue, Dec 15"
    system = llm.calls[0][0]
    assert "Tue 2026-12-15  tomorrow" in system and "id 123: 30 min meeting, 30 min" in system


async def test_book_flow_end_to_end(api, cal) -> None:
    agent, llm, session = make(
        cal,
        use("find_available_slots", event_type_id=123, date="2026-12-17", from_time="12:00", to_time="17:00"),
        say("Thursday afternoon is wide open. Pick a time, and send me their name and email."),
    )
    ev = Events()
    await agent.chat(session, "Book a 30-min intro with a candidate Thursday afternoon", ev)
    assert ev.types() == ["status", "slots", "status", "text", "done"]

    llm.add(use("propose_booking", **priya()), say("Card's up."))
    ev = Events()
    await agent.chat(session, "Thu, Dec 17 at 2:30 PM. Priya Raman, priya@raman.dev", ev)
    assert "confirm" in ev.types() and api.create.call_count == 0

    llm.add(use("confirm_action", action_id="a1"), say("Booked. Priya gets an invite."))
    ev = Events()
    await agent.chat(session, "yes, book it", ev)
    assert api.create.call_count == 1
    assert ev.of("action_update")[0]["badge"] == ["ok", "Booked"]
    assert ev.types()[-3:] == ["status", "text", "done"] and "refresh_upcoming" in ev.types()


async def test_move_flow_with_button(api, cal) -> None:
    bookings_route(api, MARCO)
    api.slots.return_value = httpx.Response(200, json=slots_json("2026-12-14", ["15:30", "16:30"]))
    agent, llm, session = make(
        cal,
        use("list_bookings", start_date="2026-12-14", show_to_user=False),
        use("find_available_slots", event_type_id=123, date="2026-12-14", from_time="15:30",
            reschedule_booking_uid="bk1"),
        say("Your 3pm with Marco can move to any of these."),
    )
    ev = Events()
    await agent.chat(session, "Move my 3pm to later today", ev)
    assert ev.types() == ["status", "status", "status", "slots", "status", "text", "done"]  # lookup is silent
    assert ev.of("status")[0]["text"] == "Finding the meeting"

    llm.add(use("propose_reschedule", booking_uid="bk1", date="2026-12-14", time="16:30"), say("Confirm on the card."))
    await agent.chat(session, "Mon, Dec 14 at 4:30 PM", Events())

    llm.add(say("Done. Marco's 3pm is now a 4:30pm."))
    ev = Events()
    await agent.confirm(session, "a1", ev)
    assert api.move.call_count == 1
    assert json.loads(api.move.calls.last.request.content)["rescheduledBy"] == "me@example.com"
    assert ev.types() == ["status", "status", "action_update", "refresh_upcoming", "text", "done"]
    note = llm.calls[-1][1][-1]
    assert note.role == "user" and note.content.startswith("(App note") and "Action a1 done" in note.content

    ev = Events()  # a second click does nothing and calls no model
    calls = len(llm.calls)
    await agent.confirm(session, "a1", ev)
    assert api.move.call_count == 1 and len(llm.calls) == calls and ev.types()[-1] == "done"


async def test_cancel_flow_with_reason(api, cal) -> None:
    agent, llm, session = make(
        cal,
        use("propose_cancel", booking_uid="bk1", reason="They asked to push to January"),
        say("Card's up."),
        say("Cancelled. Marco gets January."),
    )
    ev = Events()
    await agent.chat(session, "Cancel my sync with Marco, they asked to push to January", ev, ref="bk1")
    card = ev.of("confirm")[0]
    assert card["danger"] and card["rows"][-1] == ["Reason", "They asked to push to January"]
    assert "uid bk1" in llm.calls[0][1][-1].content  # the ref reaches the model
    await agent.confirm(session, "a1", Events())
    assert json.loads(api.cancel.calls.last.request.content) == {"cancellationReason": "They asked to push to January"}


async def test_dismiss(api, cal) -> None:
    agent, llm, session = make(cal, use("propose_cancel", booking_uid="bk1"), say("Card's up."), say("Kept."))
    await agent.chat(session, "cancel the marco sync", Events())
    ev = Events()
    await agent.dismiss(session, "a1", ev)
    assert ev.of("action_update")[0]["badge"] == ["mute", "No change"]
    assert "dismissed action a1" in llm.calls[-1][1][-1].content
    await agent.confirm(session, "a1", Events())
    assert api.cancel.call_count == 0


# ---------------------------------------------------------------- the gate inside the loop


async def test_model_cannot_confirm_its_own_proposal(api, cal) -> None:
    agent, llm, session = make(cal, use("propose_booking", **priya()), use("confirm_action", action_id="a1"),
                               say("Card's up."))
    await agent.chat(session, "Book Priya Thu 2:30", Events())
    assert api.create.call_count == 0
    result = json.loads(llm.calls[-1][1][-1].content)
    assert result["ok"] is False and "hasn't confirmed" in result["message"]


async def test_model_cannot_confirm_during_button_reply(api, cal) -> None:
    # Turn 1 proposes a booking (a1), turn 2 a cancel (a2). Dismissing a2 makes the model reply;
    # even though a1 is from an earlier turn, that reply must not be able to approve it.
    agent, llm, session = make(cal, use("propose_booking", **priya()), say("Card's up."),
                               use("propose_cancel", booking_uid="bk1"), say("Card's up."),
                               use("confirm_action", action_id="a1"), say("Okay."))
    await agent.chat(session, "Book Priya Thu 2:30", Events())
    await agent.chat(session, "also cancel the Marco sync", Events())
    await agent.dismiss(session, "a2", Events())
    assert api.create.call_count == 0 and session.actions.get("a1").state == "pending"
    assert "only the user can approve" in llm.calls[-1][1][-1].content


# ---------------------------------------------------------------- loop limits and errors


async def test_loop_stops_after_eight_rounds(api, cal) -> None:
    agent, llm, session = make(cal, *[use("get_event_types") for _ in range(8)])
    ev = Events()
    await agent.chat(session, "loop forever", ev)
    assert len(llm.calls) == 8 and ev.of("text")[-1]["text"] == STUCK_REPLY
    assert session.history[-1].content == STUCK_REPLY


async def test_tool_errors_reach_the_model(api, cal) -> None:
    agent, llm, session = make(cal, use("propose_booking", **priya(attendee_email="nope")), say("What's her email?"))
    ev = Events()
    await agent.chat(session, "book priya", ev)
    last = llm.calls[-1][1][-1]
    assert last.role == "tool" and last.is_error and "valid email" in json.loads(last.content)["error"]
    assert ev.of("status")[-1]["state"] == "error"


async def test_bad_tool_arguments_are_returned_not_run(api, cal) -> None:
    bad = LLMResponse(Message(role="assistant", tool_calls=[
        ToolCall(id="x", name="propose_booking", arguments={}, parse_error="arguments were not valid JSON")]), "tool_use")
    agent, llm, session = make(cal, bad, say("Sorry, retrying."))
    await agent.chat(session, "book", Events())
    assert "not valid JSON" in llm.calls[-1][1][-1].content and api.create.call_count == 0


async def test_llm_error_becomes_error_event(api, cal) -> None:
    agent, llm, session = make(cal, LLMError("The model is rate-limited right now."))
    ev = Events()
    await agent.chat(session, "hi", ev)
    assert ev.types() == ["error", "done"] and "rate-limited" in ev.of("error")[0]["message"]


async def test_calcom_down_becomes_error_event(cal, mock_api) -> None:
    mock_api.get("/me").respond(503, json={"status": "error"})
    agent, llm, session = make(cal)
    ev = Events()
    await agent.chat(session, "hi", ev)
    assert ev.types() == ["error", "done"] and llm.calls == []


async def test_refusal_gets_a_polite_reply(api, cal) -> None:
    agent, llm, session = make(cal, LLMResponse(Message(role="assistant"), "refusal"))
    ev = Events()
    await agent.chat(session, "something off-limits", ev)
    assert "can't help" in ev.text()


async def test_streamed_text_is_not_sent_twice(api, cal) -> None:
    agent, llm, session = make(cal, say("Hello there."))  # first call streams
    ev = Events()
    await agent.chat(session, "hi", ev)
    assert ev.of("text") == [{"delta": "Hello there."}]


# ---------------------------------------------------------------- prompt and history


def test_prompt_modes_change_only_the_voice(api) -> None:
    from app.calcom import parse_event_type, parse_profile
    from tests.test_tools_actions import EVENT_TYPES, ME

    profile, types = parse_profile(ME), [parse_event_type(t) for t in EVENT_TYPES]
    fmt = TimeFmt(zone("America/New_York"))
    fun = build_system_prompt(profile, fmt, NOW, types, "fun")
    focused = build_system_prompt(profile, fmt, NOW, types, "focused")
    shared_fun, voice_fun = fun.split("Voice (Fun mode)")
    shared_focused, voice_focused = focused.split("Voice (Focused mode)")
    assert shared_fun == shared_focused
    assert "Now: Mon 2026-12-14 10:02 (America/New_York, EST)" in fun
    assert "id 456: Flexible chat, 30 min (also 15, 60 min)" in fun
    assert "No jokes" in voice_focused and "dry sense of humor" in voice_fun


def test_trim_history_cuts_at_a_user_message() -> None:
    history = []
    for i in range(30):
        history += [Message(role="user", content=f"u{i}"),
                    Message(role="assistant", tool_calls=[ToolCall(id=f"c{i}", name="x", arguments={})]),
                    Message(role="tool", content="{}", tool_call_id=f"c{i}")]
    trim_history(history, limit=40)
    assert len(history) <= 40 and history[0].role == "user"
    assert history[-1].role == "tool"
