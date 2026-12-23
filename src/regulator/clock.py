import math
import time
from datetime import UTC, datetime, timedelta


class Clock:
    def mono(self):
        return time.monotonic()

    def utc(self):
        return datetime.now(UTC)


class VirtualClock(Clock):
    def __init__(self, start=datetime(2026, 1, 1, tzinfo=UTC)):
        if start.tzinfo is None or start.utcoffset() != timedelta(0):
            raise ValueError("UTC required")
        self.start = start
        self.us = 0

    def advance(self, seconds):
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("time reversal")
        self.us += round(1e6 * seconds)
        return self.mono()

    def mono(self):
        return self.us / 1e6

    def utc(self):
        return self.start + timedelta(microseconds=self.us)
