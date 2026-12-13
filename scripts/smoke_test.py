"""Live checks against your cal.com account. Reads `.env`.

    python scripts/smoke_test.py          # read-only
    python scripts/smoke_test.py --write  # also books, moves and cancels one test meeting

Read-only steps: profile, event types, slots for the next weekday on the 30 min
type, and bookings for the next 7 days. Nothing is created or changed.

--write (step 5) books the first free slot tomorrow with YOUR email as the attendee,
moves it to a free slot at least 30 minutes later, then cancels it, printing each uid.
cal.com emails you about each step. It never runs inside pytest.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.calcom import CalComClient, CalComError, EventType, Profile, to_utc_iso  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.timeutil import window  # noqa: E402


def fmt(dt: datetime, tz: ZoneInfo, hour24: bool) -> str:
    local = dt.astimezone(tz)
    clock = local.strftime("%H:%M") if hour24 else local.strftime("%I:%M %p").lstrip("0")
    return f"{local.strftime('%a %b')} {local.day} {clock} {local.tzname()}"


def next_weekday(today: date) -> date:
    day = today + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def pick_30_min(types: list[EventType]) -> EventType | None:
    thirty = [t for t in types if t.length == 30 or 30 in t.length_options]
    visible = [t for t in thirty if not t.hidden]
    return (visible or thirty or [None])[0]


async def write_cycle(cal: CalComClient, me: Profile, et: EventType, tz: ZoneInfo, hour24: bool) -> int:
    """Book, reschedule and cancel one meeting tomorrow. Returns an exit code."""
    tomorrow = datetime.now(tz).date() + timedelta(days=1)
    start, end = window(tomorrow, None, None, tz)
    free = await cal.slots(et.id, start, end, tz.key)
    if not free:
        print(f"   no free slots on {tomorrow:%a %Y-%m-%d}; try another day")
        return 1
    first = free[0]
    payload = {
        "start": to_utc_iso(first.start), "eventTypeId": et.id,
        "attendee": {"name": f"{me.name} (smoke test)", "email": me.email, "timeZone": tz.key},
        "metadata": {"source": "cal-assistant-smoke-test"},
    }
    booked = await cal.create_booking(payload)
    print(f"   booked      {fmt(booked.start, tz, hour24)}  uid {booked.uid}  [{booked.status}]")

    later = [s for s in await cal.slots(et.id, start, end, tz.key, reschedule_uid=booked.uid)
             if s.start >= booked.start + timedelta(minutes=30)]
    if not later:
        print("   nothing free later that day; cancelling without the move")
        moved = booked
    else:
        moved = await cal.reschedule(booked.uid, later[0].start, "smoke test", me.email)
        print(f"   rescheduled {fmt(moved.start, tz, hour24)}  new uid {moved.uid}  [{moved.status}]")

    cancelled = await cal.cancel(moved.uid, "smoke test")
    print(f"   cancelled   uid {cancelled.uid}  [{cancelled.status}]")
    check = await cal.booking(moved.uid)
    if check.status != "cancelled":
        print(f"   expected status cancelled, got {check.status}")
        return 1
    return 0


async def main(write: bool = False) -> int:
    settings = get_settings()
    async with CalComClient(settings.cal_api_key.get_secret_value(), settings.cal_api_base_url) as cal:
        print("1. Profile")
        me = await cal.me()
        tz_name = settings.user_timezone or me.time_zone
        tz = ZoneInfo(tz_name)
        hour24 = me.time_format == 24
        override = " (USER_TIMEZONE override)" if settings.user_timezone else ""
        print(f"   {me.name} (@{me.username}), timezone {tz_name}{override}, {me.time_format}h clock")

        print("2. Event types")
        types = await cal.event_types(me.username)
        for t in types:
            opts = f" options {list(t.length_options)}" if t.length_options else ""
            flags = "".join([" [hidden]" if t.hidden else "", " [needs confirmation]" if t.requires_confirmation else ""])
            print(f"   {t.id:>8}  {t.title} · {t.length} min{opts}{flags}")
        if not types:
            print("   none found")

        thirty = pick_30_min(types)
        day = next_weekday(datetime.now(tz).date())
        print(f"3. Slots on {day:%a %Y-%m-%d} for '{thirty.title if thirty else '-'}'")
        if thirty is None:
            print("   no 30 min event type: create one in cal.com")
        else:
            slots = await cal.slots(thirty.id, day, day, tz_name)
            for s in slots[:5]:
                print(f"   {fmt(s.start, tz, hour24)}")
            print(f"   ({len(slots)} free slots in total)")

        print("4. Bookings, next 7 days (all statuses)")
        now = datetime.now(tz)
        bookings = await cal.bookings(after_start=now, before_end=now + timedelta(days=7))
        for b in bookings:
            who = ", ".join(a.name for a in b.attendees) or "-"
            print(f"   {fmt(b.start, tz, hour24)}  {b.title}  · {who} · {b.status} · uid {b.uid}")
        if not bookings:
            print("   none")

        if write:
            print("5. Write cycle: book, reschedule, cancel (tomorrow, your own email)")
            if thirty is None:
                print("   no 30 min event type: create one in cal.com")
                return 1
            if await write_cycle(cal, me, thirty, tz, hour24):
                return 1
    print("OK")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="also book, move and cancel one test meeting")
    try:
        sys.exit(asyncio.run(main(parser.parse_args().write)))
    except CalComError as exc:
        print(f"cal.com error: {exc}", file=sys.stderr)
        sys.exit(1)
