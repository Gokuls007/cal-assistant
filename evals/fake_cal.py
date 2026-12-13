"""An in-memory cal.com that duck-types `CalComClient`, so evals never touch a real calendar.

Availability is a 30-minute grid, 9 AM to 5 PM on weekdays in the owner's timezone, minus
anything that overlaps a live booking. Every write is recorded so checks can see exactly
what the agent booked, moved or cancelled, and when.
"""

from __future__ import annotations

import itertools
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.calcom import Attendee, Booking, CalComError, EventType, OutOfOffice, Profile, Slot

OWNER_TZ = "America/New_York"
OWNER = Profile(id=1, username="alex", email="alex@owner.dev", name="Alex Kim",
                time_zone=OWNER_TZ, time_format=12, week_start="Monday")

EVENT_TYPES = [
    EventType(123, "Intro call", "intro-call", 30, booking_field_slugs=frozenset({"name", "email", "notes"})),
    EventType(456, "Deep dive", "deep-dive", 30, length_options=(15, 30, 60)),
    EventType(789, "Quick sync", "quick-sync", 15),
]

OPEN, CLOSE, STEP = time(9, 0), time(17, 0), 30
LIVE = ("accepted", "pending", "unconfirmed")


def local(day: str, hhmm: str) -> datetime:
    """A local New York wall time as an aware UTC datetime."""
    d = date.fromisoformat(day)
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime.combine(d, time(h, m), ZoneInfo(OWNER_TZ)).astimezone(timezone.utc)


def _booking(uid: str, et: int, who: str, email: str, day: str, hhmm: str, minutes: int,
             attendee_tz: str = OWNER_TZ, description: str = "") -> Booking:
    title = next(e.title for e in EVENT_TYPES if e.id == et)
    start = local(day, hhmm)
    return Booking(uid=uid, title=f"{title} between {OWNER.name} and {who}", status="accepted",
                   start=start, end=start + timedelta(minutes=minutes), duration=minutes,
                   description=description, event_type_id=et,
                   event_type_slug=next(e.slug for e in EVENT_TYPES if e.id == et),
                   attendees=(Attendee(who, email, attendee_tz),),
                   hosts=(Attendee(OWNER.name, OWNER.email, OWNER_TZ),))


def seed_bookings() -> list[Booking]:
    """The calendar every scenario starts from. The clock is Mon 2026-12-14, 10:02 AM New York."""
    return [
        _booking("bk_marco", 123, "Marco Rossi", "marco@rossi.dev", "2026-12-14", "15:00", 30),
        _booking("bk_acme", 456, "Jordan Blake (Acme)", "jordan@acme.co", "2026-12-15", "16:00", 60),
        _booking("bk_dana", 789, "Dana Lee", "dana@lee.io", "2026-12-16", "11:00", 15),
        _booking("bk_sam", 789, "Sam Patel", "sam@patel.io", "2026-12-16", "14:00", 15),
        _booking("bk_priya", 123, "Priya Shah", "priya@shah.dev", "2026-12-17", "14:30", 30,
                 attendee_tz="Europe/London"),
    ]


class FakeCal:
    """Duck-types the methods of `CalComClient` the agent uses."""

    def __init__(self, bookings: list[Booking] | None = None) -> None:
        self.store: dict[str, Booking] = {b.uid: b for b in (bookings if bookings is not None else seed_bookings())}
        self.writes: list[dict[str, Any]] = []
        self.ooo: list[OutOfOffice] = []
        self.reads: list[str] = []
        self._ids = itertools.count(1)

    # ------------------------------------------------------------ reads

    async def me(self) -> Profile:
        self.reads.append("me")
        return OWNER

    async def event_types(self, username: str) -> list[EventType]:
        self.reads.append("event_types")
        return list(EVENT_TYPES)

    def _type(self, event_type_id: int) -> EventType:
        for et in EVENT_TYPES:
            if et.id == event_type_id:
                return et
        raise CalComError(404, "NotFoundException", f"Event type {event_type_id} not found")

    def free_slots(self, event_type_id: int, start: datetime, end: datetime, duration: int | None = None,
                   reschedule_uid: str | None = None) -> list[Slot]:
        et = self._type(event_type_id)
        minutes = duration or et.length
        tz = ZoneInfo(OWNER_TZ)
        busy = [(b.start, b.end) for b in self.store.values() if b.status in LIVE and b.uid != reschedule_uid]
        busy += [(o.start, o.end) for o in self.ooo]
        out: list[Slot] = []
        day = start.astimezone(tz).date()
        while datetime.combine(day, time(0), tz) < end:
            if day.weekday() < 5:
                t = datetime.combine(day, OPEN, tz)
                close = datetime.combine(day, CLOSE, tz)
                while t + timedelta(minutes=minutes) <= close:
                    s, e = t.astimezone(timezone.utc), (t + timedelta(minutes=minutes)).astimezone(timezone.utc)
                    if start <= s < end and not any(s < be and bs < e for bs, be in busy):
                        out.append(Slot(s, e))
                    t += timedelta(minutes=STEP)
            day += timedelta(days=1)
        return out

    async def slots(self, event_type_id: int, start_utc: datetime | date, end_utc: datetime | date, tz: str,
                    duration: int | None = None, reschedule_uid: str | None = None) -> list[Slot]:
        self.reads.append("slots")
        if not isinstance(start_utc, datetime):
            start_utc = datetime.combine(start_utc, time(0), timezone.utc)
        if not isinstance(end_utc, datetime):
            end_utc = datetime.combine(end_utc, time(0), timezone.utc)
        return self.free_slots(event_type_id, start_utc, end_utc, duration, reschedule_uid)

    async def bookings(self, after_start: datetime | None = None, before_end: datetime | None = None,
                       status: str | None = None, attendee_name: str | None = None,
                       attendee_email: str | None = None, event_type_id: int | None = None,
                       page_size: int = 100) -> list[Booking]:
        self.reads.append("bookings")
        out = []
        for b in self.store.values():
            if after_start and b.start < after_start or before_end and b.end > before_end:
                continue
            if status and b.status != status or event_type_id and b.event_type_id != event_type_id:
                continue
            if attendee_name and not any(attendee_name.lower() in a.name.lower() for a in b.attendees):
                continue
            if attendee_email and not any(attendee_email.lower() == a.email.lower() for a in b.attendees):
                continue
            out.append(b)
        return sorted(out, key=lambda b: b.start)

    async def booking(self, uid: str) -> Booking:
        self.reads.append("booking")
        if uid not in self.store:
            raise CalComError(404, "NotFoundException", f"Booking with uid={uid} was not found")
        return self.store[uid]

    # ------------------------------------------------------------ writes

    def _check_free(self, event_type_id: int, start: datetime, minutes: int, skip: str | None = None) -> None:
        if not any(s.start == start for s in self.free_slots(event_type_id, start, start + timedelta(minutes=1),
                                                             minutes, skip)):
            raise CalComError(409, "BadRequestException", "User either already has booking at this time or is not available")

    async def create_booking(self, payload: dict[str, Any]) -> Booking:
        et = self._type(int(payload["eventTypeId"]))
        start = datetime.fromisoformat(payload["start"].replace("Z", "+00:00"))
        minutes = int(payload.get("lengthInMinutes") or et.length)
        self._check_free(et.id, start, minutes)
        a = payload["attendee"]
        uid = f"new_{next(self._ids)}"
        b = Booking(uid=uid, title=f"{et.title} between {OWNER.name} and {a['name']}", status="accepted",
                    start=start, end=start + timedelta(minutes=minutes), duration=minutes, event_type_id=et.id,
                    event_type_slug=et.slug, attendees=(Attendee(a["name"], a["email"], a.get("timeZone", "")),),
                    guests=tuple(payload.get("guests") or ()),
                    booking_fields_responses=dict(payload.get("bookingFieldsResponses") or {}))
        self.store[uid] = b
        self.writes.append({"op": "book", "uid": uid, "start": start, "minutes": minutes, "event_type_id": et.id,
                            "name": a["name"], "email": a["email"], "time_zone": a.get("timeZone"),
                            "payload": payload})
        return b

    async def reschedule(self, uid: str, start_utc: datetime, reason: str | None,
                         rescheduled_by: str | None) -> Booking:
        old = await self.booking(uid)
        self._check_free(old.event_type_id or 0, start_utc, old.duration, skip=uid)
        new_uid = f"moved_{next(self._ids)}"
        new = replace(old, uid=new_uid, start=start_utc, end=start_utc + timedelta(minutes=old.duration),
                      rescheduled_from_uid=uid)
        self.store[uid] = replace(old, status="cancelled", rescheduled_to_uid=new_uid)
        self.store[new_uid] = new
        self.writes.append({"op": "reschedule", "uid": uid, "new_uid": new_uid, "start": start_utc, "reason": reason})
        return new

    async def cancel(self, uid: str, reason: str | None) -> Booking:
        old = await self.booking(uid)
        self.store[uid] = replace(old, status="cancelled", cancellation_reason=reason)
        self.writes.append({"op": "cancel", "uid": uid, "reason": reason})
        return self.store[uid]

    async def out_of_office(self) -> list[OutOfOffice]:
        self.reads.append("ooo")
        return list(self.ooo)

    async def create_out_of_office(self, start_utc: datetime, end_utc: datetime, reason: str,
                                   notes: str | None = None) -> OutOfOffice:
        entry = OutOfOffice(id=len(self.ooo) + 1, start=start_utc, end=end_utc, reason=reason, notes=notes or "")
        self.ooo.append(entry)
        self.writes.append({"op": "ooo", "uid": f"ooo_{entry.id}", "start": start_utc, "end": end_utc, "reason": reason})
        return entry

    async def delete_out_of_office(self, ooo_id: int) -> None:
        self.ooo = [o for o in self.ooo if o.id != ooo_id]

    async def aclose(self) -> None:
        return None
