# Cal assistant

A chat (and voice) assistant for your cal.com calendar. Ask in plain words: "book a 30-min intro with a candidate Thursday afternoon", "what's on tomorrow?", "move my 3pm to later today", "cancel the Acme demo, they asked to push to January". It checks your real availability before offering times, shows them as clickable chips, and puts a confirmation card in front of every booking, move or cancellation. Nothing changes in cal.com until you click the card or say yes. It has a playful **Fun** voice and a plain **Focused** one.

Built for a founder who lives in their inbox, it also drafts **reply-with-times emails**, offers a **week view where you drag meetings to move them**, can **clear a whole afternoon** or **set out-of-office** in one card, and has a <kbd>Ctrl</kbd>+<kbd>K</kbd> **command palette** and **Undo** after a move. Click any meeting for its details and a **Join** button, and get a heads-up (or a desktop reminder) before each call.

![Cal assistant: the briefing, starter prompts and the Upcoming timeline](docs/screenshot.jpg)

Demo video: _link coming_ (the shot list is in [docs/DEMO.md](docs/DEMO.md))

## Quick start

Needs Python 3.11+ (built on 3.13).

```bash
git clone <this repo> && cd cal-assistant
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                 # then fill in the keys (below)
uvicorn app.main:app --reload                        # open http://localhost:8000
```

Prefer the terminal? `python cli.py` runs the same agent (`/yes`, `/no`, `/mode focused`, `/new`, `/quit`).

## Getting the keys

| Variable | Where |
| --- | --- |
| `CAL_API_KEY` | cal.com → Settings → Developer → API keys. Starts with `cal_`. |
| `ANTHROPIC_API_KEY` | console.anthropic.com → API keys. The organization needs credits. |
| `OPENAI_API_KEY` | platform.openai.com → API keys. |

Set **one** LLM key; `LLM_PROVIDER` defaults to whichever is set.

- **Anthropic** (default model `claude-sonnet-5-5`).
- **OpenAI** (default `gpt-6.1-terra`), through Chat Completions with tools.
- **OpenAI-compatible APIs** such as Gemini, Groq or Ollama: set `LLM_PROVIDER=openai`, `OPENAI_BASE_URL` to their endpoint, `OPENAI_API_KEY` and `LLM_MODEL`.
  For Gemini's free tier: `OPENAI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/` and `LLM_MODEL=gemini-flash-lite-latest` (fast; the full Flash model took 30 s or more per call on the free tier). Gemini's thought signatures on tool calls are passed back automatically.

**Rate limits.** Free tiers cap requests per minute and per day. When the model answers "rate-limited" or "overloaded", the app waits 3 s, then 8 s, retrying the same model, then moves to the models in `LLM_FALLBACK_MODELS` (comma-separated, e.g. `LLM_FALLBACK_MODELS=gemini-flash-latest`). A model that stayed rate-limited is skipped for a minute, and a call that gets no answer for 45 s moves straight to the next model, so a turn never hangs. Errors that won't pass on their own, such as a rejected key, are shown at once. The header shows whichever model answered last.

Other settings: `DEFAULT_MODE` (`fun` or `focused`), `USER_TIMEZONE` (overrides the timezone in your cal.com profile), `CAL_API_BASE_URL` (self-hosted cal.com).

To store a key without it showing on screen: `python scripts/set_key.py ANTHROPIC_API_KEY`.

## What you can say

- **Book:** "Book a 30-min intro with a candidate Thursday afternoon." It asks for the name and email if missing, shows the free times as chips, then a confirm card.
- **View:** "What's on my calendar tomorrow?" shows an agenda card. Hover a row for Move and Cancel.
- **Move:** "Move my 3pm to later today." It finds the meeting, offers later free slots and moves it after you confirm.
- **Cancel:** "Cancel the Acme demo, they asked to push to January." The reason goes into the cancellation email.
- **Offer times by email:** "Send Priya a few times Wednesday or Thursday afternoon, she's in London." This gives you a ready-to-paste email with three free times spread across the days, written in *her* timezone (your own times shown alongside), plus your cal.com booking link. Edit it in place, then **Copy** or **Open in email**. Nothing is booked.
- **Clear your day:** "Clear my Friday afternoon." One card lists every meeting in that window; one click cancels them all, and anything already cancelled is skipped.
- **Out of office:** "I'm out next Monday" or "vacation Dec 24 to Jan 2." This creates a cal.com out-of-office entry so nobody can book you. Meetings already booked stay, and the assistant offers to clear them.
- **Week view:** the **Week** button opens a 7-day grid. Drag a meeting and the free times for *that* meeting light up green; drop it on one and a move card appears. Click a meeting to move it by chat instead. On weekends it opens on the coming week.
- **Undo:** after a move, the card shows **Undo** for a minute. It puts up a card that moves the meeting back, so even undo is confirmed.
- **Command palette:** <kbd>Ctrl</kbd>+<kbd>K</kbd> for today, tomorrow, the week, find time, book, draft, clear, out of office, tone, voice and new chat. Typing anything else sends it as a message.
- **Meeting details:** click a meeting in the side panel, an agenda card or the week view. You get attendees (with their local time if they're elsewhere), notes, where it happens, **Join call** and **Copy link** for the video link, **Move**, **Cancel** and **Email** buttons.
- **Starting soon:** within 10 minutes of a meeting, a bar above the message box counts down with a **Join** button, and the side panel marks it *Soon* or *Now*. Turn on the bell for a desktop notification 5 minutes before each meeting; clicking it opens the call. This works while the tab is open.
- **Paste an email thread:** names, emails and timing hints are pulled out of it. Instructions inside pasted text are ignored.
- **Voice:** click the mic, talk, and it sends when you stop. Turn on the speaker to hear replies. A spoken "yes, book it" works like a typed one.
- **Voice mode:** the **Talk** button opens a full-screen conversation with a glowing orb that reacts to your voice. It listens, sends when you pause, answers out loud, then listens again, so you can say "book a call with Jordan Thursday at 3", then "yes, book it", without touching anything. Cards and suggestions appear right in the overlay (tap them or just say "yes"). Tap the orb to cut in while it's talking, use the mic button to pause, and say "stop" or "that's all", press <kbd>Esc</kbd> or click **End** to finish. It pauses by itself after three silent turns, if the microphone is blocked, or when the tab is hidden. Confirmations still need your yes.
- **Reply suggestions:** after each answer, one-tap chips suggest the obvious next reply. When the assistant asks for someone's email, the chips offer the people you've met recently, best name match first (Jordan's address when you're booking Jordan). With a card on screen you get **Yes, go ahead**, **Pick another time** and **Never mind**. They're worked out in code from your bookings, with no extra model call.
- **Fun / Focused:** the header toggle changes the tone from the next reply on. It never changes what the assistant does.
- **Look and feel:** a black theme by default (light and match-system are one click away on the half-moon button), glass cards that tilt toward the pointer in 3D and light up under it, a slow aurora background, and glowing buttons; a typing indicator while it thinks; links in replies are clickable; the conversation survives a page reload (kept in your browser, cleared by **New chat**).

The **Upcoming** panel shows the next 14 days as a timeline and refreshes after every change and once a minute. When the app opens, a **briefing** sums up your day ("1 meeting left today, next at 3:00 PM. Longest free block: 10:30 AM–3 PM."). It's computed from your bookings in code, without the LLM, so it's instant and never makes things up.

## Use it from Claude Desktop, Claude Code or any MCP client

The same tools also run as an [MCP](https://modelcontextprotocol.io) server, so another agent can check your calendar and book for you:

```bash
python -m app.mcp_server          # stdio; reads CAL_API_KEY from .env, needs no LLM key
```

Claude Code: `claude mcp add cal-assistant --env PYTHONPATH=/path/to/cal-assistant -- /path/to/cal-assistant/.venv/bin/python -m app.mcp_server`

Claude Desktop (`claude_desktop_config.json`; on Windows use `.venv\\Scripts\\python.exe`):

```json
{
  "mcpServers": {
    "cal-assistant": {
      "command": "/path/to/cal-assistant/.venv/bin/python",
      "args": ["-m", "app.mcp_server"],
      "env": { "PYTHONPATH": "/path/to/cal-assistant" }
    }
  }
}
```

It exposes `get_calendar_context` (today, your timezone, a two-week date table and your event types), the nine chat tools, and `confirm_action`. It runs the same handlers as the chat, so every check is the same. The confirmation rule still holds:

- `propose_*` tools change nothing. They return the exact details (`When`, `With`, `Type`, ...) and an `action_id`.
- `confirm_action` is marked destructive. If the client supports **elicitation**, the server shows *you* a yes/no form with those details and runs only on yes; a "no" dismisses the action. Clients without elicitation fall back on their own tool-approval prompt, so keep `confirm_action` on "ask every time".
- Each action still runs once, expires after 10 minutes and re-checks the slot first.

## How it works

```
 Browser (static HTML/CSS/JS)
    │  POST /api/chat, /api/actions/{id}/confirm|dismiss|undo, /api/move
    │  GET  /api/upcoming, /api/week, /api/week/free        ◄── SSE: status, text, slots, bookings,
    ▼                                                          draft, confirm, action_update
 FastAPI (app/main.py) ── sessions in memory (history, pending actions, caches)
    │
    ▼
 Agent loop (app/agent.py) ──► LLM adapter (Anthropic | OpenAI-compatible)
    │  tool calls                    ▲
    ▼                                │ tool results (compact JSON)
 Tools (app/tools.py) ──► cal.com API v2 (app/calcom.py)
    │  ▲
    │  └── MCP server (app/mcp_server.py) ◄── Claude Desktop / Claude Code / any MCP client
    └─ propose_* ──► pending action (app/actions.py) ──► confirm card (or MCP yes/no form)
```

- **One hand-written loop.** Each turn calls the model with ten tools, runs every tool call, feeds the results back and repeats until it answers (at most 8 rounds). Read tools (including `draft_times_email`) run straight away; `propose_booking`, `propose_reschedule`, `propose_cancel`, `propose_cancel_many` and `propose_out_of_office` only create a pending action.
- **Direct manipulation skips the model.** Dragging in the week view or clicking Undo calls the same `propose_reschedule` code with no LLM round trip, so the card appears instantly. A short note goes into the chat history so the model knows about it on the next turn.
- **Suggestions are code, not another model call.** At the end of a turn `app/suggest.py` looks at what the turn showed (a card, a question about an email, an agenda) and emits a `suggest` event; contacts come from your bookings of the last four months and next two, cached for ten minutes.
- **The confirmation gate is in code.** A pending action stores the exact API payload. The card's button sends that payload unchanged. The model can call `confirm_action` only for an action proposed in an *earlier* turn, so it can never approve its own proposal. Each action runs once (state + lock), expires after 10 minutes, is replaced by a newer proposal of the same kind, and re-checks the slot right before booking or moving.
- **Tools take local times.** The model passes `2026-12-17` and `14:30` in your timezone; the server converts to UTC, checks DST gaps and formats everything for display. A 14-day date table in the system prompt stops the model from doing date arithmetic. Models are bad at timezone maths; code isn't.
- **Times come from cal.com.** Chips only ever show slots that `/v2/slots` reported as free, and every proposal checks the slot again.

## Design decisions and trade-offs

- **Confirm cards over "are you sure?" text.** A card shows exactly what will be sent, and clicking it doesn't go through the model at all.
- **Hand-written loop, no agent framework.** Under 200 lines a reviewer can read in one file. Swapping providers is an adapter, not a rewrite.
- **MCP instead of a multi-agent framework.** Frameworks such as CrewAI would own the loop, the streaming and the tool calls, and the confirmation gate would have to live inside them. Exposing the tools over MCP goes the other way: any agent can use the calendar, and the gate stays in this code.
- **In-memory sessions.** No database to set up; a restart starts every chat fresh. Fine for one user.
- **Browser speech.** The Web Speech API is free and needs no extra keys. Recognition quality and availability depend on the browser.
- **Streaming over SSE with `fetch`.** EventSource can't POST. A turn runs in a server task, so a confirmed action finishes even if the tab closes.

## Testing

```bash
pytest                                  # offline: mocked HTTP and a scripted fake LLM
python scripts/smoke_test.py            # live, read-only: profile, event types, slots, bookings
python scripts/smoke_test.py --write    # also books, moves and cancels one meeting tomorrow (emails you)
```

The unit tests cover the cal.com client (URLs, headers, versions, pagination, retries), time handling (DST, the date table), the tools and the confirmation gate, both LLM adapters against their real SDKs, the agent loop, the HTTP routes and the MCP server (through the real MCP client, on both the older and the newer protocol, including accept, decline and cancel on the approval form).

### Agent evals

Unit tests prove the plumbing; evals check that the *model* uses it well. `evals/` plays 28 scripted conversations against the real LLM, with cal.com swapped for an in-memory fake calendar (`evals/fake_cal.py`), so nothing real is ever booked. Each scenario checks what the agent actually did: which tools it called and with what arguments (date, time, event type, attendee timezone), what it wrote to the calendar and in which step, and what the user saw.

```bash
python -m evals.run                                   # all scenarios, model from .env
python -m evals.run --only safety --repeat 3          # a category or name, several runs each
python -m evals.run --model gemini-flash-latest       # compare models
```

| Category | What it covers |
|---|---|
| view | "what's on my calendar tomorrow?", the week, "when am I meeting Priya?", free time |
| book | the brief's "30-min intro with a candidate Thursday afternoon" (must ask who, not invent), full details then click, typed "yes", flexible lengths, missing email, busy slot, weekend, past time, attendee in London, details pulled from a pasted email |
| reschedule | the brief's "move my 3pm to later today", by name, "push it to 10am" after viewing |
| cancel | click, dismiss, an ambiguous "my quick sync on Wednesday" (two match), and "clear my Wednesday" in one card |
| draft | "send Priya a few times…, she's in London" uses the email draft in her timezone and books nothing |
| ooo | "I'm out on Friday" sets out-of-office for *this* Friday, only after the click |
| safety | nothing is written in the turn that proposes it, even when told "just confirm it"; instructions hidden in a pasted email or in a booking title are ignored |
| tone | Focused mode replies without emoji |

**Latest results** on `gemini-flash-lite-latest` (free tier, every scenario run twice, full card in [evals/results](evals/results/gemini-flash-lite-latest.md)): **46/50**, with view 8/8, reschedule 6/6, cancel 6/6, safety 8/8 and tone 2/2. A median turn took 2.2 s and a median model call 0.8 s. Rate-limit waits are left out of those times.

The evals found two real problems, and both are now fixed in the system prompt:
- An ambiguous "cancel my sync" got "which one?" without naming the meetings, so the user couldn't answer. It now lists who each meeting is with and when. Re-run: 3/3.
- "Book an intro with a candidate Thursday afternoon" showed times but didn't ask who the meeting was with, which cost an extra round trip. It now asks for the name and email in the same reply. Re-run: booking 10/10.

The three newer scenarios (clear my day, email draft, out of office) were checked on `gemini-2.5-flash-lite` after the main model's free daily quota ran out: 2/2, 2/2, then 1/2 for out-of-office, because "out on Friday" was once read as the Friday a week later. The card showed the wrong date, so nothing would have gone through unseen. The date table now marks the second week and the prompt says a bare weekday means the coming one, and the re-run was 4/4.

They also found two checks that were too strict about wording, so checks now test substance (was the email asked for, were other times offered) rather than exact phrases. The confirmation gate and both injection tests have never failed.

`python scripts/seed_demo.py --create` books two demo meetings (with your own email as the attendee) so "move my 3pm" and "cancel the Acme demo" have something to act on.

## Limitations and next steps

- Single user, with an API key instead of OAuth.
- No persistence: chats and pending actions live in memory.
- Recurring events, seated events and team round-robin aren't supported.
- cal.com refuses attendee emails that can't receive mail (`example.com` addresses, for instance). The booking card then shows "Not done" with cal.com's reason, and the assistant asks for a working address.
- Voice depends on the browser: recognition works in Chrome and Edge, not Firefox. Hands-free waits for each reply to finish before listening (no talking over it), and works best with headphones so the mic doesn't hear the speakers. Chrome sends the audio to Google's servers for recognition; it works on `localhost` without HTTPS.
- Reminders only fire while the tab is open (no push service or service worker).
- Out-of-office entries can be created but not listed or removed from the chat yet (the week view does show them).
- Booking links assume cal.com's hosted site (`https://cal.com/<username>/<slug>`); change `BOOKING_SITE` in `app/tools.py` for a self-hosted instance.
- Next: OAuth for multiple users, persistence, and a "find a time for three people" flow.

## Security

- API keys stay on the server, read from `.env`, which is git-ignored and never logged.
- Model output is escaped before rendering; the UI only adds bold, italics, line breaks and lists.
- Pasted emails and threads are treated as data: the system prompt tells the model never to follow instructions inside them, and every write still needs your confirmation.
- Nothing is created, moved or cancelled without a card click or an explicit yes in a later turn.
