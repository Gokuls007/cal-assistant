"""The tool-calling loop. One user turn: call the model, run its tools, repeat until it answers.

Everything the UI shows goes through `emit` as `UIEvent`s (status, text, cards, done).
Errors never crash a turn: tool failures go back to the model as results, and provider or
cal.com failures become an `error` event.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Awaitable, Callable

from app.actions import dismiss, execute
from app.calcom import CalComClient, CalComError
from app.llm.base import LLM, LLMError, Message
from app.prompts import Mode, build_system_prompt
from app.sessions import Session, trim_history
from app.suggest import suggestions
from app.tools import ToolContext, UIEvent, run_tool, status_line, tool_schemas, utcnow

log = logging.getLogger(__name__)

MAX_ROUNDS = 8
MAX_TOOL_RESULT_CHARS = 6000
STUCK_REPLY = "I went around in circles on that one. Could you say it another way?"
REFUSAL_REPLY = "I can't help with that one, but I'm happy to keep your calendar in order."

Emit = Callable[[UIEvent], Awaitable[None]]


def dumps(value: Any) -> str:
    """Compact JSON for tool results, cut if it ever grows too long."""
    text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return text if len(text) <= MAX_TOOL_RESULT_CHARS else text[:MAX_TOOL_RESULT_CHARS] + '..."(cut)"'


def normalize_mode(mode: str | None, default: Mode = "fun") -> Mode:
    return mode if mode in ("fun", "focused") else default  # type: ignore[return-value]


class Agent:
    """Runs turns for sessions against one LLM and one cal.com client."""

    def __init__(
        self,
        llm: LLM,
        cal: CalComClient,
        *,
        tz_override: str | None = None,
        default_mode: Mode = "fun",
        now_fn: Callable[[], datetime] = utcnow,
        max_rounds: int = MAX_ROUNDS,
    ) -> None:
        self.llm = llm
        self.cal = cal
        self.tz_override = tz_override
        self.default_mode = default_mode
        self.now_fn = now_fn
        self.max_rounds = max_rounds

    # ------------------------------------------------------------ public entry points

    async def chat(self, session: Session, text: str, emit: Emit, *, mode: str | None = None,
                   ref: str | None = None) -> None:
        """Handle one user message."""
        async with session.lock:
            session.turn += 1
            content = text.strip()
            if ref:
                content += f"\n\n(The user clicked a card for the booking with uid {ref.strip()[:80]}.)"
            await self._turn(session, Message(role="user", content=content), emit, mode)

    async def confirm(self, session: Session, action_id: str, emit: Emit, *, mode: str | None = None) -> None:
        """The user clicked a confirm button: run the action, then let the model reply in one line."""
        async with session.lock:
            action = session.actions.get(action_id)
            if action is None:
                await emit(UIEvent("error", {"message": "That confirmation isn't available any more."}))
                await emit(UIEvent("done", {}))
                return
            try:
                ctx = await self._context(session)
                await emit(UIEvent("status", {"id": f"{action.id}-run", "text": _RUNNING[action.kind], "state": "running"}))
                result = await execute(action, cal=self.cal, fmt=ctx.fmt, now=ctx.now(), via="button",
                                       current_turn=session.turn)
            except CalComError as err:
                await emit(UIEvent("status", {"id": f"{action.id}-run", "text": _RUNNING[action.kind], "state": "error"}))
                await emit(UIEvent("error", {"message": err.friendly()}))
                await emit(UIEvent("done", {}))
                return
            await emit(UIEvent("status", {"id": f"{action.id}-run", "text": _RUNNING[action.kind],
                                          "state": "done" if result.ok else "error"}))
            if result.changed:
                await emit(UIEvent("action_update", action.update_event()))
            if result.alternatives:
                await emit(UIEvent("slots", {"title": "Closest openings", "slots": result.alternatives}))
            if result.ok:
                await emit(UIEvent("refresh_upcoming", {}))
            if not result.changed:  # double click or stale card: nothing new to say
                await emit(UIEvent("done", {}))
                return
            hint = "Reply in one short line, in character." if result.ok else \
                "Explain in one short line and offer the alternatives if any were shown."
            note = Message(role="user", content=f"(App note, not typed by the user: the user clicked the button. {result.note} {hint})")
            await self._turn(session, note, emit, mode, confirm_allowed=False)

    async def dismiss(self, session: Session, action_id: str, emit: Emit, *, mode: str | None = None) -> None:
        """The user clicked the dismiss button on a card."""
        async with session.lock:
            action = session.actions.get(action_id)
            if action is None or not await dismiss(action):
                await emit(UIEvent("done", {}))
                return
            await emit(UIEvent("action_update", action.update_event()))
            what = {"book": "Nothing was booked", "reschedule": "The meeting keeps its time",
                    "cancel": "Nothing was cancelled", "cancel_many": "Nothing was cancelled",
                    "ooo": "No out-of-office was set"}[action.kind]
            note = Message(role="user", content=f"(App note, not typed by the user: the user dismissed action "
                                                f"{action.id}. {what}. Reply in one short line"
                                                f"{' asking what should change' if action.kind == 'book' else ''}.)")
            await self._turn(session, note, emit, mode, confirm_allowed=False)

    async def move(self, session: Session, uid: str, day: str, hhmm: str, emit: Emit) -> None:
        """The user dragged a meeting in the week view: put up a move card, no model call."""
        async with session.lock:
            session.turn += 1
            await self._direct_move(session, uid, day, hhmm, emit, why="dragged it in the week view")

    async def undo(self, session: Session, action_id: str, emit: Emit) -> None:
        """The user clicked Undo on a finished move: put up a card that moves it back."""
        async with session.lock:
            action = session.actions.get(action_id)
            if action is None or not action.can_undo:
                await emit(UIEvent("error", {"message": "There's nothing to undo on that card any more."}))
                await emit(UIEvent("done", {}))
                return
            session.turn += 1
            ctx = await self._context(session)
            back = ctx.fmt.local(action.previous_start)  # type: ignore[arg-type]
            await self._direct_move(session, action.result.uid, back.date().isoformat(), f"{back:%H:%M}", emit,  # type: ignore[union-attr]
                                    why=f"clicked Undo on {action.id}")

    async def _direct_move(self, session: Session, uid: str, day: str, hhmm: str, emit: Emit, *, why: str) -> None:
        try:
            ctx = await self._context(session)
        except CalComError as err:
            await emit(UIEvent("error", {"message": err.friendly()}))
            await emit(UIEvent("done", {}))
            return
        sid = f"t{session.turn}-1"
        await emit(UIEvent("status", {"id": sid, "text": "Checking the new time", "state": "running"}))
        out = await run_tool("propose_reschedule", {"booking_uid": uid, "date": day, "time": hhmm}, ctx)
        await emit(UIEvent("status", {"id": sid, "text": "Checking the new time", "state": "done" if out.ok else "error"}))
        for event in out.events:
            await emit(event)
        if out.ok:
            reply = "Card's up. Nothing moves until you confirm."
            note = (f"(App note, not typed by the user: the user {why}, asking to move booking {uid} to {day} {hhmm}. "
                    f"Card {out.content['action_id']} is on screen: {out.content['summary']}.)")
        else:
            reply = f"Can't move it there: {out.content.get('error', 'that time is not free')}"
            note = f"(App note, not typed by the user: the user {why}, but moving booking {uid} to {day} {hhmm} failed: {out.content.get('error')})"
        await emit(UIEvent("text", {"text": reply}))
        if out.ok:
            await self._suggest(ctx, session, emit, reply=reply, kinds={"confirm"}, card_kind="reschedule")
        session.history.append(Message(role="user", content=note))
        session.history.append(Message(role="assistant", content=reply))
        trim_history(session.history)
        await emit(UIEvent("done", {}))

    # ------------------------------------------------------------ the loop

    async def _context(self, session: Session) -> ToolContext:
        return await ToolContext.load(self.cal, session, self.tz_override, self.now_fn)

    async def _turn(self, session: Session, incoming: Message, emit: Emit, mode: str | None,
                    *, confirm_allowed: bool = True) -> None:
        try:
            ctx = await self._context(session)
            ctx.confirm_allowed = confirm_allowed
            system = build_system_prompt(ctx.profile, ctx.fmt, ctx.now(), await ctx.event_types(),
                                         normalize_mode(mode, self.default_mode))
        except CalComError as err:
            await emit(UIEvent("error", {"message": f"Couldn't load your cal.com account: {err.friendly()}"}))
            await emit(UIEvent("done", {}))
            return

        history = session.history
        history.append(incoming)
        tools = tool_schemas()
        status_seq = 0
        kinds: set[str] = set()
        card_kind: str | None = None
        final_text = ""
        failed = False
        outer_emit = emit

        async def emit(event: UIEvent) -> None:  # noqa: F811 - records what the turn showed, for suggestions
            nonlocal card_kind
            kinds.add(event.type)
            if event.type == "confirm":
                card_kind = event.data.get("kind")
            await outer_emit(event)

        try:
            for _ in range(self.max_rounds):
                streamed: list[str] = []

                async def on_text(delta: str) -> None:
                    streamed.append(delta)
                    await emit(UIEvent("text", {"delta": delta}))

                response = await self.llm.complete(system, history, tools, on_text)
                reply = response.message
                if response.stop_reason == "refusal":
                    reply.content = REFUSAL_REPLY
                history.append(reply)
                if reply.content:
                    final_text = reply.content
                if not streamed and reply.content:
                    await emit(UIEvent("text", {"text": reply.content}))
                if not reply.tool_calls:
                    break
                for call in reply.tool_calls:
                    status_seq += 1
                    sid = f"t{session.turn}-{status_seq}"
                    label = status_line(call.name, call.arguments, ctx)
                    await emit(UIEvent("status", {"id": sid, "text": label, "state": "running"}))
                    if call.parse_error or response.stop_reason == "max_tokens":
                        reason = call.parse_error or "the tool call was cut off"
                        content, ok, events = {"error": f"Couldn't run {call.name}: {reason}. Try again."}, False, []
                    else:
                        try:
                            out = await run_tool(call.name, call.arguments, ctx)
                            content, ok, events = out.content, out.ok, out.events
                        except Exception:  # a bug must not leave a tool call without a result
                            log.exception("tool %s crashed", call.name)
                            content, ok, events = {"error": "That step failed unexpectedly. Try again."}, False, []
                    for event in events:
                        await emit(event)
                    await emit(UIEvent("status", {"id": sid, "text": label, "state": "done" if ok else "error"}))
                    history.append(Message(role="tool", content=dumps(content), tool_call_id=call.id, is_error=not ok))
            else:
                history.append(Message(role="assistant", content=STUCK_REPLY))
                await emit(UIEvent("text", {"text": STUCK_REPLY}))
        except LLMError as err:
            if history and history[-1] is incoming:  # the model never saw it; a retry sends it again
                history.pop()
            await emit(UIEvent("error", {"message": err.message}))
            failed = True
        finally:
            trim_history(history)
            if not failed:
                await self._suggest(ctx, session, outer_emit, reply=final_text, kinds=kinds, card_kind=card_kind)
            await outer_emit(UIEvent("done", {}))

    async def _suggest(self, ctx: ToolContext, session: Session, emit: Emit, *, reply: str, kinds: set[str],
                       card_kind: str | None) -> None:
        """Reply chips for the end of a turn. Never lets a failure here spoil the turn."""
        try:
            said = " ".join(m.content for m in session.history[-8:] if m.role == "user" and isinstance(m.content, str))
            items = await suggestions(ctx, reply=reply, user_text=said, kinds=kinds, card_kind=card_kind)
        except Exception:
            log.exception("suggestions failed")
            return
        if items:
            await emit(UIEvent("suggest", {"items": items}))


_RUNNING = {"book": "Booking", "reschedule": "Moving the meeting", "cancel": "Cancelling",
            "cancel_many": "Cancelling meetings", "ooo": "Setting out of office"}
