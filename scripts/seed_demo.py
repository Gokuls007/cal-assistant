"""Create demo meetings so "move my 3pm" and "cancel the Acme demo" have something to act on.

    python scripts/seed_demo.py           # dry run: shows what it would book
    python scripts/seed_demo.py --create  # books them (cal.com emails you the invites)

Every attendee uses YOUR email from /v2/me, so nobody else is contacted.
Each meeting is checked against /v2/slots first and skipped if it already exists.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.calcom import CalComClient, CalComError, to_utc_iso  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.timeutil import TimeFmt, local_datetime, window, zone  # noqa: E402


@dataclass(frozen=True)
class Demo:
    day: date
    time: str
    attendee: str
    note: str


DEMOS = [
    Demo(date(2026, 12, 14), "15:00", "Marco Silva", "Weekly sync with Marco"),
    Demo(date(2026, 12, 15), "16:00", "Jordan Blake (Acme)", "Product demo for Acme"),
]


async def main(create: bool) -> int:
    settings = get_settings()
    async with CalComClient(settings.cal_api_key.get_secret_value(), settings.cal_api_base_url) as cal:
        me = await cal.me()
        tz = zone(settings.user_timezone or me.time_zone)
        fmt = TimeFmt(tz, me.time_format == 24)
        types = [t for t in await cal.event_types(me.username) if t.length == 30 and not t.hidden]
        if not types:
            print("No visible 30 min event type found.")
            return 1
        et = types[0]
        print(f"Event type: {et.title} (id {et.id}); attendee email: your own")
        for demo in DEMOS:
            start = local_datetime(demo.day, demo.time, tz)
            label = fmt.label(start, start + timedelta(minutes=30))
            day_start, day_end = window(demo.day, None, None, tz)
            existing = await cal.bookings(after_start=day_start, before_end=day_end, attendee_name=demo.attendee)
            if any(b.start == start and b.status not in ("cancelled", "rejected") for b in existing):
                print(f"  skip   {label}  {demo.attendee}: already booked")
                continue
            free = await cal.slots(et.id, day_start, day_end, tz.key)
            if not any(s.start == start for s in free):
                print(f"  skip   {label}  {demo.attendee}: not a free slot")
                continue
            if not create:
                print(f"  would book  {label}  {demo.attendee}")
                continue
            payload = {
                "start": to_utc_iso(start), "eventTypeId": et.id,
                "attendee": {"name": demo.attendee, "email": me.email, "timeZone": tz.key},
                "metadata": {"source": "cal-assistant-seed"},
            }
            if "notes" in et.booking_field_slugs:
                payload["bookingFieldsResponses"] = {"notes": demo.note}
            booking = await cal.create_booking(payload)
            print(f"  booked {fmt.label(booking.start, booking.end)}  '{booking.title}'  uid {booking.uid}  [{booking.status}]")
    if not create:
        print("Dry run. Add --create to book.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--create", action="store_true", help="actually create the bookings")
    try:
        sys.exit(asyncio.run(main(parser.parse_args().create)))
    except CalComError as exc:
        print(f"cal.com error: {exc}", file=sys.stderr)
        sys.exit(1)
