"""Terminal chat on the same agent as the web UI.

    python cli.py

Commands: /yes [id] and /no [id] press a card's buttons, /mode fun|focused, /new, /quit.
"""

from __future__ import annotations

import asyncio
import sys

from app.agent import Agent
from app.calcom import CalComClient
from app.config import get_settings
from app.llm import create_llm
from app.sessions import SessionStore
from app.tools import UIEvent

DIM, BOLD, RED, GREEN, RESET = "\033[2m", "\033[1m", "\033[31m", "\033[32m", "\033[0m"


class Printer:
    """Renders UI events as plain terminal text."""

    def __init__(self) -> None:
        self.mid_text = False
        self.last_card: str | None = None

    def _break(self) -> None:
        if self.mid_text:
            print()
            self.mid_text = False

    async def __call__(self, event: UIEvent) -> None:
        d = event.data
        if event.type == "text":
            if "delta" in d:
                print(d["delta"], end="", flush=True)
                self.mid_text = True
            else:
                self._break()
                print(d["text"])
            return
        self._break()
        if event.type == "status":
            mark = {"running": "…", "done": f"{GREEN}✓{RESET}", "error": f"{RED}✗{RESET}"}[d["state"]]
            if d["state"] != "running":
                print(f"  {DIM}{d['text']}{RESET} {mark}")
        elif event.type == "slots":
            times = "  ".join(f"[{s['label']}]" for s in d["slots"])
            print(f"  {BOLD}{d['title']}{RESET}\n  {times}")
        elif event.type == "bookings":
            print(f"  {BOLD}{d['title']}{RESET}")
            for g in d["groups"]:
                print(f"  {DIM}{g['label']}{RESET}")
                for it in g["items"]:
                    print(f"    {it['time_label']:>8}  {it['title']}  {DIM}{it['who']} · {it['duration']} min · uid {it['uid']}{RESET}")
        elif event.type in ("confirm", "action_update"):
            self._card(d, event.type == "confirm")
        elif event.type == "error":
            print(f"  {RED}{d['message']}{RESET}")

    def _card(self, d: dict, asking: bool) -> None:
        badge = f"  [{d['badge'][1]}]" if d.get("badge") else ""
        print(f"  ┌ {BOLD}{d['title']}{RESET}{badge}  {DIM}({d['action_id']}){RESET}")
        for row in d["rows"]:
            value = f"~{row[1]}~" if len(row) > 2 and row[2] else row[1]
            print(f"  │ {row[0]:<10} {value}")
        if asking:
            self.last_card = d["action_id"]
            print(f"  └ {d['confirm_label']}: /yes   ·   {d['dismiss_label']}: /no   ·   or just say yes")


async def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    settings = get_settings()
    llm = create_llm(settings)
    store = SessionStore()
    session = store.get(None)
    mode = settings.default_mode
    printer = Printer()
    async with CalComClient(settings.cal_api_key.get_secret_value(), settings.cal_api_base_url) as cal:
        agent = Agent(llm, cal, tz_override=settings.user_timezone, default_mode=mode)
        print(f"{BOLD}Cal assistant{RESET} {DIM}({llm.provider} · {llm.model} · {mode} mode). /quit to leave.{RESET}")
        while True:
            try:
                line = await asyncio.to_thread(input, "\nyou › ")
            except (EOFError, KeyboardInterrupt):
                break
            line = line.strip()
            if not line:
                continue
            if line in ("/quit", "/exit"):
                break
            if line == "/new":
                session = store.get(None)
                print(f"{DIM}New chat.{RESET}")
                continue
            if line.startswith("/mode"):
                choice = line.split()[-1]
                if choice in ("fun", "focused"):
                    mode = choice
                print(f"{DIM}Mode: {mode}{RESET}")
                continue
            if line.split()[0] in ("/yes", "/no"):
                parts = line.split()
                action_id = parts[1] if len(parts) > 1 else printer.last_card
                if not action_id:
                    print(f"{DIM}No card to answer.{RESET}")
                    continue
                handler = agent.confirm if parts[0] == "/yes" else agent.dismiss
                await handler(session, action_id, printer, mode=mode)
                continue
            await agent.chat(session, line, printer, mode=mode)
            printer._break()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
