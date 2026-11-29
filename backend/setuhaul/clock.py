"""Demo clock.

The snapshot is dated 4 Aug 2026 (Asia/Kolkata). The engine reads "now" from here, never from the OS,
so the seeded day stays meaningful and tests can pin time.

    SETUHAUL_NOW         start instant, default 2026-08-04T10:42:00+05:30
    SETUHAUL_CLOCK_MODE  "running" (default: advances in real time from process start) or "frozen"
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_NOW = "2026-08-04T10:42:00+05:30"

_lock = threading.Lock()
_base: datetime = datetime.fromisoformat(os.environ.get("SETUHAUL_NOW", DEFAULT_NOW))
_started = time.monotonic()
_frozen = os.environ.get("SETUHAUL_CLOCK_MODE", "running") == "frozen"


def now() -> datetime:
    with _lock:
        if _frozen:
            return _base
        return _base + timedelta(seconds=time.monotonic() - _started)


def set_now(value: datetime | str, frozen: bool = True) -> None:
    """Pin the clock (tests, demo reset)."""
    global _base, _started, _frozen
    with _lock:
        _base = parse(value) if isinstance(value, str) else value
        _started = time.monotonic()
        _frozen = frozen


def parse(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=IST)


def iso(dt: datetime) -> str:
    return dt.astimezone(IST).isoformat(timespec="seconds")


def hhmm(dt: datetime | str) -> str:
    if isinstance(dt, str):
        dt = parse(dt)
    return dt.astimezone(IST).strftime("%H:%M")


def at_time(day_ref: datetime, hh: int, mm: int) -> datetime:
    """The same calendar day as day_ref, at hh:mm IST."""
    d = day_ref.astimezone(IST)
    return d.replace(hour=hh, minute=mm, second=0, microsecond=0)


def minutes(delta: timedelta) -> int:
    return int(round(delta.total_seconds() / 60))
