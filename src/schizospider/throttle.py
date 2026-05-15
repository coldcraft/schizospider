"""Per-host adaptive request pacing.

Algorithm is cribbed almost verbatim from Scrapy's AutoThrottle extension
(BSD-3-Clause; https://github.com/scrapy/scrapy/blob/master/scrapy/extensions/throttle.py),
plus explicit Retry-After honoring for 429/503.

The "delay" is the per-host gap between consecutive request *starts* —
i.e. the rate limit. Several requests may still be in-flight to the same
host concurrently if their starts are spread by `delay` each.

Scrapy's update rule, given target_concurrency=C and observed latency L:

    target_delay = max(C * L, MIN_DELAY)
    new_delay = (current_delay + target_delay) / 2     # exponential smoothing
    if response was an error: new_delay = max(new_delay, current_delay)
    delay = clamp(new_delay, MIN_DELAY, MAX_DELAY)

We additionally:
  * Apply a 2× penalty when status is 429 or 503 (above what smoothing gives).
  * Honor Retry-After (delta-seconds or HTTP-date) as a hard pause for that host,
    after which the host resumes at 2× the prior delay so we don't immediately
    re-trigger the limiter.
  * Cap any Retry-After value at `max_retry_after_s` so a server claiming
    "back off for a week" doesn't stall the crawler forever.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Optional

log = logging.getLogger("schizospider.throttle")


@dataclass
class _HostState:
    delay_s: float
    next_allowed_at: float = 0.0   # monotonic time
    blocked_until: float = 0.0     # monotonic time; hard pause from Retry-After
    last_status: Optional[int] = None
    samples: int = 0               # number of fetches recorded for this host


def parse_retry_after(
    value: Optional[str],
    *,
    now_wall: Optional[float] = None,
    max_s: float = 300.0,
) -> Optional[float]:
    """Parse RFC 7231 Retry-After header.

    Accepts either a non-negative integer number of seconds, or an HTTP-date.
    Returns the wait time in seconds, clamped to [0, max_s]. Returns None on
    a missing or malformed value.
    """
    if value is None:
        return None
    s = value.strip()
    if not s:
        return None
    if s.isdigit():
        try:
            return min(max(0.0, float(s)), max_s)
        except ValueError:
            return None
    # HTTP-date form ("Wed, 21 Oct 2015 07:28:00 GMT" etc.)
    try:
        dt = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    wall = now_wall if now_wall is not None else time.time()
    seconds = dt.timestamp() - wall
    if seconds < 0:
        return 0.0
    return min(seconds, max_s)


class HostThrottle:
    """Per-host adaptive pacing. Safe to share across asyncio workers.

    Workers call ``await wait_turn(host)`` immediately before issuing a fetch,
    and ``record(host, ...)`` immediately after the fetch completes (whether
    it succeeded, errored, or timed out).
    """

    def __init__(
        self,
        *,
        min_delay_s: float,
        max_delay_s: float = 30.0,
        target_concurrency: float = 1.0,
        max_retry_after_s: float = 300.0,
    ) -> None:
        if min_delay_s < 0:
            raise ValueError("min_delay_s must be >= 0")
        if max_delay_s < min_delay_s:
            raise ValueError("max_delay_s must be >= min_delay_s")
        if target_concurrency <= 0:
            raise ValueError("target_concurrency must be > 0")
        self.min_delay = float(min_delay_s)
        self.max_delay = float(max_delay_s)
        self.target = float(target_concurrency)
        self.max_retry_after = float(max_retry_after_s)
        self._state: dict[str, _HostState] = {}
        self._lock = asyncio.Lock()

    # --- internal ---
    def _state_for(self, host: str) -> _HostState:
        s = self._state.get(host)
        if s is None:
            s = _HostState(delay_s=self.min_delay)
            self._state[host] = s
        return s

    # --- public API ---
    async def wait_turn(self, host: str) -> None:
        """Block until ``host`` can accept another request start.

        Honors a hard Retry-After block as well as the current adaptive
        per-host delay. Reserves the next slot by advancing ``next_allowed_at``
        before returning, so two concurrent callers serialize correctly.
        """
        while True:
            async with self._lock:
                s = self._state_for(host)
                now = time.monotonic()
                if s.blocked_until > now:
                    wait = s.blocked_until - now
                else:
                    wait = max(0.0, s.next_allowed_at - now)
                if wait <= 0:
                    # Reserve the next slot under the lock so concurrent
                    # callers see the advanced timestamp.
                    s.next_allowed_at = max(now, s.next_allowed_at) + s.delay_s
                    return
            await asyncio.sleep(wait)
            # Loop to re-check state; another caller may have moved things
            # while we slept (especially Retry-After).

    def record(
        self,
        host: str,
        *,
        status: Optional[int],
        latency_ms: int,
        retry_after: Optional[str] = None,
    ) -> None:
        """Update host state after a fetch completes.

        Called for every fetch (success, error, or timeout). Pass
        ``status=None`` to signal a network-level failure (treated as an error
        but without the 429/503-specific penalties).
        """
        now = time.monotonic()
        latency_s = max(0.001, latency_ms / 1000.0)
        s = self._state_for(host)
        s.last_status = status
        s.samples += 1

        is_throttled = status in (429, 503)
        is_error = status is None or (status is not None and status >= 400)

        if is_throttled and retry_after:
            wait_s = parse_retry_after(retry_after, max_s=self.max_retry_after)
            if wait_s is not None and wait_s > 0:
                s.blocked_until = now + wait_s
                # On resume, restart at 2× prior delay so we don't immediately
                # re-trigger the same limiter.
                s.delay_s = min(
                    self.max_delay, max(s.delay_s, self.min_delay) * 2.0
                )
                log.info(
                    "throttle[%s]: %s with Retry-After=%.1fs -> blocked, "
                    "resume delay=%.2fs",
                    host, status, wait_s, s.delay_s,
                )
                return

        # Scrapy's AutoThrottle latency-targeting rule.
        target_delay = max(self.target * latency_s, self.min_delay)
        new_delay = (s.delay_s + target_delay) / 2.0
        if is_error:
            # Never speed up on error.
            new_delay = max(new_delay, s.delay_s)
        if is_throttled:
            # Extra penalty when explicitly throttled.
            new_delay = min(self.max_delay, new_delay * 2.0)
        s.delay_s = max(self.min_delay, min(self.max_delay, new_delay))

        if is_throttled:
            log.info(
                "throttle[%s]: %s without Retry-After -> delay=%.2fs",
                host, status, s.delay_s,
            )

    # --- diagnostics ---
    def delay_for(self, host: str) -> float:
        """Return current per-host delay in seconds (without touching state)."""
        s = self._state.get(host)
        return s.delay_s if s is not None else self.min_delay

    def blocked_for(self, host: str) -> float:
        """Return remaining hard-block time in seconds for ``host`` (0 if none)."""
        s = self._state.get(host)
        if s is None:
            return 0.0
        remaining = s.blocked_until - time.monotonic()
        return max(0.0, remaining)

    def snapshot(self) -> dict[str, dict[str, float]]:
        """Return a read-only view of per-host throttle state, for the TUI."""
        out: dict[str, dict[str, float]] = {}
        now = time.monotonic()
        for host, s in self._state.items():
            out[host] = {
                "delay_s": s.delay_s,
                "blocked_for_s": max(0.0, s.blocked_until - now),
                "last_status": s.last_status,  # type: ignore[dict-item]
                "samples": s.samples,
            }
        return out
