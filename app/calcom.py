"""Async client for the cal.com API v2.

All raw JSON parsing lives in this module. Callers get small typed models with only
the fields the assistant uses, and every non-2xx response becomes a `CalComError`.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

import httpx

# Each endpoint family needs its own version header. Without it, cal.com silently
# falls back to an older version with different request and response shapes.
V_BOOKINGS = "2024-08-13"
V_SLOTS = "2024-09-04"
V_EVENT_TYPES = "2024-06-14"

TIMEOUT_SECONDS = 15.0
MAX_RETRY_AFTER_SECONDS = 30.0
MAX_BOOKING_PAGES = 20


class CalComError(Exception):
    """A failed cal.com call: HTTP status, cal.com error code and a readable message."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"cal.com {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message

    def friendly(self) -> str:
        """A short plain sentence the model can pass on to the user."""
        text = self.message.lower()
        if self.status in (401, 403):
            return "cal.com rejected the API key or this account can't do that."
        if self.status == 404:
            return "cal.com couldn't find that booking or event type."
        if self.status == 429:
            return "cal.com is rate-limiting us. Try again in a moment."
        if self.status >= 500:
            return "cal.com is having trouble right now. Try again in a moment."
        if self.slot_problem:
            return "That slot was just taken or isn't available any more."
        return f"cal.com said: {self.message}"

    @property
    def slot_problem(self) -> bool:
        """True when the time itself was the problem, so offering other times helps."""
        text = self.message.lower()
        return self.status == 409 or any(k in text for k in ("already has booking", "not available",
                                                              "no available users", "slot"))


# ---------------------------------------------------------------- models


_DEFAULT_TITLE = re.compile(r"^(?P<type>.+?) between .+ and .+$")


def short_title(b: Booking) -> str:
    """A card-sized title. cal.com's default "30 min meeting between A and B" repeats the
    attendee shown underneath, so prefer the booking's note, else just the event type part."""
    match = _DEFAULT_TITLE.match(b.title or "")
    if not match:
        return b.title or "Meeting"
    notes = b.booking_fields_responses.get("notes") if isinstance(b.booking_fields_responses, dict) else None
    if isinstance(notes, str) and 0 < len(notes.strip()) <= 48 and "\n" not in notes.strip():
        return notes.strip()
    return match.group("type")


@dataclass(frozen=True)
class Profile:
    id: int
    username: str
    email: str
    name: str
    time_zone: str
    time_format: int  # 12 or 24
    week_start: str


@dataclass(frozen=True)
class EventType:
    id: int
    title: str
    slug: str
    length: int
    length_options: tuple[int, ...] = ()
    hidden: bool = False
    booking_field_slugs: frozenset[str] = frozenset()
    requires_confirmation: bool = False

    def allows_length(self, minutes: int) -> bool:
        """True if a booking of this length is allowed on this event type."""
        return minutes == self.length or minutes in self.length_options


@dataclass(frozen=True)
class Slot:
    start: datetime  # timezone-aware
    end: datetime | None = None


@dataclass(frozen=True)
class Attendee:
    name: str
    email: str
    time_zone: str


@dataclass(frozen=True)
class Booking:
    uid: str
    title: str
    status: str
    start: datetime  # timezone-aware, UTC
    end: datetime
    duration: int
    description: str = ""
    event_type_id: int | None = None
    event_type_slug: str | None = None
    location: str | None = None
    attendees: tuple[Attendee, ...] = ()
    guests: tuple[str, ...] = ()
    hosts: tuple[Attendee, ...] = ()
    rescheduled_from_uid: str | None = None
    rescheduled_to_uid: str | None = None
    cancellation_reason: str | None = None
    booking_fields_responses: dict[str, Any] = field(default_factory=dict)
    meeting_url: str | None = None


OOO_REASONS = ("unspecified", "vacation", "travel", "sick", "public_holiday")


@dataclass(frozen=True)
class OutOfOffice:
    """An out-of-office entry: nobody can book the user between `start` and `end`."""

    id: int
    start: datetime
    end: datetime
    reason: str = "unspecified"
    notes: str = ""


# ---------------------------------------------------------------- parsing helpers


_URL = re.compile(r"^https?://\S+$", re.I)
_PLACES = {"daily": "Cal Video", "google:meet": "Google Meet", "zoom": "Zoom", "office365_video": "Microsoft Teams",
           "msteams": "Microsoft Teams"}


def join_url(b: Booking) -> str | None:
    """The link to join the call, if the booking has one."""
    for value in (b.meeting_url, b.location):
        if value and _URL.match(value.strip()):
            return value.strip()
    return None


def place_label(b: Booking) -> str:
    """Where the meeting happens, for people: 'Cal Video', 'Zoom', an address or a phone number."""
    loc = (b.location or "").strip()
    if not loc:
        return ""
    if loc.startswith("integrations:"):
        return _PLACES.get(loc.split(":", 1)[1], loc.split(":", 1)[1].replace("_", " ").title())
    if _URL.match(loc):
        host = re.sub(r"^https?://(www\.)?", "", loc).split("/")[0]
        return {"app.cal.com": "Cal Video", "meet.google.com": "Google Meet", "zoom.us": "Zoom",
                "teams.microsoft.com": "Microsoft Teams"}.get(host, host)
    return loc


def booking_notes(b: Booking) -> str:
    note = b.booking_fields_responses.get("notes") if isinstance(b.booking_fields_responses, dict) else None
    return str(note or b.description or "").strip()


def to_utc_iso(value: datetime | date) -> str:
    """Format an aware datetime as `...Z` in UTC, or a date as `YYYY-MM-DD`."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("datetime must be timezone-aware")
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return value.isoformat()


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _person(raw: dict[str, Any]) -> Attendee:
    return Attendee(
        name=str(raw.get("name") or ""),
        email=str(raw.get("email") or ""),
        time_zone=str(raw.get("timeZone") or ""),
    )


def parse_ooo(raw: dict[str, Any]) -> OutOfOffice:
    return OutOfOffice(id=int(raw["id"]), start=_dt(str(raw["start"]).replace("Z", "+00:00")),
                       end=_dt(str(raw["end"]).replace("Z", "+00:00")),
                       reason=str(raw.get("reason") or "unspecified"), notes=str(raw.get("notes") or ""))


def parse_profile(raw: dict[str, Any]) -> Profile:
    return Profile(
        id=int(raw["id"]),
        username=str(raw.get("username") or ""),
        email=str(raw.get("email") or ""),
        name=str(raw.get("name") or raw.get("username") or ""),
        time_zone=str(raw.get("timeZone") or "UTC"),
        time_format=24 if raw.get("timeFormat") == 24 else 12,
        week_start=str(raw.get("weekStart") or "Monday"),
    )


def parse_event_type(raw: dict[str, Any]) -> EventType:
    slugs = set()
    for f in raw.get("bookingFields") or []:
        if isinstance(f, dict):
            for key in ("slug", "name"):
                if f.get(key):
                    slugs.add(str(f[key]))
    confirmation = raw.get("confirmationPolicy") or raw.get("requiresConfirmation")
    if isinstance(confirmation, dict):
        confirmation = not confirmation.get("disabled", False)
    return EventType(
        id=int(raw["id"]),
        title=str(raw.get("title") or raw.get("slug") or f"Event {raw['id']}"),
        slug=str(raw.get("slug") or ""),
        length=int(raw.get("lengthInMinutes") or raw.get("length") or 0),
        length_options=tuple(int(x) for x in raw.get("lengthInMinutesOptions") or []),
        hidden=bool(raw.get("hidden", False)),
        booking_field_slugs=frozenset(slugs),
        requires_confirmation=bool(confirmation),
    )


def parse_slots(data: Any, default_minutes: int | None = None) -> list[Slot]:
    """Parse `/v2/slots` data: a map of date to slots, each `{start, end}` or a plain string."""
    slots: list[Slot] = []
    if not isinstance(data, dict):
        return slots
    for day in sorted(data):
        for item in data[day] or []:
            if isinstance(item, str):
                start = _dt(item)
                end = start + timedelta(minutes=default_minutes) if default_minutes else None
            elif isinstance(item, dict) and item.get("start"):
                start = _dt(item["start"])
                end = _dt(item["end"]) if item.get("end") else (
                    start + timedelta(minutes=default_minutes) if default_minutes else None
                )
            else:
                continue
            slots.append(Slot(start=start, end=end))
    slots.sort(key=lambda s: s.start)
    return slots


def parse_booking(raw: dict[str, Any]) -> Booking:
    """Parse one booking, tolerating missing fields from recurring or seated shapes."""
    start = _dt(raw["start"])
    end = _dt(raw["end"]) if raw.get("end") else start + timedelta(minutes=int(raw.get("duration") or 0))
    event_type = raw.get("eventType") if isinstance(raw.get("eventType"), dict) else {}
    duration = raw.get("duration") or int((end - start).total_seconds() // 60)
    guests = tuple(str(g) for g in raw.get("guests") or [] if isinstance(g, str))
    return Booking(
        uid=str(raw["uid"]),
        title=str(raw.get("title") or ""),
        status=str(raw.get("status") or "").lower(),
        start=start,
        end=end,
        duration=int(duration),
        description=str(raw.get("description") or ""),
        event_type_id=event_type.get("id") or raw.get("eventTypeId"),
        event_type_slug=event_type.get("slug"),
        location=raw.get("location") or raw.get("meetingUrl"),
        meeting_url=raw.get("meetingUrl") or None,
        attendees=tuple(_person(a) for a in raw.get("attendees") or [] if isinstance(a, dict)),
        guests=guests,
        hosts=tuple(_person(h) for h in raw.get("hosts") or [] if isinstance(h, dict)),
        rescheduled_from_uid=raw.get("rescheduledFromUid"),
        rescheduled_to_uid=raw.get("rescheduledToUid"),
        cancellation_reason=raw.get("cancellationReason"),
        booking_fields_responses=dict(raw.get("bookingFieldsResponses") or {}),
    )


def _one_booking(data: Any) -> Booking:
    # A recurring event type can return a list of occurrences; we use the first.
    if isinstance(data, list):
        if not data:
            raise CalComError(502, "EmptyResponse", "cal.com returned no booking")
        data = data[0]
    return parse_booking(data)


def _error_from(response: httpx.Response) -> CalComError:
    code, message = "HttpError", response.reason_phrase or "request failed"
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or code)
            message = str(err.get("message") or message)
        elif isinstance(body.get("message"), str):
            message = body["message"]
    return CalComError(response.status_code, code, message)


def _retry_after_seconds(response: httpx.Response) -> float:
    try:
        return min(max(float(response.headers.get("Retry-After", "1")), 0.0), MAX_RETRY_AFTER_SECONDS)
    except ValueError:
        return 1.0


# ---------------------------------------------------------------- client


class CalComClient:
    """Thin async wrapper over one `httpx.AsyncClient`."""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.cal.com/v2",
        *,
        http: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._http = http or httpx.AsyncClient(timeout=TIMEOUT_SECONDS)
        self._base = base_url.rstrip("/")
        self._auth = {"Authorization": f"Bearer {api_key}"}
        self._sleep = sleep

    async def __aenter__(self) -> CalComClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        version: str | None,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = dict(self._auth)
        if version:
            headers["cal-api-version"] = version
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        attempts = 2 if method == "GET" else 1  # never retry a POST: it could double-book
        for attempt in range(attempts):
            try:
                response = await self._http.request(
                    method, self._base + path, headers=headers, params=clean, json=json
                )
            except httpx.TimeoutException as exc:
                raise CalComError(504, "Timeout", "cal.com took too long to answer") from exc
            except httpx.HTTPError as exc:
                raise CalComError(503, "NetworkError", "couldn't reach cal.com") from exc
            if response.status_code == 429 and attempt + 1 < attempts:
                await self._sleep(_retry_after_seconds(response))
                continue
            if response.is_success:
                try:
                    return response.json()
                except ValueError as exc:
                    raise CalComError(502, "BadJson", "cal.com sent an unreadable response") from exc
            raise _error_from(response)
        raise AssertionError("unreachable")

    async def me(self) -> Profile:
        """The API key owner's profile."""
        body = await self._request("GET", "/me", version=None)
        return parse_profile(body["data"])

    async def event_types(self, username: str) -> list[EventType]:
        """The user's event types, hidden ones included."""
        body = await self._request("GET", "/event-types", version=V_EVENT_TYPES, params={"username": username})
        data = body.get("data")
        if isinstance(data, dict):  # older shape: grouped event types
            data = [et for g in data.get("eventTypeGroups", []) for et in g.get("eventTypes", [])]
        return [parse_event_type(et) for et in data or []]

    async def slots(
        self,
        event_type_id: int,
        start_utc: datetime | date,
        end_utc: datetime | date,
        tz: str,
        duration: int | None = None,
        reschedule_uid: str | None = None,
    ) -> list[Slot]:
        """Free slots between start and end. A date-only end means the end of that day."""
        params = {
            "eventTypeId": event_type_id,
            "start": to_utc_iso(start_utc),
            "end": to_utc_iso(end_utc),
            "timeZone": tz,
            "format": "range",
            "duration": duration,
            "bookingUidToReschedule": reschedule_uid,
        }
        body = await self._request("GET", "/slots", version=V_SLOTS, params=params)
        return parse_slots(body.get("data"), default_minutes=duration)

    async def bookings(
        self,
        after_start: datetime | None = None,
        before_end: datetime | None = None,
        status: str | None = None,
        attendee_name: str | None = None,
        attendee_email: str | None = None,
        event_type_id: int | None = None,
        page_size: int = 100,
    ) -> list[Booking]:
        """Bookings in a range, following pagination. Without `status`, every status comes back."""
        params: dict[str, Any] = {
            "afterStart": to_utc_iso(after_start) if after_start else None,
            "beforeEnd": to_utc_iso(before_end) if before_end else None,
            "status": status,
            "attendeeName": attendee_name,
            "attendeeEmail": attendee_email,
            "eventTypeId": event_type_id,
            "sortStart": "asc",
            "take": page_size,
        }
        out: list[Booking] = []
        for page in range(MAX_BOOKING_PAGES):
            params["skip"] = page * page_size
            body = await self._request("GET", "/bookings", version=V_BOOKINGS, params=params)
            data = body.get("data") or []
            for raw in data:
                if isinstance(raw, dict) and raw.get("uid") and raw.get("start"):
                    out.append(parse_booking(raw))
            pagination = body.get("pagination") or {}
            if not pagination.get("hasNextPage") or not data:
                break
        return out

    async def booking(self, uid: str) -> Booking:
        """One booking by uid."""
        body = await self._request("GET", f"/bookings/{uid}", version=V_BOOKINGS)
        return _one_booking(body.get("data"))

    async def create_booking(self, payload: dict[str, Any]) -> Booking:
        """Create a booking. `payload` is the exact v2 body (start in UTC)."""
        body = await self._request("POST", "/bookings", version=V_BOOKINGS, json=payload)
        return _one_booking(body.get("data"))

    async def reschedule(
        self, uid: str, start_utc: datetime, reason: str | None, rescheduled_by: str | None
    ) -> Booking:
        """Move a booking. cal.com returns a NEW booking with a new uid."""
        payload: dict[str, Any] = {"start": to_utc_iso(start_utc)}
        if reason:
            payload["reschedulingReason"] = reason
        if rescheduled_by:
            payload["rescheduledBy"] = rescheduled_by
        body = await self._request("POST", f"/bookings/{uid}/reschedule", version=V_BOOKINGS, json=payload)
        return _one_booking(body.get("data"))

    async def cancel(self, uid: str, reason: str | None) -> Booking:
        """Cancel a booking."""
        payload = {"cancellationReason": reason} if reason else {}
        body = await self._request("POST", f"/bookings/{uid}/cancel", version=V_BOOKINGS, json=payload)
        return _one_booking(body.get("data"))

    # Out of office. These endpoints take no cal-api-version header (checked live).

    async def out_of_office(self) -> list[OutOfOffice]:
        """The user's out-of-office entries."""
        body = await self._request("GET", "/me/ooo", version=None, params={"take": 250, "sortStart": "asc"})
        return [parse_ooo(x) for x in body.get("data") or [] if isinstance(x, dict)]

    async def create_out_of_office(self, start_utc: datetime, end_utc: datetime, reason: str,
                                   notes: str | None = None) -> OutOfOffice:
        """Block the user's calendar from `start_utc` to `end_utc`."""
        payload: dict[str, Any] = {"start": to_utc_iso(start_utc), "end": to_utc_iso(end_utc), "reason": reason}
        if notes:
            payload["notes"] = notes
        body = await self._request("POST", "/me/ooo", version=None, json=payload)
        return parse_ooo(body["data"])

    async def delete_out_of_office(self, ooo_id: int) -> None:
        await self._request("DELETE", f"/me/ooo/{int(ooo_id)}", version=None)
