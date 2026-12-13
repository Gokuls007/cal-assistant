"""FastAPI app: the web UI, a small JSON API and Server-Sent Event streams for chat turns.

    uvicorn app.main:app --reload

Each chat turn or card click runs the agent in a background task that pushes UI events into a
queue; the response streams them to the browser as `event: <type>` / `data: <json>` frames.
The task is not cancelled if the browser goes away, so a confirmed action always finishes.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent import Agent, Emit
from app.briefing import build_briefing
from app.calcom import CalComClient, CalComError, booking_notes, join_url, place_label, short_title, to_utc_iso
from app.config import Settings, get_settings
from app.llm import create_llm
from app.llm.base import LLM, LLMError, Message
from app.sessions import Session, SessionStore
from app.timeutil import TimeFmt, parse_date, window, zone
from app.tools import HIDDEN_STATUSES, ToolContext, UIEvent, agenda_groups, utcnow

log = logging.getLogger(__name__)

STATIC = Path(__file__).resolve().parent / "static"
UPCOMING_DAYS = 14
MAX_MESSAGE_CHARS = 8000
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


# ---------------------------------------------------------------- request bodies


class ChatIn(BaseModel):
    session_id: str = Field("", max_length=64)
    message: str = Field(..., max_length=MAX_MESSAGE_CHARS)
    mode: str | None = None
    ref: str | None = Field(None, max_length=80)


class ActionIn(BaseModel):
    session_id: str = Field("", max_length=64)
    mode: str | None = None


class MoveIn(BaseModel):
    session_id: str = Field("", max_length=64)
    uid: str = Field(..., max_length=80)
    date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    time: str = Field(..., pattern=r"^\d{2}:\d{2}$")


WEEK_DAYS = 7
DAY_FIRST_HOUR, DAY_LAST_HOUR = 8, 19  # the week grid widens to fit earlier or later meetings


def monday_of(day: date) -> date:
    return day - timedelta(days=day.weekday())


# ---------------------------------------------------------------- SSE plumbing


def sse_frame(event: UIEvent) -> str:
    return f"event: {event.type}\ndata: {json.dumps(event.data, ensure_ascii=False)}\n\n"


class _BrokenLLM:
    """Stands in when no LLM is configured, so the UI can still load and show the problem."""

    provider, model = "none", "none"

    def __init__(self, reason: str) -> None:
        self.reason = reason

    async def complete(self, *args: Any, **kwargs: Any) -> Any:
        raise LLMError(self.reason)


class Runtime:
    """Long-lived objects shared by all requests."""

    def __init__(self, settings: Settings, cal: CalComClient, llm: LLM, *,
                 now_fn: Callable[[], datetime] = utcnow, llm_error: str | None = None) -> None:
        self.settings = settings
        self.cal = cal
        self.llm = llm
        self.llm_error = llm_error
        self.now_fn = now_fn
        self.agent = Agent(llm, cal, tz_override=settings.user_timezone, default_mode=settings.default_mode,
                           now_fn=now_fn)
        self.sessions = SessionStore()
        self.meta = Session(id="app")  # caches the profile and event types for /api/me and /api/upcoming
        self.tasks: set[asyncio.Task[None]] = set()

    async def context(self) -> ToolContext:
        return await ToolContext.load(self.cal, self.meta, self.settings.user_timezone, self.now_fn)

    def stream(self, run: Callable[[Emit], Awaitable[None]]) -> StreamingResponse:
        """Run `run` in the background and stream every event it emits."""
        queue: asyncio.Queue[UIEvent | None] = asyncio.Queue()

        async def emit(event: UIEvent) -> None:
            await queue.put(event)

        async def runner() -> None:
            try:
                await run(emit)
            except Exception:  # never leave the browser waiting on a crashed turn
                log.exception("turn crashed")
                await queue.put(UIEvent("error", {"message": "Something went wrong on my side. Try again."}))
                await queue.put(UIEvent("done", {}))
            finally:
                await queue.put(None)

        task = asyncio.create_task(runner())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

        async def body() -> AsyncIterator[str]:
            yield ": stream open\n\n"
            while (event := await queue.get()) is not None:
                yield sse_frame(event)

        return StreamingResponse(body(), media_type="text/event-stream", headers=SSE_HEADERS)


def build_runtime(settings: Settings) -> Runtime:
    cal = CalComClient(settings.cal_api_key.get_secret_value(), settings.cal_api_base_url)
    try:
        llm: LLM = create_llm(settings)
        error = None
    except Exception as err:  # missing key or unknown provider: keep serving, report it in /api/me
        error = str(err) or "No LLM is configured. Set ANTHROPIC_API_KEY or OPENAI_API_KEY in .env."
        llm = _BrokenLLM(error)
    return Runtime(settings, cal, llm, llm_error=error)


# ---------------------------------------------------------------- the app


def create_app(runtime: Runtime | None = None) -> FastAPI:
    """Build the app. Tests pass a `Runtime` with mocked clients; otherwise it's built from .env."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = app.state.runtime is None
        if owned:
            app.state.runtime = build_runtime(get_settings())
        yield
        rt: Runtime = app.state.runtime
        if rt.tasks:
            await asyncio.wait(rt.tasks, timeout=20)
        if owned:
            await rt.cal.aclose()

    app = FastAPI(title="Cal assistant", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.runtime = runtime

    def rt(request: Request) -> Runtime:
        return request.app.state.runtime

    @app.exception_handler(CalComError)
    async def calcom_failed(request: Request, err: CalComError) -> JSONResponse:
        return JSONResponse({"error": err.friendly()}, status_code=502)

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/me")
    async def me(request: Request) -> dict[str, Any]:
        r = rt(request)
        ctx = await r.context()
        p, fmt = ctx.profile, ctx.fmt
        types = await ctx.event_types()
        return {
            "name": p.name, "username": p.username, "time_zone": fmt.tz.key,
            "tz_abbr": fmt.tz_abbr(ctx.now()), "hour24": fmt.hour24,
            "event_types": [{"id": t.id, "title": t.title, "length": t.length} for t in types if not t.hidden],
            "default_mode": r.settings.default_mode,
            "llm": {"provider": r.llm.provider, "model": r.llm.model, "error": r.llm_error},
        }

    @app.get("/api/upcoming")
    async def upcoming(request: Request) -> dict[str, Any]:
        r = rt(request)
        ctx = await r.context()
        now, today = ctx.now(), ctx.today()
        start = window(today, None, None, ctx.fmt.tz)[0]
        end = window(today + timedelta(days=UPCOMING_DAYS - 1), None, None, ctx.fmt.tz)[1]
        found = await r.cal.bookings(after_start=start, before_end=end)
        active = sorted((b for b in found if b.status not in HIDDEN_STATUSES), key=lambda b: b.start)
        live = [b for b in active if b.end > now]
        return {"groups": agenda_groups(live, ctx.fmt, today), "count": len(live),
                "briefing": build_briefing(active, now, ctx.fmt, ctx.profile.name)}

    @app.get("/api/week")
    async def week(request: Request, start: str | None = Query(None, max_length=10)) -> dict[str, Any]:
        """Seven days from the Monday of `start` (default: this week) for the week grid."""
        r = rt(request)
        ctx = await r.context()
        fmt, now, today = ctx.fmt, ctx.now(), ctx.today()
        try:
            # On a weekend the useful week is the coming one.
            first = monday_of(parse_date(start)) if start else monday_of(today + timedelta(days=2 if today.weekday() >= 5 else 0))
        except ValueError:
            return JSONResponse({"error": "start must be YYYY-MM-DD"}, status_code=400)  # type: ignore[return-value]
        last = first + timedelta(days=WEEK_DAYS - 1)
        lo, hi = window(first, None, None, fmt.tz)[0], window(last, None, None, fmt.tz)[1]
        found = await r.cal.bookings(after_start=lo, before_end=hi)
        try:
            ooo = [o for o in await r.cal.out_of_office() if o.start < hi and o.end > lo]
        except (CalComError, AttributeError):
            ooo = []
        first_hour, last_hour = DAY_FIRST_HOUR, DAY_LAST_HOUR
        days = []
        for i in range(WEEK_DAYS):
            day = first + timedelta(days=i)
            d_lo, d_hi = window(day, None, None, fmt.tz)
            items = []
            for b in sorted(found, key=lambda x: x.start):
                if b.status in HIDDEN_STATUSES or not (d_lo <= b.start < d_hi):
                    continue
                s_, e_ = fmt.local(b.start), fmt.local(b.end)
                top = s_.hour * 60 + s_.minute
                first_hour = min(first_hour, s_.hour)
                last_hour = max(last_hour, min(24, e_.hour + (1 if e_.minute else 0)) if e_.date() == s_.date() else 24)
                who = ", ".join(a.name or a.email for a in b.attendees) or "no attendees"
                items.append({"uid": b.uid, "title": short_title(b), "who": who, "top": top, "minutes": b.duration,
                              "start": to_utc_iso(b.start), "end": to_utc_iso(b.end), "join": join_url(b),
                              "time_label": fmt.clock_range(b.start, b.end, short=True), "past": b.end <= now,
                              "pending": b.status in ("pending", "unconfirmed"),
                              "ref": f"{short_title(b)} with {who} on {fmt.date(b.start)} at {fmt.time(b.start)}"})
            off = next((o.reason.replace("_", " ") for o in ooo if o.start < d_hi and o.end > d_lo), None)
            days.append({"date": day.isoformat(), "dow": fmt.date(day).split(",")[0], "dom": day.day,
                         "today": day == today, "past": day < today, "weekend": day.weekday() >= 5,
                         "ooo": off, "items": items})
        local_now = fmt.local(now)
        return {"start": first.isoformat(), "prev": (first - timedelta(days=7)).isoformat(),
                "next": (first + timedelta(days=7)).isoformat(),
                "label": f"{fmt.short_date(first)} – {fmt.short_date(last)}", "tz": fmt.tz_abbr(now),
                "hours": [first_hour, last_hour], "hour24": fmt.hour24,
                "now": {"date": local_now.date().isoformat(), "minutes": local_now.hour * 60 + local_now.minute},
                "days": days}

    @app.get("/api/bookings/{uid}")
    async def booking_details(uid: str, request: Request) -> dict[str, Any]:
        """Everything the details popover shows for one meeting."""
        r = rt(request)
        ctx = await r.context()
        b = await r.cal.booking(uid[:80])
        fmt, now = ctx.fmt, ctx.now()
        people = []
        for a in b.attendees:
            item = {"name": a.name, "email": a.email}
            if a.time_zone and a.time_zone != fmt.tz.key:
                try:
                    theirs = TimeFmt(zone(a.time_zone), fmt.hour24)
                    item["their_time"] = f"{theirs.time(b.start)} {theirs.tz_abbr(b.start)} for them"
                except ValueError:
                    pass
            people.append(item)
        who = ", ".join(a.name or a.email for a in b.attendees) or "no attendees"
        title = short_title(b)
        live = b.status not in HIDDEN_STATUSES
        return {"uid": b.uid, "title": title, "full_title": b.title, "status": b.status,
                "when": fmt.label(b.start, b.end), "start": to_utc_iso(b.start), "end": to_utc_iso(b.end),
                "minutes": b.duration, "attendees": people, "guests": list(b.guests),
                "place": place_label(b), "join": join_url(b),
                "notes": "" if booking_notes(b) == title else booking_notes(b)[:1000],
                "past": b.end <= now, "can_change": live and b.end > now,
                "ref": f"{title} with {who} on {fmt.short_date(b.start)} at {fmt.time(b.start)}"}

    @app.get("/api/week/free")
    async def week_free(request: Request, uid: str = Query(..., max_length=80),
                        start: str = Query(..., max_length=10)) -> Any:
        """Where a meeting could move to this week: free starts for its event type and length."""
        r = rt(request)
        ctx = await r.context()
        booking = await r.cal.booking(uid)
        if booking.event_type_id is None:
            return {"minutes": booking.duration, "slots": []}
        types = {t.id: t for t in await ctx.event_types()}
        et = types.get(booking.event_type_id)
        duration = booking.duration if et is None or et.length_options or booking.duration != et.length else None
        first = monday_of(parse_date(start))
        lo = max(window(first, None, None, ctx.fmt.tz)[0], ctx.now())
        hi = window(first + timedelta(days=WEEK_DAYS - 1), None, None, ctx.fmt.tz)[1]
        if hi <= lo:
            return {"minutes": booking.duration, "slots": []}
        slots = await r.cal.slots(booking.event_type_id, lo, hi, ctx.fmt.tz.key, duration=duration, reschedule_uid=uid)
        out = [{"date": ctx.fmt.local(sl.start).date().isoformat(), "time": f"{ctx.fmt.local(sl.start):%H:%M}"}
               for sl in slots if sl.start > ctx.now() and sl.start != booking.start]
        return {"minutes": booking.duration, "slots": out}

    @app.post("/api/move")
    async def move(body: MoveIn, request: Request) -> StreamingResponse:
        r = rt(request)
        session = r.sessions.get(body.session_id)
        return r.stream(lambda emit: r.agent.move(session, body.uid, body.date, body.time, emit))

    @app.post("/api/actions/{action_id}/undo")
    async def undo(action_id: str, body: ActionIn, request: Request) -> StreamingResponse:
        r = rt(request)
        session = r.sessions.get(body.session_id)
        return r.stream(lambda emit: r.agent.undo(session, action_id, emit))

    @app.post("/api/chat")
    async def chat(body: ChatIn, request: Request) -> Any:
        text = body.message.strip()
        if not text:
            return JSONResponse({"error": "Type a message first."}, status_code=400)
        r = rt(request)
        session = r.sessions.get(body.session_id)
        return r.stream(lambda emit: r.agent.chat(session, text, emit, mode=body.mode, ref=body.ref))

    @app.post("/api/actions/{action_id}/confirm")
    async def confirm(action_id: str, body: ActionIn, request: Request) -> StreamingResponse:
        r = rt(request)
        session = r.sessions.get(body.session_id)
        return r.stream(lambda emit: r.agent.confirm(session, action_id, emit, mode=body.mode))

    @app.post("/api/actions/{action_id}/dismiss")
    async def dismiss(action_id: str, body: ActionIn, request: Request) -> StreamingResponse:
        r = rt(request)
        session = r.sessions.get(body.session_id)
        return r.stream(lambda emit: r.agent.dismiss(session, action_id, emit, mode=body.mode))

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


app = create_app()

__all__ = ["app", "create_app", "Runtime", "build_runtime", "sse_frame", "Message"]
