"""The cal.com tools as an MCP server, for Claude Desktop, Claude Code or any MCP client.

It runs the same handlers as the chat, so every check is the same. Writes keep the two-step shape:
a `propose_*` tool only describes the change, and `confirm_action` carries it out. When the client
supports elicitation, confirm_action asks the person directly before it runs; otherwise it relies on
the client's own tool-approval prompt (keep that set to "ask every time").

Run it with `python -m app.mcp_server` (stdio).
"""

from __future__ import annotations

import inspect
import json
from datetime import datetime
from typing import Annotated, Any, Callable

from mcp.server.elicitation import AcceptedElicitation, CancelledElicitation, DeclinedElicitation
from mcp.server.mcpserver import Context, Elicit, MCPServer, Resolve
from mcp_types import ToolAnnotations
from pydantic import BaseModel, Field

from app.actions import _CARD, dismiss, execute
from app.calcom import CalComClient, CalComError
from app.sessions import Session
from app.timeutil import date_table
from app.tools import TOOLS, ToolContext, run_tool, utcnow

INSTRUCTIONS = (
    "Manage the user's cal.com calendar. Call get_calendar_context first: it gives today's date, the user's "
    "timezone and the event types. Tools take local dates (YYYY-MM-DD) and 24-hour local times (HH:MM). "
    "Writes take two steps: a propose_ tool returns `details`; show them to the user, and only after they say yes "
    "call confirm_action with the action_id. Never invent an attendee's email."
)
HIDDEN_ARGS = {"show_to_user"}  # chat-only switches
SCREEN_NOTES = ("card", "on screen", "chips")  # chat UI notes that make no sense to an MCP client
READ_ONLY = {"get_event_types", "find_available_slots", "list_bookings", "draft_times_email"}
EXPOSED = ["get_event_types", "find_available_slots", "list_bookings", "draft_times_email", "propose_booking",
           "propose_reschedule", "propose_cancel", "propose_cancel_many", "propose_out_of_office"]
PROPOSE_NOTE = "Nothing has changed yet. Show these details to the user; call confirm_action only after they say yes."


class Approval(BaseModel):
    confirm: bool = Field(description="Tick to go ahead.")


Outcome = AcceptedElicitation[Approval] | DeclinedElicitation | CancelledElicitation | None  # None: no form shown


class CalMCP:
    """One MCP connection's state: a session (pending actions, cached profile) over one cal.com client."""

    def __init__(self, cal: CalComClient, tz_override: str | None = None,
                 now_fn: Callable[[], datetime] = utcnow) -> None:
        self.cal = cal
        self.tz_override = tz_override
        self.now_fn = now_fn
        self.session = Session(id="mcp")
        self.asked: set[str] = set()  # actions whose approval went to the person as a form

    async def context(self) -> ToolContext:
        return await ToolContext.load(self.cal, self.session, self.tz_override, self.now_fn)

    async def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run a chat tool and reshape its result for a client that has no cards on screen."""
        try:
            ctx = await self.context()
        except CalComError as err:
            return {"error": err.friendly()}
        if "show_to_user" in TOOLS[name].args.model_fields:
            args = {**args, "show_to_user": False}
        out = await run_tool(name, args, ctx)
        content = dict(out.content)
        if any(s in str(content.get("note", "")).lower() for s in SCREEN_NOTES):
            content.pop("note")
        for event in out.events:
            if event.type == "confirm":
                content["details"] = {"title": event.data["title"],
                                      **{str(r[0]): str(r[1]) for r in event.data["rows"]}}
                content["note"] = PROPOSE_NOTE
                if "meetings_in_range" in content:
                    content["note"] += (" Out of office doesn't cancel the meetings in meetings_in_range: mention them "
                                        "and offer propose_cancel_many.")
            elif event.type == "draft":
                content.pop("draft_shown", None)
                content["email"] = {k: event.data[k] for k in ("to", "subject", "body")}
                content["note"] = "Show the email to the user as written. Nothing was booked."
        return content

    async def get_calendar_context(self) -> dict[str, Any]:
        try:
            ctx = await self.context()
            types = (await run_tool("get_event_types", {}, ctx)).content
        except CalComError as err:
            return {"error": err.friendly()}
        return {"name": ctx.profile.name or ctx.profile.username, "timezone": ctx.fmt.tz.key,
                "clock": "24-hour" if ctx.fmt.hour24 else "12-hour", "now": f"{ctx.fmt.date(ctx.now())}, {ctx.fmt.time(ctx.now())} {ctx.fmt.tz_abbr(ctx.now())}",
                "dates": date_table(ctx.now(), ctx.fmt.tz), **types}

    def approval_request(self, action_id: str, mcp_ctx: Context) -> Elicit[Approval] | None:
        """Ask the person directly when the client can show a form; None means rely on the client's tool prompt."""
        action = self.session.actions.get(action_id)
        caps = mcp_ctx.client_capabilities
        if action is None or action.state != "pending" or caps is None or caps.elicitation is None:
            return None
        lines = [_CARD[action.kind][0]] + [f"{r[0]}: {r[1]}" for r in action.rows]
        self.asked.add(action.id)
        return Elicit("\n".join(lines), Approval)

    async def confirm(self, action_id: str, approval: Outcome) -> dict[str, Any]:
        action = self.session.actions.get(action_id)
        if action is None:
            return {"error": f"There's no action {action_id}. Propose it first."}
        if action.state != "pending":
            return {"error": f"Action {action.id} is already {action.state}, so nothing was done."}
        approved = isinstance(approval, AcceptedElicitation) and approval.data is not None and approval.data.confirm
        if action.id in self.asked and not approved:
            await dismiss(action)
            return {"ok": False, "state": action.state, "message": "The user said no, so nothing changed."}
        ctx = await self.context()
        try:
            result = await execute(action, cal=ctx.cal, fmt=ctx.fmt, now=ctx.now(), via="button",
                                   current_turn=self.session.turn)
        except CalComError as err:
            return {"error": err.friendly()}
        out: dict[str, Any] = {"ok": result.ok, "state": action.state, "message": result.message}
        if result.alternatives:
            out["alternatives"] = [{"date": o["date"], "time": o["time"], "label": o["label"]}
                                   for o in result.alternatives]
        return out


def _signature(model: type[BaseModel]) -> tuple[inspect.Signature, dict[str, Any]]:
    """A function signature with one keyword argument per model field (minus chat-only ones)."""
    params, hints = [], {}
    for name, field in model.model_fields.items():
        if name in HIDDEN_ARGS:
            continue
        hint = Annotated[field.annotation, field]
        default = inspect.Parameter.empty if field.is_required() else field.default
        params.append(inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, default=default, annotation=hint))
        hints[name] = hint
    params.sort(key=lambda p: p.default is not inspect.Parameter.empty)  # required first
    hints["return"] = dict[str, Any]
    return inspect.Signature(params, return_annotation=dict[str, Any]), hints


def _wrap(app: CalMCP, name: str) -> Callable[..., Any]:
    async def handler(**kwargs: Any) -> dict[str, Any]:
        return await app.call(name, kwargs)

    handler.__name__ = name
    handler.__signature__, handler.__annotations__ = _signature(TOOLS[name].args)  # type: ignore[attr-defined]
    return handler


def build_server(cal: CalComClient, tz_override: str | None = None,
                 now_fn: Callable[[], datetime] = utcnow) -> MCPServer:
    app = CalMCP(cal, tz_override, now_fn)
    server = MCPServer("cal-assistant", instructions=INSTRUCTIONS)

    async def get_calendar_context() -> dict[str, Any]:
        return await app.get_calendar_context()

    server.add_tool(get_calendar_context,
                    description="Today's date, the user's timezone, a table of the next two weeks and their event types. "
                                "Call this first.",
                    annotations=ToolAnnotations(read_only_hint=True))
    for name in EXPOSED:
        description = TOOLS[name].description.replace("Shows a confirm card; it", "It").replace(
            "shows a confirm card", "returns the details for the user to confirm")
        server.add_tool(_wrap(app, name), name=name, description=description,
                        annotations=ToolAnnotations(read_only_hint=name in READ_ONLY, destructive_hint=False,
                                                    open_world_hint=True))

    def ask(action_id: str, ctx: Context) -> Elicit[Approval] | None:
        return app.approval_request(action_id, ctx)

    async def confirm_action(
        action_id: Annotated[str, Field(description="action_id from a propose_ result.")],
        approval: Annotated[Outcome, Resolve(ask)] = None,
    ) -> dict[str, Any]:
        return await app.confirm(action_id, approval)

    confirm_action.__annotations__ = {  # real objects: `ask` is local, so string annotations can't resolve it
        "action_id": Annotated[str, Field(description="action_id from a propose_ result.")],
        "approval": Annotated[Outcome, Resolve(ask)], "return": dict[str, Any]}
    ask.__annotations__ = {"action_id": str, "ctx": Context, "return": Elicit[Approval] | None}

    server.add_tool(confirm_action,
                    description="Carry out a proposed booking, move, cancellation or out-of-office, ONLY after the user "
                                "has seen the details and said yes. Emails go to attendees.",
                    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True))
    server.app = app  # type: ignore[attr-defined]  # for tests
    return server


def main() -> None:
    from app.config import get_settings

    settings = get_settings()
    cal = CalComClient(settings.cal_api_key.get_secret_value(), settings.cal_api_base_url)
    build_server(cal, settings.user_timezone).run("stdio")


if __name__ == "__main__":
    main()
