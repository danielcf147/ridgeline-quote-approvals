"""The service's notion of "now". Never reads the system clock."""
from __future__ import annotations

from datetime import date, datetime

from app.config import load_settings


class Clock:
    def __init__(self, now: datetime):
        if now.tzinfo is None:
            raise ValueError("Clock needs a timezone-aware datetime")
        self._now = now

    def now(self) -> datetime:
        return self._now

    def today(self) -> date:
        # The calendar date in PROCESSING_TIME's own offset (Central for the sample).
        return self._now.date()


def from_env() -> Clock:
    return Clock(load_settings().processing_time)
