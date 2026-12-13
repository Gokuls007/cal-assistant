"""timeutil: conversion, DST edges, windows, formatting and the date table."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from app.timeutil import (
    DAY_PARTS,
    TimeFmt,
    date_table,
    is_future,
    local_datetime,
    parse_clock,
    parse_date,
    to_utc,
    window,
    zone,
)

NY = zone("America/New_York")
UTC = timezone.utc
FMT = TimeFmt(NY)


def test_local_to_utc_winter_and_summer() -> None:
    winter = local_datetime(date(2026, 12, 17), "14:30", NY)
    assert to_utc(winter) == datetime(2026, 12, 17, 19, 30, tzinfo=UTC)
    summer = local_datetime(date(2026, 7, 1), "09:00", NY)
    assert to_utc(summer) == datetime(2026, 7, 1, 13, 0, tzinfo=UTC)


def test_round_trip() -> None:
    utc = datetime(2026, 12, 17, 19, 30, tzinfo=UTC)
    local = utc.astimezone(NY)
    assert FMT.time(utc) == "2:30 PM"
    assert to_utc(local_datetime(local.date(), f"{local:%H:%M}", NY)) == utc


def test_spring_forward_gap_is_rejected() -> None:
    # 2026-03-08: 2:00 AM jumps to 3:00 AM in New York.
    with pytest.raises(ValueError, match="doesn't exist"):
        local_datetime(date(2026, 3, 8), "02:30", NY)
    before, after = local_datetime(date(2026, 3, 8), "01:30", NY), local_datetime(date(2026, 3, 8), "03:30", NY)
    assert to_utc(before).hour == 6 and to_utc(after).hour == 7  # EST then EDT
    assert FMT.tz_abbr(before) == "EST" and FMT.tz_abbr(after) == "EDT"


def test_fall_back_day() -> None:
    # 2026-11-01: 1:00–2:00 AM happens twice. We take the first (EDT).
    first = local_datetime(date(2026, 11, 1), "01:30", NY)
    assert to_utc(first) == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    start, end = window(date(2026, 11, 1), None, None, NY)
    assert (to_utc(end) - to_utc(start)).total_seconds() == 25 * 3600  # a 25-hour day


def test_windows_and_day_parts() -> None:
    start, end = window(date(2026, 12, 17), *DAY_PARTS["afternoon"], NY)
    assert (start.hour, end.hour) == (12, 17)
    assert FMT.span(start, end) == "Thu, Dec 17, 12–5 PM"
    whole = window(date(2026, 12, 17), None, None, NY)
    assert FMT.span(*whole) == "Thu, Dec 17"
    assert DAY_PARTS["morning"] == ("09:00", "12:00") and DAY_PARTS["evening"] == ("17:00", "20:00")
    with pytest.raises(ValueError):
        window(date(2026, 12, 17), "15:00", "12:00", NY)


def test_parsing_errors() -> None:
    assert parse_date("2026-12-17") == date(2026, 12, 17)
    assert parse_clock("24:00") == 1440
    for bad in ["17/12/2026", "Thursday", ""]:
        with pytest.raises(ValueError):
            parse_date(bad)
    for bad in ["2:30 PM", "25:00", "12:60", "noon"]:
        with pytest.raises(ValueError):
            parse_clock(bad)
    with pytest.raises(ValueError):
        zone("Mars/Olympus")


def test_rejects_past_times() -> None:
    now = datetime(2026, 12, 14, 15, 2, tzinfo=UTC)  # 10:02 AM in New York
    assert not is_future(local_datetime(date(2026, 12, 14), "09:30", NY), now)
    assert not is_future(local_datetime(date(2026, 12, 14), "10:02", NY), now)
    assert is_future(local_datetime(date(2026, 12, 14), "10:30", NY), now)


def test_formatting_12h() -> None:
    s = local_datetime(date(2026, 12, 17), "14:30", NY)
    e = local_datetime(date(2026, 12, 17), "15:00", NY)
    assert FMT.label(s, e) == "Thu, Dec 17 · 2:30–3:00 PM EST"
    assert FMT.chip(s) == "Thu, Dec 17 at 2:30 PM"
    noon_cross = FMT.clock_range(local_datetime(date(2026, 12, 17), "11:30", NY), local_datetime(date(2026, 12, 17), "12:00", NY))
    assert noon_cross == "11:30 AM–12:00 PM"
    assert FMT.time(local_datetime(date(2026, 12, 17), "00:15", NY)) == "12:15 AM"


def test_formatting_24h() -> None:
    fmt = TimeFmt(NY, hour24=True)
    s = local_datetime(date(2026, 12, 17), "14:30", NY)
    e = local_datetime(date(2026, 12, 17), "15:00", NY)
    assert fmt.label(s, e) == "Thu, Dec 17 · 14:30–15:00 EST"
    assert fmt.chip(s) == "Thu, Dec 17 at 14:30"


def test_day_heading() -> None:
    today = date(2026, 12, 14)
    assert FMT.day_heading(today, today) == "Today · Mon, Dec 14"
    assert FMT.day_heading(date(2026, 12, 15), today) == "Tomorrow · Tue, Dec 15"
    assert FMT.day_heading(date(2026, 12, 16), today) == "Wed, Dec 16"


def test_date_table() -> None:
    table = date_table(datetime(2026, 12, 14, 15, 2, tzinfo=UTC), NY).splitlines()
    assert table[0] == "Now: Mon 2026-12-14 10:02 (America/New_York, EST)"
    assert table[1] == "Mon 2026-12-14  today"
    assert table[2] == "Tue 2026-12-15  tomorrow"
    assert table[4] == "Thu 2026-12-17"
    assert len(table) == 15


def test_date_table_uses_local_date_near_midnight() -> None:
    # 03:00 UTC on Dec 15 is still Dec 14 in New York.
    table = date_table(datetime(2026, 12, 15, 3, 0, tzinfo=UTC), NY).splitlines()
    assert table[1] == "Mon 2026-12-14  today"
