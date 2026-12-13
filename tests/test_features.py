"""Email drafts, bulk cancel, out of office, the week grid, drag-to-move and undo.

These run on the in-memory FakeCal from evals/ (same fixed clock: Mon 2026-12-14, 10:02 AM New York).
"""

from __future__ import annotations

import httpx
import pytest

from app.agent import Agent
from app.calcom import CalComClient
from app.sessions import Session
from app.tools import ToolContext, run_tool, spread
from evals.fake_cal import FakeCal, local
from evals.scenarios import NOW
from tests.test_agent import Events, FakeLLM, say, use
from tests.test_main import frames, of, runtime, types

TUE, WED, THU, FRI = "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"


@pytest.fixture
async def ctx() -> ToolContext:
    return await ToolContext.load(FakeCal(), Session(id="s"), now_fn=lambda: NOW)  # type: ignore[arg-type]


# ---------------------------------------------------------------- email drafts


async def test_draft_offers_spread_times_in_their_zone_with_link(ctx):
    out = await run_tool("draft_times_email", {
        "attendee_name": "Priya Shah", "attendee_email": "priya@shah.dev", "attendee_time_zone": "Europe/London",
        "event_type_id": 123, "start_date": WED, "end_date": THU, "from_time": "12:00", "to_time": "17:00",
        "purpose": "to talk about the founding engineer role"}, ctx)
    assert out.ok, out.content
    draft = out.events[0].data
    assert out.events[0].type == "draft" and draft["to"] == "priya@shah.dev"
    assert "Hi Priya," in draft["body"] and "https://cal.com/alex/intro-call" in draft["body"]
    assert "30-minute intro call to talk about the founding engineer role?" in draft["body"]
    assert all("GMT" in o["theirs"] and "EST" in o["yours"] for o in draft["options"])
    times = [(o["date"], o["time"]) for o in draft["options"]]
    assert len(times) == 3 and len({d for d, _ in times}) == 2  # both days used
    assert (THU, "14:30") not in times  # Priya's own meeting is busy
    assert all("12:00" <= t <= "16:30" for _, t in times)
    assert "Nothing was booked" in out.content["note"]


async def test_draft_without_free_time_says_so(ctx):
    out = await run_tool("draft_times_email", {"attendee_name": "Kai", "event_type_id": 123,
                                               "start_date": "2026-12-19", "end_date": "2026-12-20"}, ctx)
    assert not out.ok and "No free times" in out.content["error"]


def test_spread_rotates_days_and_times_of_day():
    from zoneinfo import ZoneInfo

    from app.calcom import Slot
    slots = [Slot(local(d, t)) for d in (WED, THU) for t in ("09:00", "09:30", "10:00", "13:00", "16:30")]
    starts = [s.start for s in spread(slots, ZoneInfo("America/New_York"), 4)]
    assert starts == [local(WED, "09:00"), local(WED, "10:00"), local(THU, "09:00"), local(THU, "10:00")]


# ---------------------------------------------------------------- cancel many


async def test_cancel_many_is_one_card_and_runs_all(ctx):
    cal: FakeCal = ctx.cal  # type: ignore[assignment]
    out = await run_tool("propose_cancel_many", {"booking_uids": ["bk_sam", "bk_dana", "bk_dana"], "reason": "offsite"}, ctx)
    assert out.ok and [e.type for e in out.events] == ["confirm"]
    card = out.events[0].data
    assert card["kind"] == "cancel_many" and card["danger"]
    assert [r[0] for r in card["rows"]] == ["Meeting", "Meeting", "Reason", "Heads-up"]
    assert "Dana Lee" in card["rows"][0][1]  # sorted by time
    assert cal.writes == []

    ctx.session.turn += 1
    done = await run_tool("confirm_action", {"action_id": card["action_id"]}, ctx)
    assert done.ok and [w["uid"] for w in cal.writes] == ["bk_dana", "bk_sam"]
    assert all(w["reason"] == "offsite" for w in cal.writes)
    update = done.events[0].data
    assert update["badge"] == ["bad", "Cancelled"] and update["rows"][0][2] is True


async def test_cancel_many_needs_two(ctx):
    out = await run_tool("propose_cancel_many", {"booking_uids": ["bk_sam"]}, ctx)
    assert not out.ok and "propose_cancel" in out.content["error"]


async def test_cancel_many_skips_already_cancelled(ctx):
    cal: FakeCal = ctx.cal  # type: ignore[assignment]
    out = await run_tool("propose_cancel_many", {"booking_uids": ["bk_sam", "bk_dana"]}, ctx)
    await cal.cancel("bk_sam", None)
    ctx.session.turn += 1
    done = await run_tool("confirm_action", {"action_id": out.content["action_id"]}, ctx)
    assert done.ok and "already cancelled" in done.content["message"]
    assert [w["uid"] for w in cal.writes] == ["bk_sam", "bk_dana"]


# ---------------------------------------------------------------- out of office


async def test_out_of_office_card_mentions_meetings_and_blocks_slots(ctx):
    cal: FakeCal = ctx.cal  # type: ignore[assignment]
    out = await run_tool("propose_out_of_office", {"start_date": WED, "end_date": THU, "reason": "travel"}, ctx)
    assert out.ok
    rows = dict((r[0], r[1]) for r in out.events[0].data["rows"])
    assert rows["When"] == "Wed, Dec 16 – Thu, Dec 17" and rows["Reason"] == "Travel"
    assert rows["Already booked"] == "3 meetings stay on your calendar"
    assert {m["uid"] for m in out.content["meetings_in_range"]} == {"bk_dana", "bk_sam", "bk_priya"}
    assert "propose_cancel_many" in out.content["note"] and cal.writes == []

    ctx.session.turn += 1
    done = await run_tool("confirm_action", {"action_id": out.content["action_id"]}, ctx)
    assert done.ok and cal.writes[0]["op"] == "ooo"
    assert cal.writes[0]["start"] == local(WED, "00:00") and cal.writes[0]["end"] == local(THU, "23:59").replace(second=59)
    assert await cal.slots(789, local(WED, "00:00"), local(WED, "23:59"), "x") == []
    assert done.events[0].data["badge"] == ["ok", "Out of office set"]


async def test_out_of_office_rejects_the_past(ctx):
    out = await run_tool("propose_out_of_office", {"start_date": "2026-12-11"}, ctx)
    assert not out.ok and "today or later" in out.content["error"]


async def test_client_out_of_office_calls(mock_api, cal: CalComClient):
    entry = {"id": 7, "uuid": "u", "userId": 1, "start": "2026-12-16T05:00:00.000Z", "end": "2026-12-18T04:59:59.000Z",
             "reason": "travel"}
    create = mock_api.post("/me/ooo").respond(201, json={"status": "success", "data": entry})
    listing = mock_api.get("/me/ooo").respond(200, json={"status": "success", "data": [entry]})
    made = await cal.create_out_of_office(local(WED, "00:00"), local(THU, "23:59"), "travel", "Conference")
    assert made.id == 7 and made.reason == "travel"
    sent = create.calls[0].request
    assert "cal-api-version" not in sent.headers
    assert b'"start":"2026-12-16T05:00:00Z"' in sent.content and b'"notes":"Conference"' in sent.content
    assert [o.id for o in await cal.out_of_office()] == [7]
    assert listing.calls[0].request.url.params["take"] == "250"


# ---------------------------------------------------------------- drag to move and undo


async def test_drag_puts_up_a_move_card_without_the_model():
    cal, llm = FakeCal(), FakeLLM()
    agent, session, events = Agent(llm, cal, now_fn=lambda: NOW), Session(id="s"), Events()  # type: ignore[arg-type]
    await agent.move(session, "bk_marco", "2026-12-14", "16:30", events)
    assert llm.calls == [] and cal.writes == []
    card = events.of("confirm")[0]
    assert card["kind"] == "reschedule" and ["To", "Mon, Dec 14 · 4:30–5:00 PM EST"] in card["rows"]
    assert "Nothing moves until you confirm" in events.text() and events.types()[-1] == "done"
    assert session.history[-2].content.startswith("(App note") and session.history[-1].role == "assistant"


async def test_drag_to_a_busy_time_explains_and_offers_others():
    cal = FakeCal()
    agent, session, events = Agent(FakeLLM(), cal, now_fn=lambda: NOW), Session(id="s"), Events()  # type: ignore[arg-type]
    await agent.move(session, "bk_dana", "2026-12-16", "14:00", events)  # Sam is there
    assert not events.of("confirm") and events.of("slots")
    assert "Can't move it there" in events.text()


async def test_undo_offers_to_move_it_back():
    cal = FakeCal()
    agent, session = Agent(FakeLLM(say("Moved!")), cal, now_fn=lambda: NOW), Session(id="s")  # type: ignore[arg-type]
    events = Events()
    await agent.move(session, "bk_marco", "2026-12-14", "16:30", events)
    action_id = events.of("confirm")[0]["action_id"]
    done = Events()
    await agent.confirm(session, action_id, done)
    update = done.of("action_update")[0]
    assert update["undo"] is True and cal.writes[0]["op"] == "reschedule"

    back = Events()
    await agent.undo(session, action_id, back)
    card = back.of("confirm")[0]
    assert ["To", "Mon, Dec 14 · 3:00–3:30 PM EST"] in card["rows"]
    assert len(cal.writes) == 1  # still a card, not a move


async def test_undo_of_unknown_action_is_an_error():
    agent, events = Agent(FakeLLM(), FakeCal(), now_fn=lambda: NOW), Events()  # type: ignore[arg-type]
    await agent.undo(Session(id="s"), "a9", events)
    assert events.types() == ["error", "done"]


# ---------------------------------------------------------------- the routes


def client_for(cal) -> httpx.AsyncClient:
    from app.main import create_app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime(cal))), base_url="http://test")


async def test_week_grid():
    cal = FakeCal()
    await cal.create_out_of_office(local(FRI, "00:00"), local(FRI, "23:59"), "vacation")
    async with client_for(cal) as c:
        data = (await c.get("/api/week", params={"start": WED})).json()
    assert data["start"] == "2026-12-14" and data["next"] == "2026-12-21" and len(data["days"]) == 7
    mon, wed, fri, sat = data["days"][0], data["days"][2], data["days"][4], data["days"][5]
    assert mon["today"] and sat["weekend"] and fri["ooo"] == "vacation"
    marco = mon["items"][0]
    assert marco["uid"] == "bk_marco" and marco["top"] == 15 * 60 and marco["minutes"] == 30
    assert marco["title"] == "Intro call" and marco["who"] == "Marco Rossi"
    assert [i["who"] for i in wed["items"]] == ["Dana Lee", "Sam Patel"]
    assert data["now"] == {"date": "2026-12-14", "minutes": 10 * 60 + 2} and data["hours"] == [8, 19]


async def test_week_free_lists_where_a_meeting_can_go():
    async with client_for(FakeCal()) as c:
        data = (await c.get("/api/week/free", params={"uid": "bk_marco", "start": "2026-12-14"})).json()
    slots = {(s["date"], s["time"]) for s in data["slots"]}
    assert data["minutes"] == 30
    assert ("2026-12-14", "16:30") in slots and ("2026-12-14", "15:00") not in slots  # its own time excluded
    assert ("2026-12-14", "09:00") not in slots  # past
    assert ("2026-12-17", "14:30") not in slots  # Priya


async def test_move_and_undo_routes_stream():
    cal = FakeCal()
    async with client_for(cal) as c:
        fs = frames((await c.post("/api/move", json={"session_id": "s1", "uid": "bk_marco",
                                                       "date": "2026-12-14", "time": "16:30"})).text)
        assert of(fs, "confirm")[0]["kind"] == "reschedule" and types(fs)[-1] == "done"
        fs = frames((await c.post("/api/actions/a1/undo", json={"session_id": "s1"})).text)
        assert types(fs) == ["error", "done"]  # not done yet, so nothing to undo
        bad = await c.post("/api/move", json={"session_id": "s1", "uid": "x", "date": "Monday", "time": "4pm"})
        assert bad.status_code == 422


async def test_week_on_a_weekend_opens_the_coming_week():
    from datetime import datetime, timezone

    from app.main import create_app
    rt = runtime(FakeCal())
    rt.now_fn = lambda: datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc)  # Sunday
    rt.agent.now_fn = rt.now_fn
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(rt)), base_url="http://test") as c:
        assert (await c.get("/api/week")).json()["start"] == "2026-12-14"
        assert (await c.get("/api/week", params={"start": "2026-12-13"})).json()["start"] == "2026-12-07"


# ---------------------------------------------------------------- meeting details and join links


def test_join_url_and_place_label():
    from dataclasses import replace

    from app.calcom import booking_notes, join_url, place_label
    from evals.fake_cal import seed_bookings
    b = seed_bookings()[0]
    video = replace(b, location="https://app.cal.com/video/abc", meeting_url="https://app.cal.com/video/abc")
    assert join_url(video) == "https://app.cal.com/video/abc" and place_label(video) == "Cal Video"
    daily = replace(b, location="integrations:daily", meeting_url="https://app.cal.com/video/x")
    assert join_url(daily) == "https://app.cal.com/video/x" and place_label(daily) == "Cal Video"
    office = replace(b, location="221B Baker Street")
    assert join_url(office) is None and place_label(office) == "221B Baker Street"
    assert place_label(replace(b, location="https://meet.google.com/abc-defg")) == "Google Meet"
    assert booking_notes(replace(b, booking_fields_responses={"notes": "Bring the deck"}, description="x")) == "Bring the deck"


def test_parse_booking_keeps_the_meeting_url():
    from app.calcom import parse_booking
    from tests.conftest import booking_json
    b = parse_booking(booking_json("bk9", location="integrations:daily", meetingUrl="https://app.cal.com/video/bk9"))
    assert b.meeting_url == "https://app.cal.com/video/bk9"


async def test_details_endpoint():
    from dataclasses import replace
    cal = FakeCal()
    cal.store["bk_priya"] = replace(cal.store["bk_priya"], location="https://app.cal.com/video/p",
                                    booking_fields_responses={"notes": "Founding engineer role. She asked about equity and the team."})
    cal.store["bk_marco"] = replace(cal.store["bk_marco"], booking_fields_responses={"notes": "Roadmap check-in"})
    async with client_for(cal) as c:
        d = (await c.get("/api/bookings/bk_priya")).json()
        marco = (await c.get("/api/bookings/bk_marco")).json()
        missing = await c.get("/api/bookings/nope")
    assert d["title"] == "Intro call" and d["when"] == "Thu, Dec 17 · 2:30–3:00 PM EST"
    assert d["join"] == "https://app.cal.com/video/p" and d["place"] == "Cal Video"
    assert d["attendees"] == [{"name": "Priya Shah", "email": "priya@shah.dev", "their_time": "7:30 PM GMT for them"}]
    assert d["notes"].startswith("Founding engineer role.") and d["can_change"] and not d["past"]
    assert marco["title"] == "Roadmap check-in" and marco["notes"] == ""  # a short note is the title; not shown twice
    assert missing.status_code == 502 and "couldn't find" in missing.json()["error"]


async def test_upcoming_items_carry_times_and_join_links():
    from dataclasses import replace
    cal = FakeCal()
    cal.store["bk_marco"] = replace(cal.store["bk_marco"], location="https://app.cal.com/video/m")
    async with client_for(cal) as c:
        data = (await c.get("/api/upcoming")).json()
    marco = data["groups"][0]["items"][0]
    assert marco["join"] == "https://app.cal.com/video/m"
    assert marco["start"] == "2026-12-14T20:00:00Z" and marco["end"] == "2026-12-14T20:30:00Z"
