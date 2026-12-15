"""The MCP server: same tools and checks as the chat, and nothing written without approval."""

from __future__ import annotations

import json
from typing import Any

import mcp_types as types
import pytest
from mcp import Client

from app.mcp_server import build_server
from evals.fake_cal import FakeCal
from evals.scenarios import NOW

BOOK = {"event_type_id": 123, "date": "2026-12-16", "time": "09:00", "attendee_name": "Jo Lee",
        "attendee_email": "jo@example.com"}


def answer(action: str, confirm: bool = True):
    seen: list[str] = []

    async def callback(context: Any, params: types.ElicitRequestParams) -> types.ElicitResult:
        seen.append(params.message)
        return types.ElicitResult(action=action, content={"confirm": confirm} if action == "accept" else None)

    callback.seen = seen  # type: ignore[attr-defined]
    return callback


async def call(client: Client, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    result = await client.call_tool(name, args or {})
    return json.loads(result.content[0].text)


async def test_lists_the_tools_without_chat_only_switches():
    async with Client(build_server(FakeCal(), now_fn=lambda: NOW)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert "get_calendar_context" in tools and "confirm_action" in tools
    assert "show_to_user" not in tools["list_bookings"].input_schema["properties"]
    assert tools["list_bookings"].annotations.read_only_hint
    assert tools["confirm_action"].annotations.destructive_hint
    assert "confirm card" not in tools["propose_cancel"].description


async def test_context_gives_date_timezone_and_event_types():
    async with Client(build_server(FakeCal(), now_fn=lambda: NOW)) as client:
        out = await call(client, "get_calendar_context")
    assert out["timezone"] == "America/New_York" and out["name"] == "Alex Kim"
    assert "Tue 2026-12-15  tomorrow" in out["dates"]
    assert [e["id"] for e in out["event_types"]] == [123, 456, 789]


async def test_reads_return_data_not_screen_notes():
    async with Client(build_server(FakeCal(), now_fn=lambda: NOW)) as client:
        out = await call(client, "list_bookings", {"start_date": "2026-12-16"})
    assert [b["uid"] for b in out["bookings"]] == ["bk_dana", "bk_sam"]
    assert "note" not in out


async def test_propose_writes_nothing_and_returns_details():
    cal = FakeCal()
    async with Client(build_server(cal, now_fn=lambda: NOW)) as client:
        out = await call(client, "propose_booking", BOOK)
    assert out["status"] == "awaiting_confirmation" and out["details"]["Type"] == "Intro call"
    assert "say yes" in out["note"] and cal.writes == []


@pytest.mark.parametrize("mode", ["legacy", "auto"])  # server-to-client request, then input-required rounds
async def test_elicitation_accept_books(mode):
    cal, approve = FakeCal(), answer("accept")
    async with Client(build_server(cal, now_fn=lambda: NOW), elicitation_callback=approve, mode=mode) as client:
        action = (await call(client, "propose_booking", BOOK))["action_id"]
        out = await call(client, "confirm_action", {"action_id": action})
    assert out["ok"] and out["state"] == "done"
    assert [w["op"] for w in cal.writes] == ["book"] and cal.writes[0]["email"] == "jo@example.com"
    assert "Book this meeting?" in approve.seen[0] and "Jo Lee" in approve.seen[0]


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_elicitation_decline_changes_nothing(mode):
    for callback in (answer("decline"), answer("accept", confirm=False), answer("cancel")):
        cal = FakeCal()
        async with Client(build_server(cal, now_fn=lambda: NOW), elicitation_callback=callback, mode=mode) as client:
            action = (await call(client, "propose_cancel", {"booking_uid": "bk_dana"}))["action_id"]
            out = await call(client, "confirm_action", {"action_id": action})
            again = await call(client, "confirm_action", {"action_id": action})
        assert not out["ok"] and out["state"] == "dismissed" and cal.writes == []
        assert "already dismissed" in again["error"]


async def test_confirm_runs_once_and_unknown_ids_fail():
    cal = FakeCal()
    async with Client(build_server(cal, now_fn=lambda: NOW)) as client:
        assert "no action" in (await call(client, "confirm_action", {"action_id": "a9"}))["error"]
        action = (await call(client, "propose_cancel", {"booking_uid": "bk_dana"}))["action_id"]
        first = await call(client, "confirm_action", {"action_id": action})
        second = await call(client, "confirm_action", {"action_id": action})
    assert first["ok"] and "already done" in second["error"]
    assert [w["op"] for w in cal.writes] == ["cancel"]


async def test_draft_returns_the_email_text():
    async with Client(build_server(FakeCal(), now_fn=lambda: NOW)) as client:
        out = await call(client, "draft_times_email", {"attendee_name": "priya", "event_type_id": 123,
                                                       "start_date": "2026-12-15"})
    assert out["email"]["body"].startswith("Hi Priya,") and "Nothing was booked" in out["note"]


async def test_taken_slot_is_refused_with_alternatives():
    cal = FakeCal()
    async with Client(build_server(cal, now_fn=lambda: NOW)) as client:
        out = await call(client, "propose_booking", {**BOOK, "date": "2026-12-16", "time": "11:00"})
    assert "error" in out and out.get("alternatives") and "note" not in out and cal.writes == []
