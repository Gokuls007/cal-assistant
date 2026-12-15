"""HTTP routes and SSE streams, with a mocked cal.com and the scripted FakeLLM."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.llm.base import LLMError
from app.main import Runtime, _BrokenLLM, create_app, sse_frame
from app.tools import UIEvent
from tests.conftest import booking_json
from tests.test_agent import FakeLLM, bookings_route, say, use
from tests.test_tools_actions import MARCO, NOW, api, priya  # noqa: F401  (api is a fixture)


def settings() -> Settings:
    return Settings(cal_api_key="cal_test_key", _env_file=None)  # never read the real .env


def runtime(cal, *script, llm=None) -> Runtime:
    return Runtime(settings(), cal, llm or FakeLLM(*script), now_fn=lambda: NOW)


@pytest.fixture
def http():
    clients: list[httpx.AsyncClient] = []

    def make(rt: Runtime) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(rt)), base_url="http://test")
        clients.append(client)
        return client

    yield make


def frames(text: str) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        kind, data = None, None
        for line in block.split("\n"):
            if line.startswith("event:"):
                kind = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
        if kind:
            out.append((kind, data))
    return out


def types(fs) -> list[str]:
    return [k for k, _ in fs]


def of(fs, kind) -> list[dict[str, Any]]:
    return [d for k, d in fs if k == kind]


# ---------------------------------------------------------------- pages and JSON


def test_sse_frame_is_one_json_line() -> None:
    frame = sse_frame(UIEvent("text", {"delta": "a\nb ✓"}))
    assert frame == 'event: text\ndata: {"delta": "a\\nb ✓"}\n\n'


async def test_index_serves_the_ui(api, cal, http) -> None:
    res = await http(runtime(cal)).get("/")
    assert res.status_code == 200
    assert "/static/app.js" in res.text and "Cal assistant" in res.text
    js = await http(runtime(cal)).get("/static/app.js")
    assert js.status_code == 200 and "text/event-stream" not in js.headers["content-type"]


async def test_me(api, cal, http) -> None:
    res = await http(runtime(cal)).get("/api/me")
    assert res.status_code == 200
    me = res.json()
    assert me["username"] == "gokul" and me["time_zone"] == "America/New_York" and me["tz_abbr"] == "EST"
    assert [t["id"] for t in me["event_types"]] == [123, 456, 789]
    assert me["llm"] == {"provider": "fake", "model": "fake-1", "error": None}
    assert me["default_mode"] == "fun"


async def test_me_reports_a_rejected_cal_key(mock_api, cal, http) -> None:
    mock_api.get("/me").respond(401, json={"status": "error", "error": {"code": "UNAUTHORIZED", "message": "bad key"}})
    res = await http(runtime(cal)).get("/api/me")
    assert res.status_code == 502
    assert "key" in res.json()["error"].lower()


async def test_upcoming_groups_live_meetings(api, cal, http) -> None:
    ended = booking_json("old", title="Earlier today", start="2026-12-14T14:00:00Z", end="2026-12-14T14:30:00Z")
    gone = booking_json("cx", title="Cancelled thing", status="cancelled", start="2026-12-15T15:00:00Z", end="2026-12-15T15:30:00Z")
    demo = booking_json("d1", title="Product demo", start="2026-12-15T21:00:00Z", end="2026-12-15T21:30:00Z")
    route = bookings_route(api, ended, MARCO, gone, demo)
    res = await http(runtime(cal)).get("/api/upcoming")
    assert res.status_code == 200
    data = res.json()
    assert data["count"] == 2
    assert [g["label"] for g in data["groups"]] == ["Today · Mon, Dec 14", "Tomorrow · Tue, Dec 15"]
    assert data["groups"][0]["items"][0]["ref"] == "Sync with Marco on Dec 14 at 3:00 PM"
    assert data["briefing"]["lines"][0] == "1 meeting left today, next at 3:00 PM."  # the 9 AM one is over
    query = route.calls.last.request.url.params
    assert query["afterStart"].startswith("2026-12-14T05:00:00")  # start of today, for the briefing
    assert query["beforeEnd"].startswith("2026-12-28T05:00:00")  # end of the 14th local day


# ---------------------------------------------------------------- chat streams


async def test_chat_streams_events_in_order(api, cal, http) -> None:
    bookings_route(api, booking_json("d1", title="Product demo", start="2026-12-15T21:00:00Z", end="2026-12-15T21:30:00Z"))
    rt = runtime(cal, use("list_bookings", start_date="2026-12-15"), say("One meeting tomorrow."))
    res = await http(rt).post("/api/chat", json={"session_id": "s1", "message": "What's on tomorrow?", "mode": "focused"})
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/event-stream")
    fs = frames(res.text)
    assert types(fs) == ["status", "bookings", "status", "text", "suggest", "done"]
    assert of(fs, "status")[1]["state"] == "done"
    assert "Voice (Focused mode)" in rt.llm.calls[0][0]


async def test_switching_mode_changes_only_the_next_reply(api, cal, http) -> None:
    rt = runtime(cal, say("Hi there."), say("Hello."), say("Hey."))
    client = http(rt)
    for mode in ("fun", "focused", "nonsense"):
        await client.post("/api/chat", json={"session_id": "s1", "message": "hi", "mode": mode})
    voices = ["Voice (Fun mode)" in s for s, _ in rt.llm.calls]
    assert voices == [True, False, True]  # unknown values fall back to the default
    assert len(rt.llm.calls[2][1]) == 5  # same session: history kept across the switch


async def test_ref_reaches_the_model(api, cal, http) -> None:
    rt = runtime(cal, say("Which time?"))
    await http(rt).post("/api/chat", json={"session_id": "s1", "message": "Move Sync with Marco on Dec 14 at 3:00 PM",
                                           "ref": "bk1"})
    sent = rt.llm.calls[0][1][-1].content
    assert "uid bk1" in sent


async def test_empty_message_is_rejected(api, cal, http) -> None:
    res = await http(runtime(cal)).post("/api/chat", json={"session_id": "s1", "message": "   "})
    assert res.status_code == 400


async def test_confirm_and_double_click(api, cal, http) -> None:
    rt = runtime(cal, use("propose_booking", **priya()), say("Card's up."), say("Booked!"))
    client = http(rt)
    fs = frames((await client.post("/api/chat", json={"session_id": "s1", "message": "Book Priya Thu 2:30"})).text)
    card = of(fs, "confirm")[0]
    assert card["action_id"] == "a1" and card["confirm_label"]
    assert not api.create.called

    fs = frames((await client.post("/api/actions/a1/confirm", json={"session_id": "s1"})).text)
    assert types(fs)[:4] == ["status", "status", "action_update", "refresh_upcoming"]
    assert of(fs, "action_update")[0]["badge"] == ["ok", "Booked"]
    assert types(fs)[-1] == "done" and "text" in types(fs)
    assert api.create.call_count == 1

    fs = frames((await client.post("/api/actions/a1/confirm", json={"session_id": "s1"})).text)
    assert "action_update" not in types(fs) and types(fs)[-1] == "done"
    assert api.create.call_count == 1  # ran exactly once


async def test_confirm_from_another_session_finds_nothing(api, cal, http) -> None:
    rt = runtime(cal, use("propose_booking", **priya()), say("Card's up."))
    client = http(rt)
    await client.post("/api/chat", json={"session_id": "s1", "message": "Book Priya Thu 2:30"})
    fs = frames((await client.post("/api/actions/a1/confirm", json={"session_id": "other"})).text)
    assert types(fs) == ["error", "done"]
    assert not api.create.called


async def test_dismiss(api, cal, http) -> None:
    rt = runtime(cal, use("propose_booking", **priya()), say("Card's up."), say("Okay, what should change?"))
    client = http(rt)
    await client.post("/api/chat", json={"session_id": "s1", "message": "Book Priya Thu 2:30"})
    fs = frames((await client.post("/api/actions/a1/dismiss", json={"session_id": "s1"})).text)
    assert of(fs, "action_update")[0]["badge"] == ["mute", "Not booked"]
    assert types(fs)[-1] == "done"
    assert not api.create.called


# ---------------------------------------------------------------- failures


async def test_llm_error_becomes_an_error_event(api, cal, http) -> None:
    rt = runtime(cal, LLMError("The Anthropic account is out of credits."))
    fs = frames((await http(rt).post("/api/chat", json={"session_id": "s1", "message": "hi"})).text)
    assert types(fs) == ["error", "done"]
    assert "credits" in of(fs, "error")[0]["message"]
    assert rt.sessions.get("s1").history == []  # a retry won't send the message twice


async def test_missing_llm_key_still_serves_the_page(api, cal, http) -> None:
    rt = runtime(cal, llm=_BrokenLLM("Set ANTHROPIC_API_KEY or OPENAI_API_KEY in .env."))
    rt.llm_error = rt.llm.reason
    client = http(rt)
    me = (await client.get("/api/me")).json()
    assert me["llm"]["error"].startswith("Set ANTHROPIC_API_KEY")
    fs = frames((await client.post("/api/chat", json={"session_id": "s1", "message": "hi"})).text)
    assert types(fs) == ["error", "done"]


async def test_a_crash_still_ends_the_stream(api, cal, http, monkeypatch) -> None:
    rt = runtime(cal)

    async def boom(*args, **kwargs):
        raise RuntimeError("bug")

    monkeypatch.setattr(rt.agent, "chat", boom)
    fs = frames((await http(rt).post("/api/chat", json={"session_id": "s1", "message": "hi"})).text)
    assert types(fs) == ["error", "done"]
