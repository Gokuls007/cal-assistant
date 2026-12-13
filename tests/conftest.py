"""Shared fixtures. Every test runs offline: respx intercepts all httpx traffic."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
import respx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Settings must never read a real .env during tests.
os.environ.setdefault("CAL_API_KEY", "cal_test_key")

from app.calcom import CalComClient  # noqa: E402

BASE = "https://api.cal.com/v2"
API_KEY = "cal_test_key"


class SleepRecorder:
    """Stands in for asyncio.sleep so retry tests don't wait."""

    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


@pytest.fixture
def sleeper() -> SleepRecorder:
    return SleepRecorder()


@pytest.fixture
def mock_api() -> Any:
    with respx.mock(base_url=BASE, assert_all_called=False) as router:
        yield router


@pytest.fixture
async def cal(mock_api: Any, sleeper: SleepRecorder) -> AsyncIterator[CalComClient]:
    client = CalComClient(API_KEY, BASE, sleep=sleeper)
    yield client
    await client.aclose()


def booking_json(uid: str = "bk1", **over: Any) -> dict[str, Any]:
    """A realistic v2 booking payload."""
    data: dict[str, Any] = {
        "id": 1,
        "uid": uid,
        "title": "Intro call between Gokul and Priya",
        "description": "",
        "status": "accepted",
        "start": "2026-12-17T19:30:00.000Z",
        "end": "2026-12-17T20:00:00.000Z",
        "duration": 30,
        "eventTypeId": 123,
        "eventType": {"id": 123, "slug": "30min"},
        "location": "https://app.cal.com/video/abc",
        "attendees": [{"name": "Priya Raman", "email": "priya@raman.dev", "timeZone": "America/New_York"}],
        "guests": ["cofounder@yourco.com"],
        "hosts": [{"id": 9, "name": "Gokul", "email": "me@example.com", "timeZone": "America/New_York"}],
        "bookingFieldsResponses": {"notes": "Intro"},
    }
    data.update(over)
    return data
