"""Reply chips: worked out in code from what the turn showed."""

from __future__ import annotations

from app.sessions import Session
from app.suggest import Contact, known_contacts, rank_contacts, suggestions
from app.tools import ToolContext
from evals.fake_cal import FakeCal
from evals.scenarios import NOW


async def ctx_for(cal: FakeCal | None = None) -> ToolContext:
    return await ToolContext.load(cal or FakeCal(), Session(id="s"), now_fn=lambda: NOW)


async def test_confirm_card_offers_yes_other_time_and_never_mind():
    ctx = await ctx_for()
    book = await suggestions(ctx, reply="Card's up.", user_text="", kinds={"confirm"}, card_kind="book")
    cancel = await suggestions(ctx, reply="Card's up.", user_text="", kinds={"confirm"}, card_kind="cancel")
    assert [s["label"] for s in book] == ["Yes, go ahead", "Pick another time", "Never mind"]
    assert [s["label"] for s in cancel] == ["Yes, go ahead", "Never mind"]


async def test_asking_for_an_email_suggests_known_people_best_match_first():
    ctx = await ctx_for()
    out = await suggestions(ctx, reply="What's Sam's email address?", user_text="book a deep dive with sam wednesday",
                            kinds={"text"}, card_kind=None)
    assert out and out[0]["label"].startswith("Sam") and "@" in out[0]["text"]
    assert len(out) <= 3 and all("alex@owner.dev" not in s["text"] for s in out)


async def test_contacts_are_cached_and_skip_the_owner():
    cal = FakeCal()
    ctx = await ctx_for(cal)
    first = await known_contacts(ctx)
    cal.bookings_calls = 0
    calls = []
    original = cal.bookings

    async def counting(*a, **k):
        calls.append(1)
        return await original(*a, **k)

    cal.bookings = counting  # type: ignore[method-assign]
    assert await known_contacts(ctx) == first and calls == []
    assert first and all(c.email != "alex@owner.dev" for c in first)


def test_rank_prefers_names_in_the_conversation():
    people = [Contact("Marco Silva", "m@x.dev"), Contact("Dana Lee", "d@x.dev"), Contact("Priya Shah", "p@x.dev")]
    assert rank_contacts(people, "move my call with priya")[0].name == "Priya Shah"
    assert [c.name for c in rank_contacts(people, "nothing relevant")] == ["Marco Silva", "Dana Lee", "Priya Shah"]


async def test_no_chips_for_plain_replies_or_questions_not_about_email():
    ctx = await ctx_for()
    assert await suggestions(ctx, reply="Done!", user_text="", kinds={"text"}, card_kind=None) == []
    assert await suggestions(ctx, reply="Which time works?", user_text="", kinds={"slots"}, card_kind=None) == []
    agenda = await suggestions(ctx, reply="Here's your day.", user_text="", kinds={"bookings"}, card_kind=None)
    assert [s["label"] for s in agenda] == ["Find a free hour", "What's next?"]


async def test_test_bookings_that_reuse_the_owners_email_still_count_but_the_owner_does_not():
    from evals.fake_cal import OWNER, _booking

    cal = FakeCal([
        _booking("b1", 123, "Jordan Blake (Acme)", OWNER.email, "2026-12-15", "16:00", 30),
        _booking("b2", 123, f"{OWNER.name} (smoke test)", OWNER.email, "2026-12-16", "10:00", 30),
        _booking("b3", 123, "Jordan Blake (Acme)", OWNER.email, "2026-12-17", "10:00", 30),
    ])
    names = [c.name for c in await known_contacts(await ctx_for(cal))]
    assert names == ["Jordan Blake (Acme)"]
