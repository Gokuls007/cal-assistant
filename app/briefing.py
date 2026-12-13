"""The morning briefing: a line or two about today, computed from bookings without the LLM.

    "Good afternoon, Gokul. 2 meetings today, next at 3:00 PM. Longest free block: 9 AM–3 PM."
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from app.calcom import Booking
from app.timeutil import TimeFmt, local_datetime

WORK_START, WORK_END = "09:00", "18:00"  # free blocks are only counted inside these hours
MIN_FREE = timedelta(minutes=30)


def _greeting(hour: int) -> str:
    return "Good morning" if hour < 12 else "Good afternoon" if hour < 17 else "Good evening"


def _round_up(dt: datetime) -> datetime:
    """Up to the next half hour, so blocks read "10:30 AM–3 PM" rather than "10:02 AM–3 PM"."""
    base = dt.replace(second=0, microsecond=0)
    extra = (30 - base.minute % 30) % 30
    if extra == 0 and dt > base:
        extra = 30
    return base + timedelta(minutes=extra)


def _count(n: int) -> str:
    return f"{n} meeting{'s' if n != 1 else ''}"


def longest_free_block(bookings: list[Booking], start: datetime, end: datetime) -> tuple[datetime, datetime] | None:
    """The longest gap of at least 30 minutes between `start` and `end` not covered by a booking."""
    best: tuple[datetime, datetime] | None = None
    cursor = start
    for b in sorted(bookings, key=lambda x: x.start):
        if b.end <= cursor or b.start >= end:
            continue
        if b.start - cursor >= MIN_FREE and (best is None or b.start - cursor > best[1] - best[0]):
            best = (cursor, b.start)
        cursor = max(cursor, b.end)
    if end - cursor >= MIN_FREE and (best is None or end - cursor > best[1] - best[0]):
        best = (cursor, end)
    return best


def _on(bookings: list[Booking], day: date, fmt: TimeFmt) -> list[Booking]:
    return sorted((b for b in bookings if fmt.local(b.start).date() == day), key=lambda b: b.start)


def build_briefing(bookings: list[Booking], now: datetime, fmt: TimeFmt, name: str = "") -> dict[str, Any]:
    """Greeting plus one or two short lines. `bookings` must already exclude cancelled ones."""
    local_now = fmt.local(now)
    today = local_now.date()
    first_name = (name or "").split()[0] if name and name.split() else ""
    if first_name.islower():  # profiles often store "gokul"
        first_name = first_name.capitalize()
    greeting = f"{_greeting(local_now.hour)}{', ' + first_name if first_name else ''}."

    todays = _on(bookings, today, fmt)
    ahead = [b for b in todays if b.end > now]
    work_start, work_end = local_datetime(today, WORK_START, fmt.tz), local_datetime(today, WORK_END, fmt.tz)
    lines: list[str] = []

    if ahead:
        nxt = ahead[0]
        lead = f"{_count(len(todays))} today" if len(ahead) == len(todays) else f"{_count(len(ahead))} left today"
        lines.append(f"{lead}, one on right now." if nxt.start <= now else f"{lead}, next at {fmt.time(nxt.start)}.")
        if now < work_end:
            block = longest_free_block(ahead, max(_round_up(now), work_start), work_end)
            if block:
                lines.append(f"Longest free block: {fmt.clock_range(*block, short=True)}.")
            else:
                lines.append(f"Back-to-back until {fmt.time(work_end, short=True)}.")
    else:
        if now >= work_end:
            lines.append("That's a wrap for today." if todays else "Nothing on today, and the day's done.")
        elif todays:
            lines.append(f"Nothing left today. You're free until {fmt.time(work_end, short=True)}.")
        else:
            lines.append("Nothing on today.")
        tomorrow = _on(bookings, today + timedelta(days=1), fmt)
        if tomorrow:
            lines.append(f"Tomorrow: {_count(len(tomorrow))}, first at {fmt.time(tomorrow[0].start)}.")
        else:
            lines.append("Tomorrow is clear too.")

    return {"greeting": greeting, "lines": lines, "today_count": len(todays), "left_today": len(ahead)}
