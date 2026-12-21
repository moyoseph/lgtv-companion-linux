"""Logind-free suspend detection.

(CLOCK_BOOTTIME - CLOCK_MONOTONIC) grows by exactly the time spent suspended,
so comparing it against a value saved earlier answers "did the machine sleep
since then?" without subscribing to anything — it works the same whichever
path drove the suspend (lgtvc-sleep unit, daemon power events, or neither).
"""

from __future__ import annotations

import time

# A jump above this many seconds counts as a suspend (both clocks are slewed
# identically by NTP, so the difference only moves while suspended).
SUSPEND_JUMP = 1.0


def suspended_seconds() -> float:
    """Seconds spent suspended since boot (0.0 where CLOCK_BOOTTIME is
    unavailable — callers' resume detection is then simply inert)."""
    clock = getattr(time, "CLOCK_BOOTTIME", None)   # Linux-only
    if clock is None:
        return 0.0
    try:
        return time.clock_gettime(clock) - time.monotonic()
    except OSError:
        return 0.0
