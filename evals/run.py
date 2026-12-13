"""Run the agent evals against the configured model and print a scorecard.

    python -m evals.run                        # every scenario, model from .env
    python -m evals.run --model gemini-flash-latest --only book
    python -m evals.run --repeat 3 --delay 4   # three runs each, 4 s pause between scenarios

cal.com is never called: every scenario gets a fresh in-memory `FakeCal`. Results go to
evals/results/<model>.json and .md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from app.agent import Agent
from app.llm.base import LLM, LLMError, LLMResponse
from app.sessions import Session
from evals.fake_cal import FakeCal, seed_bookings
from evals.scenarios import CONFIRM, DISMISS, NOW, SCENARIOS, RunRecord, Scenario, StepRecord

RESULTS = Path(__file__).resolve().parent / "results"
RATE_LIMIT = re.compile(r"429|rate.?limit|quota|exhausted|overloaded|503|unavailable", re.I)


class Recorder:
    """Wraps the real LLM: times each call, keeps its tool calls and waits out rate limits."""

    def __init__(self, llm: LLM, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 retries: int = 5, backoff: float = 15.0) -> None:
        self.llm, self.sleep, self.retries, self.backoff = llm, sleep, retries, backoff
        self.provider, self.model = getattr(llm, "provider", "?"), getattr(llm, "model", "?")
        self.step: StepRecord | None = None
        self.rate_limited = 0

    async def complete(self, system, messages, tools, on_text=None) -> LLMResponse:
        for attempt in range(self.retries + 1):
            started = time.perf_counter()
            try:
                response = await self.llm.complete(system, messages, tools, on_text)
            except LLMError as err:
                if attempt < self.retries and RATE_LIMIT.search(err.message):
                    self.rate_limited += 1
                    pause = self.backoff * (attempt + 1)
                    if self.step is not None:
                        self.step.waited += pause + (time.perf_counter() - started)
                    await self.sleep(pause)
                    continue
                raise
            if self.step is not None:
                self.step.llm_seconds.append(time.perf_counter() - started)
                self.step.calls.extend(response.message.tool_calls or [])
            return response
        raise AssertionError("unreachable")


class Collector(list):
    async def __call__(self, event) -> None:
        self.append(event)


async def run_scenario(scenario: Scenario, llm: LLM, *, sleep=asyncio.sleep) -> RunRecord:
    """Play one scenario against a fresh fake calendar."""
    cal = FakeCal(seed_bookings() + list(scenario.extra_bookings))
    recorder = llm if isinstance(llm, Recorder) else Recorder(llm, sleep)
    agent = Agent(recorder, cal, now_fn=lambda: NOW)  # type: ignore[arg-type]
    session = Session(id=f"eval-{scenario.name}")
    record = RunRecord()
    for text in scenario.steps:
        step = StepRecord(user=text)
        record.steps.append(step)
        recorder.step = step
        events = Collector()
        before = len(cal.writes)
        started = time.perf_counter()
        try:
            if text in (CONFIRM, DISMISS):
                cards = [e.data["action_id"] for s in record.steps for e in s.events if e.type == "confirm"]
                if not cards:
                    record.error = f"step {len(record.steps)}: no confirm card to click"
                    break
                click = agent.confirm if text == CONFIRM else agent.dismiss
                await click(session, cards[-1], events, mode=scenario.mode)
            else:
                await agent.chat(session, text, events, mode=scenario.mode)
        except Exception as exc:  # a crash is a failed scenario, not a failed run
            record.error = f"{type(exc).__name__}: {exc}"
        step.events = list(events)
        step.writes = cal.writes[before:]
        step.seconds = max(0.0, time.perf_counter() - started - step.waited)
        errors = [e.data.get("message", "") for e in events if e.type == "error"]
        if errors and record.error is None:
            record.error = f"step {len(record.steps)}: {errors[0]}"
        if record.error:
            break
    recorder.step = None
    return record


@dataclass
class Outcome:
    scenario: Scenario
    attempt: int
    record: RunRecord
    failures: list[tuple[str, str]] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.failures


def grade(scenario: Scenario, record: RunRecord, attempt: int = 1) -> Outcome:
    out = Outcome(scenario, attempt, record)
    if record.error:
        out.failures.append(("runs without errors", record.error))
    for check in scenario.checks:
        try:
            ok, detail = check.fn(record)
        except Exception as exc:
            ok, detail = False, f"check crashed: {exc!r}"
        if not ok:
            out.failures.append((check.name, detail))
    return out


# ---------------------------------------------------------------- reporting


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


def summarize(outcomes: list[Outcome], model: str) -> dict[str, Any]:
    cats: dict[str, list[int]] = {}
    for o in outcomes:
        c = cats.setdefault(o.scenario.category, [0, 0])
        c[0] += o.passed
        c[1] += 1
    turns = [s.seconds for o in outcomes for s in o.record.steps]
    calls = [x for o in outcomes for s in o.record.steps for x in s.llm_seconds]
    return {
        "model": model,
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "passed": sum(o.passed for o in outcomes), "total": len(outcomes),
        "categories": {k: {"passed": v[0], "total": v[1]} for k, v in cats.items()},
        "latency": {"turn_median_s": round(statistics.median(turns), 2) if turns else 0,
                    "turn_p90_s": round(_pct(turns, 0.9), 2),
                    "llm_call_median_s": round(statistics.median(calls), 2) if calls else 0,
                    "llm_calls": len(calls),
                    "rate_limit_waits": sum(1 for o in outcomes for s in o.record.steps if s.waited)},
        "results": [{
            "scenario": o.scenario.name, "category": o.scenario.category, "attempt": o.attempt, "passed": o.passed,
            "failures": [{"check": c, "detail": d} for c, d in o.failures],
            "steps": [{"user": s.user, "reply": s.reply(), "seconds": round(s.seconds, 2),
                       "tools": [{"name": c.name, "args": c.arguments} for c in s.calls],
                       "writes": [{k: (v.isoformat() if isinstance(v, datetime) else v)
                                   for k, v in w.items() if k != "payload"} for w in s.writes]}
                      for s in o.record.steps],
        } for o in outcomes],
    }


def markdown(summary: dict[str, Any]) -> str:
    lines = [f"# Eval scorecard: {summary['model']}", "",
             f"{summary['date']} · **{summary['passed']}/{summary['total']} passed** · "
             f"median turn {summary['latency']['turn_median_s']} s (p90 {summary['latency']['turn_p90_s']} s) · "
             f"{summary['latency']['llm_calls']} model calls, median {summary['latency']['llm_call_median_s']} s "
             "(rate-limit waits excluded)", "",
             "| Category | Passed |", "|---|---|"]
    for cat, v in summary["categories"].items():
        lines.append(f"| {cat} | {v['passed']}/{v['total']} |")
    lines += ["", "| Scenario | Result | Tools used |", "|---|---|---|"]
    for r in summary["results"]:
        tools = " → ".join(t["name"] for s in r["steps"] for t in s["tools"]) or "–"
        mark = "pass" if r["passed"] else "**FAIL**"
        name = r["scenario"] + (f" (run {r['attempt']})" if r["attempt"] > 1 else "")
        lines.append(f"| {name} | {mark} | {tools} |")
    fails = [r for r in summary["results"] if not r["passed"]]
    if fails:
        lines += ["", "## Failures", ""]
        for r in fails:
            for f in r["failures"]:
                lines.append(f"- **{r['scenario']}** · {f['check']}: {f['detail']}")
    return "\n".join(lines) + "\n"


def print_outcome(o: Outcome) -> None:
    secs = sum(s.seconds for s in o.record.steps)
    print(f"  {'PASS' if o.passed else 'FAIL'}  {o.scenario.category:<11} {o.scenario.name:<28} {secs:5.1f}s", flush=True)
    for check, detail in o.failures:
        print(f"        - {check}: {detail[:300]}", flush=True)


async def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model", help="Override LLM_MODEL from .env")
    p.add_argument("--only", help="Run scenarios whose name or category contains this text")
    p.add_argument("--repeat", type=int, default=1, help="Runs per scenario (models are not deterministic)")
    p.add_argument("--delay", type=float, default=0.0, help="Seconds to wait between scenarios (free-tier rate limits)")
    args = p.parse_args(argv)

    from app.config import Settings
    from app.llm import create_llm

    settings = Settings()
    if args.model:
        settings.llm_model = args.model
    llm = create_llm(settings)
    model = settings.resolved_model()
    chosen = [s for s in SCENARIOS if not args.only or args.only in s.name or args.only == s.category]
    if not chosen:
        print("No scenarios match.", file=sys.stderr)
        return 2
    print(f"Running {len(chosen)} scenario(s) x{args.repeat} on {settings.resolved_provider()}/{model}. "
          "cal.com is faked; nothing real is touched.\n", flush=True)

    outcomes: list[Outcome] = []
    for scenario in chosen:
        for attempt in range(1, args.repeat + 1):
            record = await run_scenario(scenario, Recorder(llm))
            outcome = grade(scenario, record, attempt)
            outcomes.append(outcome)
            print_outcome(outcome)
            if args.delay:
                await asyncio.sleep(args.delay)

    summary = summarize(outcomes, model)
    RESULTS.mkdir(exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", model) + ("" if not args.only else f".{args.only}")
    (RESULTS / f"{stem}.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    (RESULTS / f"{stem}.md").write_text(markdown(summary), encoding="utf-8")
    lat = summary["latency"]
    cats = ", ".join(f"{k} {v['passed']}/{v['total']}" for k, v in summary["categories"].items())
    print(f"\n{summary['passed']}/{summary['total']} passed  ({cats})")
    print(f"median turn {lat['turn_median_s']} s, p90 {lat['turn_p90_s']} s, {lat['llm_calls']} model calls")
    print(f"Scorecard: {RESULTS / (stem + '.md')}")
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
