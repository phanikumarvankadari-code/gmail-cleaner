"""Token-bucket limiter measured in Gmail quota units (per-user ~250 units/sec)."""
from __future__ import annotations

import time


class RateLimiter:
    def __init__(self, units_per_sec: float = 200.0, clock=time.monotonic, sleep=time.sleep):
        if units_per_sec <= 0:
            raise ValueError("units_per_sec must be > 0")
        self.rate = float(units_per_sec)
        self._clock = clock
        self._sleep = sleep
        self._tokens = self.rate
        self._last = clock()

    def acquire(self, cost: float) -> None:
        cap = max(self.rate, cost)  # a request bigger than 1s of quota must still be able to pass
        while True:
            now = self._clock()
            self._tokens = min(cap, self._tokens + (now - self._last) * self.rate)
            self._last = now
            if self._tokens >= cost:
                self._tokens -= cost
                return
            self._sleep((cost - self._tokens) / self.rate)

    def slow_down(self, factor: float = 0.5, floor: float = 10.0) -> None:
        """Halve the sustained rate after a per-minute quota hit (never below `floor` units/sec)."""
        self.rate = max(floor, self.rate * factor)
        self._tokens = 0.0

    def penalize(self) -> None:
        """Called after a 429: drop the bucket so we pause before the next request."""
        self._tokens = 0.0
