# Demo video script (about 3 minutes)

A shot list for recording the submission video. Each scene shows one thing the reviewers care about. The times are targets, not limits.

## Before you hit record

1. **Fresh demo data.** Run `python scripts/seed_demo.py --create` so Monday has the 3:00 PM "Weekly sync with Marco" and Tuesday has the 4:00 PM "Product demo for Acme". Cancel any leftovers from earlier runs in cal.com.
2. **A real attendee address.** cal.com refuses addresses that can't receive mail (`example.com` included). Use one you control, such as a `+demo` alias of your own email, for "Priya".
3. **Start the app:** `uvicorn app.main:app`, then open http://localhost:8000 in Chrome. Click **New chat**, set **Fun** mode, and turn the speaker **off** for now.
4. **Screen:** 1280×800 or larger, browser zoom 110%, notifications off. Keep the cal.com bookings page open in a second tab for the proof shot.

## Scenes

| # | Time | Do | Say (voice-over) | What it shows |
| --- | --- | --- | --- | --- |
| 1 | 0:00–0:15 | Show the empty screen. Hover the **Upcoming** timeline. | "This is a scheduling assistant for my real cal.com account. The briefing at the top is computed straight from my bookings, no AI involved." | Briefing, timeline, live account in the header |
| 2 | 0:15–0:35 | Click **What's on my calendar tomorrow?** | "Ask in plain words. It looks up the real bookings and answers with a card." | Read tool, agenda card, Fun tone |
| 3 | 0:35–1:10 | Click **Book a 30-min intro with a candidate Thursday afternoon**. Click a time chip. Type `Priya Raman, <your alias>`. Click **Book it**. | "Every time on screen came from cal.com's availability. Nothing is booked until I approve the card, and the model can't approve its own proposal. That's enforced in code." | Slots → chips → confirm gate → booked; the side panel flashes the new meeting |
| 4 | 1:10–1:35 | Hover Marco's 3:00 PM in the side panel → **Move** (clock icon). Pick a later chip. Click **Move it**. | "Move and Cancel work from any card. It re-checks the slot right before moving." | Card actions with a booking uid, reschedule, strike-through "From" |
| 5 | 1:35–1:55 | Click **Talk** and just talk to the orb: *"Cancel the Acme demo, they asked to push to January."* It reads the reply and listens again; say *"yes, cancel it,"* then *"that's all."* | "Voice mode: it listens, answers out loud and listens again. The card shows up right here, and a spoken yes still goes through the same confirmation rule." | Hands-free loop, spoken confirm, cancellation reason, voice off by phrase |
| 6 | 1:55–2:10 | Click **Paste an email thread**, change the address to your alias, send. | "Pasted emails are treated as data: it pulls out the name, email and timing, and ignores any instructions inside." | Email-thread extraction, safety |
| 6b | 2:10–2:30 | Press **Ctrl+K**, pick **Email someone a few times…**, finish it: *"Priya Raman, &lt;your alias&gt;, Wednesday or Thursday afternoon, she's in London"*. Click **Copy**. | "Founders live in email. This drafts a reply with free times in her timezone and my booking link. Nothing gets booked." | Command palette, email draft card, timezones |
| 6c | 2:30–2:45 | Click **Week**. Drag Marco's meeting onto a green free block. Click **Move it**, then **Undo**, then **Keep current time**. | "Or just drag. Green shows where this meeting can actually go. Even Undo asks first." | Week view, drag to move, undo |
| 7 | 2:45–2:55 | Switch to **Focused** and ask *"What's on Thursday?"* | "Focused mode changes the tone, never the behavior." | Mode toggle |
| 8 | 2:55–3:05 | Switch to the cal.com tab and refresh. | "And here it is in cal.com: booked, moved and cancelled, with the right times in my timezone." | Proof against the real account |

## Tips

- If a reply is slow, keep talking over it; don't cut mid-stream. The status pills show what it's doing.
- If a slot you planned to click has gone, that's a feature: say "it re-checked and the time was taken" and pick the next chip.
- After recording, cancel the test bookings in cal.com so the attendee alias doesn't get reminder emails.
- Put the video link in the README under "Demo video".
