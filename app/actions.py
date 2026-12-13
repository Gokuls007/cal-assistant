"""Pending actions: the confirmation gate between the model and cal.com writes.

The `propose_*` tools only create a `PendingAction` holding the exact API payload.
Nothing is written until `execute` runs it, which happens when the user clicks the
card's button, or says yes in a later turn (the model then calls `confirm_action`).
The model can never approve a proposal in the same turn it made it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

from app.calcom import Booking, CalComClient, CalComError, Slot, short_title
from app.timeutil import TimeFmt, window

Kind = Literal["book", "reschedule", "cancel", "cancel_many", "ooo"]
State = Literal["pending", "executing", "done", "failed", "dismissed", "replaced", "expired"]
Via = Literal["button", "model"]

ACTION_TTL = timedelta(minutes=10)
MAX_ALTERNATIVES = 4

# kind -> (card title, confirm label, dismiss label, danger)
_CARD = {
    "book": ("Book this meeting?", "Book it", "Change something", False),
    "reschedule": ("Move this meeting?", "Move it", "Keep current time", False),
    "cancel": ("Cancel this meeting?", "Cancel meeting", "Keep it", True),
    "cancel_many": ("Cancel these meetings?", "Cancel all", "Keep them", True),
    "ooo": ("Mark yourself out of office?", "Set out of office", "Never mind", False),
}
NO_SLOT_KINDS = ("cancel", "cancel_many", "ooo")  # kinds that don't occupy a slot


# ---------------------------------------------------------------- slot helpers (shared with tools)


def slot_option(slot: Slot, fmt: TimeFmt) -> dict[str, str]:
    """A slot as the model and the UI see it: local date, time, chip label and chip message."""
    local = fmt.local(slot.start)
    return {
        "date": local.date().isoformat(),
        "time": f"{local:%H:%M}",
        "label": fmt.time(slot.start),
        "message": fmt.chip(slot.start),
    }


def nearest_slots(slots: list[Slot], target: datetime, now: datetime, n: int = MAX_ALTERNATIVES) -> list[Slot]:
    """Up to `n` future slots closest to `target`, in time order."""
    future = [s for s in slots if s.start > now and s.start != target]
    closest = sorted(future, key=lambda s: abs((s.start - target).total_seconds()))[:n]
    return sorted(closest, key=lambda s: s.start)


async def day_slots(
    cal: CalComClient,
    fmt: TimeFmt,
    event_type_id: int,
    start: datetime,
    duration: int | None,
    reschedule_uid: str | None = None,
) -> list[Slot]:
    """Fresh free slots for the whole local day containing `start`."""
    day_start, day_end = window(fmt.local(start).date(), None, None, fmt.tz)
    return await cal.slots(event_type_id, day_start, day_end, fmt.tz.key, duration=duration,
                           reschedule_uid=reschedule_uid)


# ---------------------------------------------------------------- the action


@dataclass
class PendingAction:
    """A write waiting for the user's OK. `payload` is sent exactly as stored."""

    id: str
    kind: Kind
    payload: dict[str, Any]
    rows: list[list[Any]]  # [label, value] or [label, value, strike]
    subject: str  # meeting title, for the done card and notes
    who: str  # attendee name, for notes
    created_turn: int
    expires_at: datetime
    # What to re-check right before running.
    event_type_id: int | None = None
    start: datetime | None = None
    duration: int | None = None  # sent to /slots only when the event type has length options
    booking_uid: str | None = None
    booking_uids: tuple[str, ...] = ()  # cancel_many
    previous_start: datetime | None = None  # reschedule: where it was, for Undo
    state: State = "pending"
    result: Booking | None = None
    error: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    def confirm_event(self) -> dict[str, Any]:
        """Data for the `confirm` SSE event."""
        title, yes, no, danger = _CARD[self.kind]
        return {"action_id": self.id, "kind": self.kind, "title": title, "rows": self.rows,
                "confirm_label": yes, "dismiss_label": no, "danger": danger}

    def update_event(self) -> dict[str, Any]:
        """Data for the `action_update` SSE event, reflecting the current state."""
        title, rows = _CARD[self.kind][0], [list(r) for r in self.rows]
        if self.state == "done":
            title = short_title(self.result) if self.result and self.result.title else self.subject
            if self.kind == "book" and self.result:
                emails = [a.email for a in self.result.attendees if a.email]
                if emails:
                    rows.append(["Invite", f"Sent to {emails[0]}"])
            strike_label = {"reschedule": "From", "cancel": "When", "cancel_many": "Meeting"}.get(self.kind)
            rows = [r[:2] + [True] if r[0] == strike_label else r for r in rows]
        out = {"action_id": self.id, "kind": self.kind, "state": self.state, "title": title, "rows": rows,
               "badge": self._badge()}
        if self.can_undo:
            out["undo"] = True
        return out

    @property
    def can_undo(self) -> bool:
        """A finished move can be moved back (through a new card)."""
        return (self.kind == "reschedule" and self.state == "done" and self.result is not None
                and self.previous_start is not None)

    def _badge(self) -> list[str] | None:
        waiting = self.result is not None and self.result.status in ("pending", "unconfirmed")
        if self.state == "done":
            if waiting:
                return ["mute", "Waiting for approval"]
            return {"book": ["ok", "Booked"], "reschedule": ["ok", "Rescheduled"], "cancel": ["bad", "Cancelled"],
                    "cancel_many": ["bad", "Cancelled"], "ooo": ["ok", "Out of office set"]}[self.kind]
        return {
            "dismissed": ["mute", "Not booked" if self.kind == "book" else "No change"],
            "replaced": ["mute", "Replaced by a newer request"],
            "failed": ["bad", "Not done"],
            "expired": ["mute", "Expired"],
        }.get(self.state)


class ActionStore:
    """A session's actions by id (`a1`, `a2`, ...)."""

    def __init__(self) -> None:
        self._actions: dict[str, PendingAction] = {}
        self._seq = 0

    def create(self, *, kind: Kind, created_turn: int, now: datetime, **fields: Any) -> tuple[PendingAction, list[PendingAction]]:
        """Store a new pending action. Older pending actions of the same kind become `replaced`."""
        replaced = [a for a in self._actions.values() if a.kind == kind and a.state == "pending"]
        for old in replaced:
            old.state = "replaced"
        self._seq += 1
        action = PendingAction(id=f"a{self._seq}", kind=kind, created_turn=created_turn,
                               expires_at=now + ACTION_TTL, **fields)
        self._actions[action.id] = action
        return action, replaced

    def get(self, action_id: str) -> PendingAction | None:
        return self._actions.get(action_id.strip())

    def pending(self) -> list[PendingAction]:
        return [a for a in self._actions.values() if a.state == "pending"]


# ---------------------------------------------------------------- running it


@dataclass
class ExecResult:
    """What happened. `changed` means the card needs an `action_update`."""

    ok: bool
    action: PendingAction
    message: str
    changed: bool = True
    alternatives: list[dict[str, str]] = field(default_factory=list)

    @property
    def note(self) -> str:
        """The line added to the chat history after a run."""
        return f"Action {self.action.id} {self.action.state}: {self.message}"


async def execute(
    action: PendingAction,
    *,
    cal: CalComClient,
    fmt: TimeFmt,
    now: datetime,
    via: Via,
    current_turn: int,
) -> ExecResult:
    """Run a pending action at most once, re-checking the slot or booking first."""
    async with action.lock:
        if via == "model" and action.created_turn >= current_turn:
            return ExecResult(False, action, "Refused: the user hasn't confirmed yet. They can click the "
                              "card's button, or say yes in their next message.", changed=False)
        if action.state != "pending":
            return ExecResult(False, action, f"Refused: action {action.id} is already {action.state}, "
                              "so nothing was done.", changed=False)
        if now >= action.expires_at:
            action.state = "expired"
            return ExecResult(False, action, "That confirmation expired after 10 minutes. Propose it again.")
        action.state = "executing"

    try:
        return await _run(action, cal, fmt, now)
    except CalComError as err:
        action.state, action.error = "failed", err.friendly()
        slot_issue = action.kind not in NO_SLOT_KINDS and err.slot_problem
        alternatives = await _alternatives(action, cal, fmt, now) if slot_issue else []
        return ExecResult(False, action, f"Nothing changed. {action.error}", alternatives=alternatives)
    except Exception:
        action.state, action.error = "failed", "unexpected error"
        raise


async def dismiss(action: PendingAction) -> bool:
    """Mark a pending action dismissed. False if it was no longer pending."""
    async with action.lock:
        if action.state != "pending":
            return False
        action.state = "dismissed"
        return True


async def _run(action: PendingAction, cal: CalComClient, fmt: TimeFmt, now: datetime) -> ExecResult:
    if action.kind == "cancel":
        current = await cal.booking(action.payload["uid"])
        if current.status in ("cancelled", "rejected"):
            action.state = "failed"
            return ExecResult(False, action, "That meeting was already cancelled, so nothing changed.")
        booking = await cal.cancel(action.payload["uid"], action.payload.get("cancellationReason"))
        action.state, action.result = "done", booking
        return ExecResult(True, action, f"cancelled {action.subject} ({fmt.label(current.start, current.end)}).")

    if action.kind == "cancel_many":
        return await _cancel_many(action, cal)
    if action.kind == "ooo":
        p = action.payload
        entry = await cal.create_out_of_office(p["start"], p["end"], p["reason"], p.get("notes"))
        action.state = "done"
        return ExecResult(True, action, f"set out of office ({action.subject}), entry id {entry.id}. Nobody can book "
                          "the user then; meetings already booked in that time are unchanged.")

    assert action.start is not None and action.event_type_id is not None
    if action.start <= now:
        action.state = "failed"
        return ExecResult(False, action, "That time has already passed, so nothing changed.",
                          alternatives=await _alternatives(action, cal, fmt, now))
    slots = await day_slots(cal, fmt, action.event_type_id, action.start, action.duration, action.booking_uid)
    if not any(s.start == action.start for s in slots):
        action.state = "failed"
        options = [slot_option(s, fmt) for s in nearest_slots(slots, action.start, now)]
        return ExecResult(False, action, f"{fmt.chip(action.start)} was just taken, so nothing changed.",
                          alternatives=options)

    if action.kind == "book":
        booking = await cal.create_booking(action.payload)
        what = "booked"
        when = f"for {fmt.label(booking.start, booking.end)}"
    else:
        p = action.payload
        booking = await cal.reschedule(p["uid"], action.start, p.get("reschedulingReason"), p.get("rescheduledBy"))
        what = "moved"
        when = f"to {fmt.label(booking.start, booking.end)}"
    action.state, action.result = "done", booking
    who = f" with {action.who}" if action.who else ""
    waiting = " It's waiting for approval." if booking.status in ("pending", "unconfirmed") else ""
    return ExecResult(True, action, f"{what} {action.subject}{who} {when}, uid {booking.uid}.{waiting}")


async def _cancel_many(action: PendingAction, cal: CalComClient) -> ExecResult:
    """Cancel each meeting in turn. One failure doesn't stop the rest; the note says what happened."""
    reason = action.payload.get("cancellationReason")
    done, skipped, failed = [], [], []
    for uid in action.booking_uids:
        try:
            current = await cal.booking(uid)
            if current.status in ("cancelled", "rejected"):
                skipped.append(short_title(current))
                continue
            await cal.cancel(uid, reason)
            done.append(short_title(current))
        except CalComError as err:
            failed.append(f"{uid} ({err.friendly()})")
    action.state = "done" if done else "failed"
    parts = [f"cancelled {len(done)} meeting{'s' if len(done) != 1 else ''}: {', '.join(done)}" if done else "cancelled nothing"]
    if skipped:
        parts.append(f"already cancelled: {', '.join(skipped)}")
    if failed:
        parts.append(f"failed: {', '.join(failed)}")
        action.error = "; ".join(failed)
    return ExecResult(bool(done), action, ". ".join(parts) + ".")


async def _alternatives(action: PendingAction, cal: CalComClient, fmt: TimeFmt, now: datetime) -> list[dict[str, str]]:
    if action.start is None or action.event_type_id is None:
        return []
    try:
        slots = await day_slots(cal, fmt, action.event_type_id, action.start, action.duration, action.booking_uid)
    except CalComError:
        return []
    return [slot_option(s, fmt) for s in nearest_slots(slots, action.start, now)]
