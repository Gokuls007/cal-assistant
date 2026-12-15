"""Reply suggestions shown as chips after a turn, worked out in code (no extra model call).

- A confirm card is up: "Yes, go ahead" / "Pick another time" / "Never mind".
- The assistant asked for an email: people you've met recently, best name match first.
- An agenda was shown: a couple of natural next steps.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import timedelta

from app.calcom import CalComError
from app.tools import ToolContext

CONTACTS_TTL_SECONDS = 600
PAST_DAYS, FUTURE_DAYS = 120, 60
MAX_CONTACTS = 3
ASKS_EMAIL = re.compile(r"\be-?mail\b", re.I)
WORD = re.compile(r"[a-z][a-z'-]+", re.I)


@dataclass(frozen=True)
class Contact:
    name: str
    email: str


async def known_contacts(ctx: ToolContext) -> list[Contact]:
    """Attendees from recent and upcoming bookings, closest in time first, one per person, without the user."""
    cache = ctx.session.contacts
    if time.monotonic() - cache["at"] < CONTACTS_TTL_SECONDS:
        return cache["items"]
    now = ctx.now()
    try:
        bookings = await ctx.cal.bookings(after_start=now - timedelta(days=PAST_DAYS), before_end=now + timedelta(days=FUTURE_DAYS))
    except CalComError:
        return []
    own_email = (ctx.profile.email or "").lower()
    own_names = {n.lower() for n in (ctx.profile.name, ctx.profile.username) if n}
    seen: dict[str, Contact] = {}
    for b in sorted(bookings, key=lambda b: abs((b.start - now).total_seconds())):
        for a in b.attendees:
            email, name = (a.email or "").strip(), (a.name or "").strip()
            if not email or "@" not in email:
                continue
            first = name.split("(")[0].strip().lower()
            if email.lower() == own_email and (not first or any(first.startswith(n) or n.startswith(first) for n in own_names)):
                continue  # the user themself
            key = first or email.lower()
            if key not in seen:
                seen[key] = Contact(name or email.split("@")[0], email)
    cache["items"], cache["at"] = list(seen.values()), time.monotonic()
    return cache["items"]


def rank_contacts(contacts: list[Contact], context_text: str) -> list[Contact]:
    """Contacts whose first or last name appears in the conversation come first."""
    words = {w.lower() for w in WORD.findall(context_text)}

    def score(c: Contact) -> int:
        parts = {p.lower() for p in WORD.findall(c.name)}
        return -len(parts & words)

    return sorted(contacts, key=score)  # stable: recency breaks ties


async def suggestions(ctx: ToolContext, *, reply: str, user_text: str, kinds: set[str],
                      card_kind: str | None) -> list[dict[str, str]]:
    """Up to four chips: `label` is shown, `text` is sent as the user's message."""
    if card_kind:
        out = [{"label": "Yes, go ahead", "text": "Yes, go ahead."}]
        if card_kind in ("book", "reschedule"):
            out.append({"label": "Pick another time", "text": "Show me other times instead."})
        out.append({"label": "Never mind", "text": "Never mind, leave it."})
        return out
    if reply.rstrip().endswith("?") and ASKS_EMAIL.search(reply):
        ranked = rank_contacts(await known_contacts(ctx), f"{user_text} {reply}")
        return [{"label": f"{c.name} · {c.email}", "text": f"{c.name}'s email is {c.email}"} for c in ranked[:MAX_CONTACTS]]
    if "bookings" in kinds:
        return [{"label": "Find a free hour", "text": "When am I free for an hour in the next few days?"},
                {"label": "What's next?", "text": "What's my next meeting?"}]
    return []
