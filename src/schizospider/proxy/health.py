"""Per-proxy global health tracking.

Complement to ``schizospider.throttle.HostThrottle``. While the throttler
tracks fine-grained per-``(host, proxy)`` rate-limit state — slow this
specific combination down, hard-block it for a while — the *health* layer
asks a different question: has this proxy stopped working entirely across
all hosts?

A proxy is healthy until it racks up ``banish_threshold`` consecutive
failures across any hosts. Any success along the way resets the counter.
Once banished, a proxy stays banished for the remainder of the run; the
caller can re-instate via ``unbanish`` if it wants to test recovery.

The caller decides what counts as success vs. failure — typically the
crawler maps network errors and proxy-specific HTTP statuses
(502/503/504/407) to failure, everything else to success. ProxyHealth
itself takes no opinion on classification.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Iterable, Optional

log = logging.getLogger("schizospider.proxy.health")


@dataclass
class _ProxyState:
    consecutive_failures: int = 0
    total_successes: int = 0
    total_failures: int = 0
    banished: bool = False
    last_status: Optional[int] = None
    last_reason: Optional[str] = None  # last failure reason, if any


class ProxyHealth:
    """Tracks global health of each proxy in a multi-proxy crawl.

    Banishment is per-run, sticky, and based on consecutive failures across
    any hosts. A proxy that's "just slow for one host" stays healthy as long
    as it works for other hosts — that's the throttler's domain, not this.
    """

    def __init__(self, *, banish_threshold: int = 5) -> None:
        if banish_threshold < 1:
            raise ValueError("banish_threshold must be >= 1")
        self.banish_threshold = int(banish_threshold)
        self._state: dict[str, _ProxyState] = {}

    # --- internal ---
    def _state_for(self, proxy_id: str) -> _ProxyState:
        s = self._state.get(proxy_id)
        if s is None:
            s = _ProxyState()
            self._state[proxy_id] = s
        return s

    # --- recording outcomes ---
    def record_success(self, proxy_id: str, *, status: Optional[int] = None) -> None:
        """Mark a successful use of this proxy. Resets the consecutive-failure
        counter (does NOT un-banish; banishment is sticky for the run)."""
        s = self._state_for(proxy_id)
        s.consecutive_failures = 0
        s.total_successes += 1
        s.last_status = status
        s.last_reason = None

    def record_failure(
        self,
        proxy_id: str,
        *,
        status: Optional[int] = None,
        reason: Optional[str] = None,
    ) -> None:
        """Mark a failed use of this proxy. Banishes the proxy if it crosses
        ``banish_threshold`` consecutive failures."""
        s = self._state_for(proxy_id)
        s.consecutive_failures += 1
        s.total_failures += 1
        s.last_status = status
        s.last_reason = reason
        if not s.banished and s.consecutive_failures >= self.banish_threshold:
            s.banished = True
            log.warning(
                "proxy health: %s banished after %d consecutive failures "
                "(last: status=%s reason=%s)",
                proxy_id, s.consecutive_failures, status, reason,
            )

    # --- querying ---
    def is_alive(self, proxy_id: str) -> bool:
        """True if this proxy can still be used (i.e. not banished)."""
        s = self._state.get(proxy_id)
        return s is None or not s.banished

    def is_banished(self, proxy_id: str) -> bool:
        """True if this proxy has been banished for the run."""
        s = self._state.get(proxy_id)
        return s is not None and s.banished

    def available(self, proxy_ids: Iterable[str]) -> list[str]:
        """Return the subset of ``proxy_ids`` that are still alive, preserving
        input order. Useful for filtering a candidate pool before consulting
        the throttler."""
        return [pid for pid in proxy_ids if self.is_alive(pid)]

    def consecutive_failures(self, proxy_id: str) -> int:
        """Current consecutive-failure count for a proxy (0 if unseen)."""
        s = self._state.get(proxy_id)
        return s.consecutive_failures if s else 0

    # --- manual control ---
    def banish(self, proxy_id: str, *, reason: Optional[str] = None) -> None:
        """Force-banish a proxy. Used when the caller has out-of-band evidence
        of badness (e.g., the proxy was caught tampering with a real fetch's
        canary in a future paranoid mode)."""
        s = self._state_for(proxy_id)
        if not s.banished:
            log.warning("proxy health: %s manually banished (%s)", proxy_id, reason)
        s.banished = True
        if reason is not None:
            s.last_reason = reason

    def unbanish(self, proxy_id: str) -> None:
        """Lift a banishment and reset the consecutive-failure counter.

        Mostly useful for tests and for a hypothetical recovery-probe feature.
        Does not clear lifetime success/failure totals.
        """
        s = self._state.get(proxy_id)
        if s is None:
            return
        s.banished = False
        s.consecutive_failures = 0

    # --- diagnostics ---
    def snapshot(self) -> dict[str, dict]:
        """Read-only view of per-proxy state for the TUI."""
        return {
            pid: {
                "consecutive_failures": s.consecutive_failures,
                "total_successes": s.total_successes,
                "total_failures": s.total_failures,
                "banished": s.banished,
                "last_status": s.last_status,
                "last_reason": s.last_reason,
            }
            for pid, s in self._state.items()
        }
