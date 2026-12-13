"""Tools the model can call: JSON schemas plus async handlers.

Read tools run at once. Write tools (`propose_*`) validate everything, then create a
pending action and a confirm card; nothing is written to cal.com until it's confirmed.
Handlers never raise to the agent: every failure becomes a short error the model can explain.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from pydantic import BaseModel, Field, ValidationError

from app.actions import day_slots, execute, nearest_slots, slot_option
from app.calcom import Booking, CalComClient, CalComError, EventType, Profile, to_utc_iso
from app.sessions import Session
from app.timeutil import TimeFmt, local_datetime, parse_date, window, zone

EMAIL_RE = re.compile(r"^[^@\s,;<>()]+@[^@\s,;<>()]+\.[A-Za-z]{2,}$")
MAX_SLOTS = 12
MAX_BOOKINGS = 25
MAX_LIST_DAYS = 31
HIDDEN_STATUSES = {"cancelled", "rejected"}
SHOWN_NOTE = "The user sees this as a card. Don't list it again; reply in one short line."
CARD_NOTE = ("A confirm card is on screen. Say one short line pointing at it. Nothing is booked, moved "
             "or cancelled until the user confirms.")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- plumbing


@dataclass
class UIEvent:
    """One SSE event for the browser."""

    type: str
    data: dict[str, Any]


@dataclass
class ToolOutput:
    """`content` goes back to the model as JSON; `events` go to the UI."""

    content: dict[str, Any]
    events: list[UIEvent] = field(default_factory=list)
    ok: bool = True


class ToolError(Exception):
    """A failure the model should explain, with optional nearby free slots."""

    def __init__(self, message: str, alternatives: list[dict[str, str]] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.alternatives = alternatives or []


@dataclass
class ToolContext:
    """Everything a handler needs for one turn."""

    cal: CalComClient
    session: Session
    profile: Profile
    fmt: TimeFmt
    now_fn: Callable[[], datetime] = utcnow
    confirm_allowed: bool = True  # false while the model replies to a button click

    @classmethod
    async def load(
        cls,
        cal: CalComClient,
        session: Session,
        tz_override: str | None = None,
        now_fn: Callable[[], datetime] = utcnow,
    ) -> ToolContext:
        """Build a context, fetching the profile once per session."""
        if session.profile is None:
            session.profile = await cal.me()
        profile = session.profile
        fmt = TimeFmt(zone(tz_override or profile.time_zone), hour24=profile.time_format == 24)
        return cls(cal, session, profile, fmt, now_fn)

    def now(self) -> datetime:
        return self.now_fn()

    def today(self) -> date:
        return self.fmt.local(self.now()).date()

    async def event_types(self) -> list[EventType]:
        """Event types, cached for 5 minutes."""
        cached = self.session.cached_event_types()
        if cached is not None:
            return cached
        types = await self.cal.event_types(self.profile.username)
        self.session.store_event_types(types)
        return types


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args: type[BaseModel]
    run: Callable[[ToolContext, Any], Awaitable[ToolOutput]]
    status: Callable[[ToolContext, Any], str]

    def schema(self) -> dict[str, Any]:
        """Neutral tool definition: name, description, JSON-schema parameters."""
        return {"name": self.name, "description": self.description,
                "parameters": clean_schema(self.args.model_json_schema())}


def clean_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Drop pydantic titles and turn `X | None` into plain optional `X`, for any provider."""
    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            any_of = node.get("anyOf")
            if isinstance(any_of, list):
                non_null = [s for s in any_of if s.get("type") != "null"]
                if len(non_null) == 1:
                    merged = {**{k: v for k, v in node.items() if k != "anyOf"}, **non_null[0]}
                    return walk(merged)
            return {k: walk(v) for k, v in node.items() if k != "title" and not (k == "default" and v is None)}
        if isinstance(node, list):
            return [walk(x) for x in node]
        return node

    cleaned = walk(schema)
    cleaned.setdefault("properties", {})
    cleaned["type"] = "object"
    return cleaned


# ---------------------------------------------------------------- arguments


class NoArgs(BaseModel):
    pass


class FindSlotsArgs(BaseModel):
    event_type_id: int = Field(description="Event type id from the context or get_event_types.")
    date: str = Field(description="Local date, YYYY-MM-DD.")
    from_time: str | None = Field(None, description="Local start of the window, HH:MM 24-hour. Default: start of day.")
    to_time: str | None = Field(None, description="Local end of the window, HH:MM 24-hour. Default: end of day.")
    duration_minutes: int | None = Field(None, description="Only for event types with several allowed lengths.")
    reschedule_booking_uid: str | None = Field(None, description="When finding a new time for an existing booking.")
    show_to_user: bool = Field(True, description="True to show the slots as clickable chips; false for a silent lookup.")


class ListBookingsArgs(BaseModel):
    start_date: str = Field(description="First local date, YYYY-MM-DD.")
    end_date: str | None = Field(None, description="Last local date, inclusive, YYYY-MM-DD. Default: start_date.")
    attendee: str | None = Field(None, description="Filter by attendee name or email.")
    include_cancelled: bool = Field(False, description="Include cancelled and rejected bookings.")
    show_to_user: bool = Field(True, description="True to show an agenda card; false when only looking a meeting up.")


class ProposeBookingArgs(BaseModel):
    event_type_id: int = Field(description="Event type id.")
    date: str = Field(description="Local date, YYYY-MM-DD.")
    time: str = Field(description="Local start time, HH:MM 24-hour. Must be a free slot.")
    attendee_name: str = Field(description="Attendee's full name, as the user gave it.")
    attendee_email: str = Field(description="Attendee's email. Never invent one.")
    attendee_time_zone: str | None = Field(None, description="IANA timezone if the user said where they are. Default: the user's.")
    guests: list[str] | None = Field(None, description="Extra guest emails.")
    notes: str | None = Field(None, description="Short purpose of the meeting, e.g. 'Intro call with a candidate'.")
    duration_minutes: int | None = Field(None, description="Only for event types with several allowed lengths.")


class ProposeRescheduleArgs(BaseModel):
    booking_uid: str = Field(description="uid from list_bookings.")
    date: str = Field(description="New local date, YYYY-MM-DD.")
    time: str = Field(description="New local start time, HH:MM 24-hour. Must be a free slot.")
    reason: str | None = Field(None, description="Reason, if the user gave one.")


class ProposeCancelArgs(BaseModel):
    booking_uid: str = Field(description="uid from list_bookings.")
    reason: str | None = Field(None, description="Reason, if the user gave one. It goes to the attendees.")


class ConfirmArgs(BaseModel):
    action_id: str = Field(description="The action_id from an earlier propose_ result.")


# ---------------------------------------------------------------- shared helpers


async def _event_type(ctx: ToolContext, event_type_id: int) -> EventType:
    for et in await ctx.event_types():
        if et.id == event_type_id:
            return et
    raise ToolError(f"There's no event type with id {event_type_id}. Use an id from the context.")


def _duration(et: EventType, requested: int | None) -> tuple[int, int | None]:
    """(meeting length, value for the `duration`/`lengthInMinutes` params or None)."""
    if requested is None or requested == et.length:
        return et.length, (et.length if et.length_options else None)
    if requested in et.length_options:
        return requested, requested
    allowed = sorted({et.length, *et.length_options})
    raise ToolError(f"'{et.title}' can't be {requested} min (allowed: {', '.join(map(str, allowed))} min). "
                    "Pick an event type with that length.")


async def _live_booking(ctx: ToolContext, uid: str) -> Booking:
    try:
        booking = await ctx.cal.booking(uid.strip())
    except CalComError as err:
        if err.status == 404:
            raise ToolError(f"No booking with uid {uid}. Look it up with list_bookings.") from err
        raise
    if booking.status in HIDDEN_STATUSES:
        raise ToolError(f"'{booking.title}' is already {booking.status}.")
    if booking.end <= ctx.now():
        raise ToolError(f"'{booking.title}' has already happened.")
    return booking


def _who(b: Booking) -> str:
    return ", ".join(a.name or a.email for a in b.attendees) or "no attendees"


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


def _check_email(value: str, what: str) -> str:
    email = value.strip()
    if not EMAIL_RE.match(email):
        raise ToolError(f"'{value}' doesn't look like a valid email for the {what}. Ask the user for it.")
    return email


def _future_start(ctx: ToolContext, day_str: str, time_str: str) -> datetime:
    start = local_datetime(parse_date(day_str), time_str, ctx.fmt.tz)
    if start <= ctx.now():
        raise ToolError(f"{ctx.fmt.chip(start)} is in the past. Pick a later time.")
    return start


async def _require_free(ctx: ToolContext, event_type_id: int, start: datetime, duration: int | None,
                        reschedule_uid: str | None = None) -> None:
    slots = await day_slots(ctx.cal, ctx.fmt, event_type_id, start, duration, reschedule_uid)
    if not any(s.start == start for s in slots):
        options = [slot_option(s, ctx.fmt) for s in nearest_slots(slots, start, ctx.now())]
        tail = " Offer these instead." if options else " Nothing else is free that day; try another day."
        raise ToolError(f"{ctx.fmt.chip(start)} isn't free.{tail}", alternatives=options)


def _propose(ctx: ToolContext, kind: str, summary: str, **fields: Any) -> ToolOutput:
    action, replaced = ctx.session.actions.create(kind=kind, created_turn=ctx.session.turn, now=ctx.now(), **fields)
    events = [UIEvent("action_update", old.update_event()) for old in replaced]
    events.append(UIEvent("confirm", action.confirm_event()))
    return ToolOutput({"status": "awaiting_confirmation", "action_id": action.id, "summary": summary,
                       "note": CARD_NOTE}, events)


# ---------------------------------------------------------------- handlers


async def get_event_types(ctx: ToolContext, _: NoArgs) -> ToolOutput:
    out = []
    for et in await ctx.event_types():
        item: dict[str, Any] = {"id": et.id, "title": et.title, "length": et.length}
        if et.length_options:
            item["length_options"] = list(et.length_options)
        if et.hidden:
            item["hidden"] = True
        if et.requires_confirmation:
            item["requires_confirmation"] = True
        out.append(item)
    return ToolOutput({"event_types": out})


async def find_available_slots(ctx: ToolContext, a: FindSlotsArgs) -> ToolOutput:
    et = await _event_type(ctx, a.event_type_id)
    minutes, duration = _duration(et, a.duration_minutes)
    current: Booking | None = None
    if a.reschedule_booking_uid:
        current = await _live_booking(ctx, a.reschedule_booking_uid)
        minutes, duration = current.duration, (current.duration if current.duration != et.length or et.length_options else None)
    start, end = window(parse_date(a.date), a.from_time, a.to_time, ctx.fmt.tz)
    now = ctx.now()
    if end <= now:
        raise ToolError(f"{ctx.fmt.span(start, end)} is already in the past.")
    slots = await ctx.cal.slots(et.id, max(start, now), end, ctx.fmt.tz.key, duration=duration,
                                reschedule_uid=current.uid if current else None)
    free = [s for s in slots if start <= s.start < end and s.start > now
            and not (current and s.start == current.start)]
    options = [slot_option(s, ctx.fmt) for s in free[:MAX_SLOTS]]
    span = ctx.fmt.span(start, end)
    content: dict[str, Any] = {
        "window": span, "event_type": et.title, "length_minutes": minutes, "count": len(free),
        "slots": [{"date": o["date"], "time": o["time"], "label": o["label"]} for o in options],
    }
    events = []
    if not free:
        content["note"] = "No free slots in this window. Offer another window or day."
    elif a.show_to_user:
        events.append(UIEvent("slots", {"title": f"{span} · {minutes} min", "slots": options}))
        content["note"] = SHOWN_NOTE
    if len(free) > MAX_SLOTS:
        content["truncated"] = f"showing the first {MAX_SLOTS} of {len(free)}"
    return ToolOutput(content, events)


async def list_bookings(ctx: ToolContext, a: ListBookingsArgs) -> ToolOutput:
    first = parse_date(a.start_date)
    last = parse_date(a.end_date) if a.end_date else first
    if last < first:
        raise ToolError("end_date is before start_date.")
    if (last - first).days >= MAX_LIST_DAYS:
        raise ToolError(f"That range is too long; ask for at most {MAX_LIST_DAYS} days.")
    start, end = window(first, None, None, ctx.fmt.tz)[0], window(last, None, None, ctx.fmt.tz)[1]
    who = (a.attendee or "").strip() or None
    by_email = bool(who and "@" in who)
    found = await ctx.cal.bookings(after_start=start, before_end=end,
                                   attendee_email=who if by_email else None,
                                   attendee_name=None if by_email else who)
    if not a.include_cancelled:
        found = [b for b in found if b.status not in HIDDEN_STATUSES]
    found.sort(key=lambda b: b.start)
    fmt, now = ctx.fmt, ctx.now()
    items = []
    for b in found[:MAX_BOOKINGS]:
        local = fmt.local(b.start)
        item: dict[str, Any] = {
            "uid": b.uid, "title": b.title, "date": local.date().isoformat(),
            "start": f"{local:%H:%M}", "end": f"{fmt.local(b.end):%H:%M}", "label": fmt.label(b.start, b.end),
            "attendees": [f"{x.name} <{x.email}>" for x in b.attendees], "status": b.status,
            "duration": b.duration,
        }
        if b.location:
            item["location"] = b.location
        if b.end <= now:
            item["already_ended"] = True
        items.append(item)
    range_label = fmt.date(first) if first == last else f"{fmt.short_date(first)} – {fmt.short_date(last)}"
    content: dict[str, Any] = {"range": range_label, "count": len(found), "bookings": items}
    if len(found) > MAX_BOOKINGS:
        content["truncated"] = f"showing the first {MAX_BOOKINGS} of {len(found)}"
    events = []
    if not found:
        content["note"] = "No meetings in this range."
    elif a.show_to_user:
        events.append(UIEvent("bookings", {"title": range_label, "groups": agenda_groups(found[:MAX_BOOKINGS], fmt, ctx.today())}))
        content["note"] = SHOWN_NOTE
    return ToolOutput(content, events)


def agenda_groups(bookings: list[Booking], fmt: TimeFmt, today: date) -> list[dict[str, Any]]:
    """Bookings grouped by local day, as the agenda card and side panel draw them."""
    groups: list[dict[str, Any]] = []
    for b in bookings:
        day = fmt.local(b.start).date()
        heading = fmt.day_heading(day, today)
        if not groups or groups[-1]["label"] != heading:
            groups.append({"label": heading, "items": []})
        title = short_title(b)
        groups[-1]["items"].append({
            "uid": b.uid, "time_label": fmt.time(b.start), "title": title, "who": _who(b),
            "duration": b.duration, "status": b.status,
            "ref": f"{title} with {_who(b)} on {fmt.short_date(b.start)} at {fmt.time(b.start)}"
                   if title != b.title else f"{title} on {fmt.short_date(b.start)} at {fmt.time(b.start)}",
        })
    return groups


async def propose_booking(ctx: ToolContext, a: ProposeBookingArgs) -> ToolOutput:
    et = await _event_type(ctx, a.event_type_id)
    minutes, duration = _duration(et, a.duration_minutes)
    name = a.attendee_name.strip()
    if not name:
        raise ToolError("I need the attendee's name. Ask the user.")
    email = _check_email(a.attendee_email, "attendee")
    guests = [_check_email(g, "guest") for g in a.guests or [] if g.strip()]
    attendee_tz = zone(a.attendee_time_zone) if a.attendee_time_zone else ctx.fmt.tz
    start = _future_start(ctx, a.date, a.time)
    end = start + timedelta(minutes=minutes)
    await _require_free(ctx, et.id, start, duration)

    payload: dict[str, Any] = {
        "start": to_utc_iso(start),
        "eventTypeId": et.id,
        "attendee": {"name": name, "email": email, "timeZone": attendee_tz.key},
        "metadata": {"source": "cal-assistant"},
    }
    if guests:
        payload["guests"] = guests
    if et.length_options:
        payload["lengthInMinutes"] = minutes
    notes = (a.notes or "").strip()
    if notes:
        if "notes" in et.booking_field_slugs:
            payload["bookingFieldsResponses"] = {"notes": notes[:1000]}
        else:
            payload["metadata"]["notes"] = notes[:500]

    rows: list[list[Any]] = [["When", ctx.fmt.label(start, end)], ["With", f"{name} · {email}"],
                             ["Type", f"{et.title} · {minutes} min" if et.length_options else et.title]]
    if guests:
        rows.append(["Guests", ", ".join(guests)])
    if attendee_tz.key != ctx.fmt.tz.key:
        theirs = TimeFmt(attendee_tz, ctx.fmt.hour24)
        rows.append(["Their time", f"{theirs.date(start)} · {theirs.time(start)} {theirs.tz_abbr(start)}"])
    if notes:
        rows.append(["Note", notes])
    if et.requires_confirmation:
        rows.append(["Heads-up", "This event type needs approval after booking"])
    return _propose(ctx, "book", f"Book {et.title} with {name} on {ctx.fmt.label(start, end)}",
                    payload=payload, rows=rows, subject=et.title, who=name,
                    event_type_id=et.id, start=start, duration=duration)


async def propose_reschedule(ctx: ToolContext, a: ProposeRescheduleArgs) -> ToolOutput:
    booking = await _live_booking(ctx, a.booking_uid)
    if booking.event_type_id is None:
        raise ToolError("This booking has no event type, so I can't check new times for it.")
    et = next((t for t in await ctx.event_types() if t.id == booking.event_type_id), None)
    duration = booking.duration if et is None or et.length_options or booking.duration != et.length else None
    start = _future_start(ctx, a.date, a.time)
    end = start + timedelta(minutes=booking.duration)
    if start == booking.start:
        raise ToolError(f"'{booking.title}' is already at {ctx.fmt.chip(start)}.")
    await _require_free(ctx, booking.event_type_id, start, duration, reschedule_uid=booking.uid)

    payload: dict[str, Any] = {"uid": booking.uid, "start": to_utc_iso(start), "rescheduledBy": ctx.profile.email}
    reason = (a.reason or "").strip()
    if reason:
        payload["reschedulingReason"] = reason
    rows: list[list[Any]] = [["What", f"{short_title(booking)} · {_who(booking)}"],
                             ["From", ctx.fmt.label(booking.start, booking.end)],
                             ["To", ctx.fmt.label(start, end)]]
    if reason:
        rows.append(["Reason", reason])
    return _propose(ctx, "reschedule", f"Move {booking.title} to {ctx.fmt.label(start, end)}",
                    payload=payload, rows=rows, subject=short_title(booking), who=_who(booking),
                    event_type_id=booking.event_type_id, start=start, duration=duration, booking_uid=booking.uid)


async def propose_cancel(ctx: ToolContext, a: ProposeCancelArgs) -> ToolOutput:
    booking = await _live_booking(ctx, a.booking_uid)
    payload: dict[str, Any] = {"uid": booking.uid}
    reason = (a.reason or "").strip()
    if reason:
        payload["cancellationReason"] = reason
    rows: list[list[Any]] = [["What", f"{short_title(booking)} · {_who(booking)}"],
                             ["When", ctx.fmt.label(booking.start, booking.end)]]
    if reason:
        rows.append(["Reason", reason])
    return _propose(ctx, "cancel", f"Cancel {booking.title} on {ctx.fmt.label(booking.start, booking.end)}",
                    payload=payload, rows=rows, subject=short_title(booking), who=_who(booking), booking_uid=booking.uid)


async def confirm_action(ctx: ToolContext, a: ConfirmArgs) -> ToolOutput:
    action = ctx.session.actions.get(a.action_id)
    if action is None:
        raise ToolError(f"There's no action {a.action_id}.")
    if not ctx.confirm_allowed:
        raise ToolError("Not now: only the user can approve actions, by clicking a card or saying yes.")
    result = await execute(action, cal=ctx.cal, fmt=ctx.fmt, now=ctx.now(), via="model",
                           current_turn=ctx.session.turn)
    events = [UIEvent("action_update", action.update_event())] if result.changed else []
    content: dict[str, Any] = {"ok": result.ok, "state": action.state, "message": result.message}
    if result.alternatives:
        content["alternatives"] = [{"date": o["date"], "time": o["time"], "label": o["label"]} for o in result.alternatives]
        events.append(UIEvent("slots", {"title": "Closest openings", "slots": result.alternatives}))
    if result.ok:
        events.append(UIEvent("refresh_upcoming", {}))
    return ToolOutput(content, events, ok=result.ok)


# ---------------------------------------------------------------- status lines


def _safe(fn: Callable[[ToolContext, Any], str], fallback: str) -> Callable[[ToolContext, Any], str]:
    def wrapped(ctx: ToolContext, a: Any) -> str:
        try:
            return fn(ctx, a)
        except Exception:
            return fallback
    return wrapped


def _slots_status(ctx: ToolContext, a: FindSlotsArgs) -> str:
    return f"Checking {ctx.fmt.span(*window(parse_date(a.date), a.from_time, a.to_time, ctx.fmt.tz))}"


def _list_status(ctx: ToolContext, a: ListBookingsArgs) -> str:
    first = parse_date(a.start_date)
    last = parse_date(a.end_date) if a.end_date else first
    if not a.show_to_user:
        return "Finding the meeting"
    return f"Checking {ctx.fmt.date(first)}" if first == last else \
        f"Checking {ctx.fmt.short_date(first)} to {ctx.fmt.short_date(last)}"


def _book_status(ctx: ToolContext, a: ProposeBookingArgs) -> str:
    start = local_datetime(parse_date(a.date), a.time, ctx.fmt.tz)
    return f"Checking {ctx.fmt.time(start)} {ctx.fmt.date(start)}"


def _confirm_status(ctx: ToolContext, a: ConfirmArgs) -> str:
    action = ctx.session.actions.get(a.action_id)
    return {"book": "Booking", "reschedule": "Moving the meeting", "cancel": "Cancelling"}.get(
        action.kind if action else "", "Confirming")


TOOLS: dict[str, Tool] = {t.name: t for t in [
    Tool("get_event_types",
         "List the user's event types (id, title, length, allowed lengths). They're also in the context.",
         NoArgs, get_event_types, lambda ctx, a: "Looking up your event types"),
    Tool("find_available_slots",
         "Free start times on one local date, optionally within a local window. Call this before suggesting "
         "or booking any time. Set reschedule_booking_uid when moving a meeting.",
         FindSlotsArgs, find_available_slots, _safe(_slots_status, "Checking availability")),
    Tool("list_bookings",
         "The user's meetings between two local dates (inclusive). Use show_to_user=false to resolve "
         "references like 'my 3pm' without showing a card.",
         ListBookingsArgs, list_bookings, _safe(_list_status, "Checking your calendar")),
    Tool("propose_booking",
         "Propose a new booking. Checks everything and shows a confirm card. It does NOT book: the user confirms.",
         ProposeBookingArgs, propose_booking, _safe(_book_status, "Checking the time")),
    Tool("propose_reschedule",
         "Propose moving a booking to a new free time. Shows a confirm card; it does NOT move anything yet.",
         ProposeRescheduleArgs, propose_reschedule, lambda ctx, a: "Checking the new time"),
    Tool("propose_cancel",
         "Propose cancelling a booking. Shows a confirm card; it does NOT cancel anything yet.",
         ProposeCancelArgs, propose_cancel, lambda ctx, a: "Looking up the meeting"),
    Tool("confirm_action",
         "Run a proposed action, ONLY after the user explicitly said yes in a message after the card appeared. "
         "Never call it in the same turn as the proposal.",
         ConfirmArgs, confirm_action, _safe(_confirm_status, "Confirming")),
]}


def tool_schemas() -> list[dict[str, Any]]:
    """All tool definitions in the neutral format the LLM adapters convert."""
    return [t.schema() for t in TOOLS.values()]


def status_line(name: str, raw_args: dict[str, Any], ctx: ToolContext) -> str:
    """A human line for the UI before the tool runs, e.g. 'Checking Thu, Dec 17, 12–5 PM'."""
    tool = TOOLS.get(name)
    if tool is None:
        return "Working"
    try:
        return tool.status(ctx, tool.args.model_validate(raw_args or {}))
    except ValidationError:
        return "Working"


async def run_tool(name: str, raw_args: dict[str, Any] | None, ctx: ToolContext) -> ToolOutput:
    """Validate arguments and run a tool. Every failure comes back as an error result."""
    tool = TOOLS.get(name)
    if tool is None:
        return ToolOutput({"error": f"Unknown tool '{name}'."}, ok=False)
    try:
        args = tool.args.model_validate(raw_args or {})
    except ValidationError as err:
        problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'arguments'}: {e['msg']}" for e in err.errors()[:5])
        return ToolOutput({"error": f"Invalid arguments. {problems}"}, ok=False)
    try:
        return await tool.run(ctx, args)
    except ToolError as err:
        content: dict[str, Any] = {"error": err.message}
        events = []
        if err.alternatives:
            content["alternatives"] = [{"date": o["date"], "time": o["time"], "label": o["label"]} for o in err.alternatives]
            content["note"] = "The alternatives are shown to the user as clickable chips."
            events.append(UIEvent("slots", {"title": "Closest openings", "slots": err.alternatives}))
        return ToolOutput(content, events, ok=False)
    except CalComError as err:
        return ToolOutput({"error": err.friendly()}, ok=False)
    except ValueError as err:  # bad dates, times or timezones from timeutil
        return ToolOutput({"error": str(err)}, ok=False)
