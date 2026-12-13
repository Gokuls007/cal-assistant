"""Live checks against your cal.com account. Reads `.env`.

    python scripts/smoke_test.py          # read-only

Read-only steps: profile, event types, slots for the next weekday on the 30 min
type, and bookings for the next 7 days. Nothing is created or changed.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.calcom import CalComClient, CalComError, EventType  # noqa: E402
from app.config import get_settings  # noqa: E402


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


async def main() -> int:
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
    print("OK")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except CalComError as exc:
        print(f"cal.com error: {exc}", file=sys.stderr)
        sys.exit(1)
