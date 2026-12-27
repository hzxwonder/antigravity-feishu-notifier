"""Rate limiting, deduplication, and debounce controls to stay safely below Feishu limits."""
from __future__ import annotations

import collections
import time
from typing import Deque, Dict, Optional, Tuple


class TokenBucketRateLimiter:
    """Conservative client-side rate limiter (default <= 1 msg / 1.5s, burst 3).

    Feishu IM send API allows far higher QPS, so keeping client sends gentle
    protects against accidental hook loops and avoids triggering platform throttling.
    """

    def __init__(self, rate_per_sec: float = 0.65, capacity: float = 3.0) -> None:
        self.rate_per_sec = max(0.05, float(rate_per_sec))
        self.capacity = max(1.0, float(capacity))
        self.tokens = self.capacity
        self.last_refill = time.monotonic()

    def _refill(self, now: float) -> None:
        elapsed = max(0.0, now - self.last_refill)
        self.tokens = min(self.capacity, self.tokens + elapsed * self.rate_per_sec)
        self.last_refill = now

    def try_acquire(self, cost: float = 1.0, now: Optional[float] = None) -> Tuple[bool, float]:
        t = time.monotonic() if now is None else now
        self._refill(t)
        if self.tokens >= cost:
            self.tokens -= cost
            return True, 0.0
        wait = (cost - self.tokens) / self.rate_per_sec
        return False, wait

    def wait_and_acquire(self, cost: float = 1.0, max_wait_sec: float = 10.0) -> bool:
        deadline = time.monotonic() + max_wait_sec
        while True:
            ok, wait = self.try_acquire(cost=cost)
            if ok:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(wait, remaining, 0.5))


class EventDeduplicator:
    """TTL-based event deduplication to avoid duplicate cards from retries or repeated hooks."""

    def __init__(self, max_entries: int = 500) -> None:
        self.max_entries = max_entries
        self._seen: Dict[str, float] = {}

    def is_duplicate(self, key: str, ttl_sec: float = 30.0, now: Optional[float] = None) -> bool:
        t = time.time() if now is None else now
        # Prune expired occasionally
        if len(self._seen) > self.max_entries:
            self._seen = {k: exp for k, exp in self._seen.items() if exp > t}
        exp = self._seen.get(key)
        if exp is not None and exp > t:
            return True
        self._seen[key] = t + ttl_sec
        return False


class SlidingWindowCounter:
    """Sliding-window cap for inbound remote replies to prevent accidental reply loops."""

    def __init__(self, max_events: int = 10, window_sec: float = 60.0) -> None:
        self.max_events = max_events
        self.window_sec = window_sec
        self._timestamps: Deque[float] = collections.deque()

    def allow(self, now: Optional[float] = None) -> bool:
        t = time.monotonic() if now is None else now
        cutoff = t - self.window_sec
        while self._timestamps and self._timestamps[0] < cutoff:
            self._timestamps.popleft()
        if len(self._timestamps) >= self.max_events:
            return False
        self._timestamps.append(t)
        return True
