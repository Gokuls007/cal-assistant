"""The morning briefing, computed without the LLM. Clock: New York, 12-hour."""

from __future__ import annotations

from datetime import datetime, timezone

from app.briefing import build_briefing, longest_free_block
from app.calcom import parse_booking
from app.timeutil import TimeFmt, zone
from tests.conftest import booking_json

FMT = TimeFmt(zone("America/New_York"))
MON_1002 = datetime(2026, 12, 14, 15, 2, tzinfo=timezone.utc)  # Mon 10:02 AM EST


def bk(uid: str, start: str, end: str):
    return parse_booking(booking_json(uid, start=start, end=end))


EARLY = bk("e", "2026-12-14T14:00:00Z", "2026-12-14T14:30:00Z")  # 9:00 AM, already over
MARCO = bk("m", "2026-12-14T20:00:00Z", "2026-12-14T20:30:00Z")  # 3:00 PM
DEMO = bk("d", "2026-12-15T21:00:00Z", "2026-12-15T21:30:00Z")  # Tue 4:00 PM


def test_meetings_left_today_with_free_block() -> None:
    b = build_briefing([EARLY, MARCO, DEMO], MON_1002, FMT, "Gokul Sathish")
    assert b["greeting"] == "Good morning, Gokul."
    assert b["lines"] == ["1 meeting left today, next at 3:00 PM.", "Longest free block: 10:30 AM–3 PM."]
    assert (b["today_count"], b["left_today"]) == (2, 1)


def test_all_of_today_ahead() -> None:
    b = build_briefing([MARCO], MON_1002, FMT)
    assert b["greeting"] == "Good morning."
    assert b["lines"][0] == "1 meeting today, next at 3:00 PM."


def test_meeting_in_progress() -> None:
    now = datetime(2026, 12, 14, 20, 10, tzinfo=timezone.utc)  # 3:10 PM, during Marco
    assert build_briefing([MARCO], now, FMT)["lines"][0] == "1 meeting today, one on right now."


def test_nothing_today_looks_at_tomorrow() -> None:
    sunday = datetime(2026, 12, 14, 0, 30, tzinfo=timezone.utc)  # Sun Dec 13, 7:30 PM
    b = build_briefing([MARCO, DEMO], sunday, FMT)
    assert b["greeting"] == "Good evening."
    assert b["lines"] == ["Nothing on today, and the day's done.", "Tomorrow: 1 meeting, first at 3:00 PM."]


def test_nothing_left_and_clear_tomorrow() -> None:
    now = datetime(2026, 12, 14, 19, 0, tzinfo=timezone.utc)  # 2 PM, after EARLY
    b = build_briefing([EARLY], now, FMT)
    assert b["lines"] == ["Nothing left today. You're free until 6 PM.", "Tomorrow is clear too."]


def test_back_to_back() -> None:
    wall = [bk(f"w{i}", f"2026-12-14T{15 + i}:00:00Z", f"2026-12-14T{16 + i}:00:00Z") for i in range(8)]
    b = build_briefing(wall, MON_1002, FMT)
    assert b["lines"][1] == "Back-to-back until 6 PM."


def test_longest_free_block_ignores_short_gaps() -> None:
    start, end = datetime(2026, 12, 14, 14, 0, tzinfo=timezone.utc), datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)
    meeting = bk("x", "2026-12-14T14:20:00Z", "2026-12-14T15:00:00Z")
    assert longest_free_block([meeting], start, end) == (meeting.end, end)


def test_lowercase_profile_names_are_capitalized():
    out = build_briefing([], datetime(2026, 12, 14, 15, 2, tzinfo=timezone.utc), TimeFmt(zone("America/New_York")), "gokul s")
    assert out["greeting"] == "Good morning, Gokul."
