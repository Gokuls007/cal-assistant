"""Local <-> UTC conversion, display formatting and the date table for the prompt.

The model only ever speaks local wall-clock time (`YYYY-MM-DD` and `HH:MM`, 24-hour).
Everything here turns that into timezone-aware datetimes, and back into labels.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc

# Vague parts of the day, as local [from, to) windows.
DAY_PARTS: dict[str, tuple[str, str]] = {
    "morning": ("09:00", "12:00"),
    "afternoon": ("12:00", "17:00"),
    "evening": ("17:00", "20:00"),
}

_WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def zone(name: str) -> ZoneInfo:
    """A ZoneInfo, with a readable error for unknown names."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"'{name}' is not a known timezone (use an IANA name like Europe/London)") from exc


def parse_date(value: str) -> date:
    """Parse `YYYY-MM-DD`."""
    try:
        return date.fromisoformat(value.strip())
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"date '{value}' must look like YYYY-MM-DD") from exc


def parse_clock(value: str) -> int:
    """Parse `HH:MM` (24-hour) into minutes after midnight. `24:00` means end of day."""
    try:
        hh, mm = value.strip().split(":")
        h, m = int(hh), int(mm)
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"time '{value}' must look like HH:MM (24-hour)") from exc
    if not (0 <= m < 60 and (0 <= h < 24 or (h == 24 and m == 0))):
        raise ValueError(f"time '{value}' is not a valid 24-hour time")
    return h * 60 + m


def local_datetime(day: date, hhmm: str, tz: ZoneInfo) -> datetime:
    """Local wall-clock time as an aware datetime. Rejects times skipped by a DST change."""
    minutes = parse_clock(hhmm)
    if minutes == 24 * 60:
        return datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=tz)
    naive = datetime.combine(day, time(minutes // 60, minutes % 60))
    aware = naive.replace(tzinfo=tz)
    if aware.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != naive:
        raise ValueError(f"{hhmm} on {day.isoformat()} doesn't exist in {tz.key} (the clocks jump forward)")
    return aware


def to_utc(dt: datetime) -> datetime:
    """Convert an aware datetime to UTC."""
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(UTC)


def window(day: date, from_hhmm: str | None, to_hhmm: str | None, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Local [start, end) for a day, defaulting to the whole day."""
    start = local_datetime(day, from_hhmm or "00:00", tz)
    end = local_datetime(day, to_hhmm or "24:00", tz)
    if end <= start:
        raise ValueError("the end of the window must be after its start")
    return start, end


def is_future(dt: datetime, now: datetime) -> bool:
    """True if `dt` is strictly after `now`."""
    return dt > now


def date_table(now: datetime, tz: ZoneInfo, days: int = 14) -> str:
    """The `Now:` line plus a 14-day table, so the model resolves weekdays correctly."""
    local = now.astimezone(tz)
    lines = [f"Now: {_WEEKDAYS[local.weekday()]} {local:%Y-%m-%d %H:%M} ({tz.key}, {local.tzname()})"]
    for i in range(days):
        d = local.date() + timedelta(days=i)
        tag = "  today" if i == 0 else "  tomorrow" if i == 1 else "  (a week out: only for 'next <day>' or a date)" if i >= 7 else ""
        lines.append(f"{_WEEKDAYS[d.weekday()]} {d.isoformat()}{tag}")
    return "\n".join(lines)


@dataclass(frozen=True)
class TimeFmt:
    """The one formatter shared by tool results and UI cards."""

    tz: ZoneInfo
    hour24: bool = False

    def local(self, dt: datetime) -> datetime:
        return dt.astimezone(self.tz)

    def time(self, dt: datetime, short: bool = False) -> str:
        """`2:30 PM` (`2 PM` when short and on the hour) or `14:30`."""
        t = self.local(dt)
        if self.hour24:
            return f"{t.hour:02d}:{t.minute:02d}"
        return f"{self._clock12(t.hour, t.minute, short)} {'AM' if t.hour < 12 else 'PM'}"

    def clock_range(self, start: datetime, end: datetime, short: bool = False) -> str:
        """`2:30–3:00 PM`, `11:30 AM–12:00 PM` or `14:30–15:00`."""
        a, b = self.local(start), self.local(end)
        if self.hour24:
            return f"{self.time(a)}–{self.time(b)}"
        if (a.hour < 12) == (b.hour < 12) and a.date() == b.date():
            return f"{self._clock12(a.hour, a.minute, short)}–{self.time(b, short)}"
        return f"{self.time(a, short)}–{self.time(b, short)}"

    def date(self, value: datetime | date) -> str:
        """`Thu, Dec 17`."""
        d = self.local(value).date() if isinstance(value, datetime) else value
        return f"{_WEEKDAYS[d.weekday()]}, {_MONTHS[d.month - 1]} {d.day}"

    def short_date(self, value: datetime | date) -> str:
        """`Dec 17`."""
        d = self.local(value).date() if isinstance(value, datetime) else value
        return f"{_MONTHS[d.month - 1]} {d.day}"

    def tz_abbr(self, dt: datetime) -> str:
        """`EST` / `EDT`, or the IANA name if the zone has no abbreviation."""
        name = self.local(dt).tzname() or self.tz.key
        return self.tz.key if name.startswith(("+", "-")) else name

    def label(self, start: datetime, end: datetime) -> str:
        """`Thu, Dec 17 · 2:30–3:00 PM EST`."""
        return f"{self.date(start)} · {self.clock_range(start, end)} {self.tz_abbr(start)}"

    def chip(self, start: datetime) -> str:
        """`Thu, Dec 17 at 2:30 PM`: the message a time chip sends."""
        return f"{self.date(start)} at {self.time(start)}"

    def span(self, start: datetime, end: datetime) -> str:
        """`Thu, Dec 17, 12–5 PM` for status lines; the whole day is just the date."""
        a, b = self.local(start), self.local(end)
        if a.time() == time(0) and b - a == timedelta(days=1):
            return self.date(a)
        return f"{self.date(a)}, {self.clock_range(a, b, short=True)}"

    def day_heading(self, day: date, today: date) -> str:
        """`Today · Mon, Dec 14`, `Tomorrow · Tue, Dec 15` or `Wed, Dec 16`."""
        offset = (day - today).days
        if offset == 0:
            return f"Today · {self.date(day)}"
        if offset == 1:
            return f"Tomorrow · {self.date(day)}"
        return self.date(day)

    @staticmethod
    def _clock12(hour: int, minute: int, short: bool) -> str:
        h = hour % 12 or 12
        return str(h) if short and minute == 0 else f"{h}:{minute:02d}"
