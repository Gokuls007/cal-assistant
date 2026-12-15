"""In-memory chat sessions: history, pending actions and per-session caches.

Single user, no database: a restart starts every chat fresh.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from app.actions import ActionStore
from app.calcom import EventType, Profile

MAX_SESSIONS = 200
EVENT_TYPES_TTL_SECONDS = 300
MAX_HISTORY = 40


def trim_history(history: list[Any], limit: int = MAX_HISTORY) -> None:
    """Keep about the last `limit` messages, cutting only where a user message starts.

    Cutting anywhere else could separate a tool call from its result, which the APIs reject.
    """
    if len(history) <= limit:
        return
    for i in range(len(history) - limit, len(history)):
        if getattr(history[i], "role", None) == "user":
            del history[:i]
            return


@dataclass
class Session:
    """One chat. `turn` counts user messages; the confirm gate compares against it."""

    id: str
    history: list[Any] = field(default_factory=list)
    actions: ActionStore = field(default_factory=ActionStore)
    turn: int = 0
    profile: Profile | None = None
    event_types: list[EventType] | None = None
    event_types_at: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # one turn or action at a time
    contacts: dict[str, Any] = field(default_factory=lambda: {"at": 0.0, "items": []})  # for email suggestions

    def cached_event_types(self) -> list[EventType] | None:
        """Event types if fetched in the last 5 minutes."""
        if self.event_types is not None and time.monotonic() - self.event_types_at < EVENT_TYPES_TTL_SECONDS:
            return self.event_types
        return None

    def store_event_types(self, types: list[EventType]) -> None:
        self.event_types = types
        self.event_types_at = time.monotonic()


class SessionStore:
    """Sessions by id, evicting the least recently used past `MAX_SESSIONS`."""

    def __init__(self, max_sessions: int = MAX_SESSIONS) -> None:
        self._sessions: OrderedDict[str, Session] = OrderedDict()
        self._max = max_sessions

    def get(self, session_id: str | None) -> Session:
        """The session for this id, created if new or unknown."""
        sid = (session_id or "").strip()[:64] or secrets.token_urlsafe(12)
        session = self._sessions.get(sid)
        if session is None:
            session = Session(id=sid)
            self._sessions[sid] = session
            while len(self._sessions) > self._max:
                self._sessions.popitem(last=False)
        self._sessions.move_to_end(sid)
        return session

    def __len__(self) -> int:
        return len(self._sessions)
