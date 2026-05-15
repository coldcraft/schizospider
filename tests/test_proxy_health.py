"""Tests for ProxyHealth global per-proxy tracking.

ProxyHealth is the companion to HostThrottle: while throttling decisions are
per-(host, proxy), health/banishment is global per-proxy. A proxy that fails
N times consecutively across any hosts gets banished from the rotation pool
for the rest of the run.
"""

from __future__ import annotations

import pytest

from schizospider.proxy.health import ProxyHealth


# ----- success / failure counting -----

def test_unseen_proxy_is_alive():
    h = ProxyHealth()
    assert h.is_alive("never-seen") is True
    assert h.is_banished("never-seen") is False
    assert h.consecutive_failures("never-seen") == 0


def test_success_keeps_proxy_alive():
    h = ProxyHealth(banish_threshold=3)
    for _ in range(10):
        h.record_success("p", status=200)
    assert h.is_alive("p")
    snap = h.snapshot()
    assert snap["p"]["total_successes"] == 10
    assert snap["p"]["consecutive_failures"] == 0


def test_failures_increment_counter():
    h = ProxyHealth(banish_threshold=5)
    h.record_failure("p", status=502)
    h.record_failure("p", status=503)
    assert h.consecutive_failures("p") == 2
    assert h.is_alive("p")  # not yet banished


def test_banishment_at_threshold():
    h = ProxyHealth(banish_threshold=3)
    h.record_failure("p")
    h.record_failure("p")
    assert h.is_alive("p")
    h.record_failure("p")  # 3rd consecutive — banish
    assert not h.is_alive("p")
    assert h.is_banished("p")


def test_success_resets_consecutive_counter():
    h = ProxyHealth(banish_threshold=3)
    h.record_failure("p")
    h.record_failure("p")
    h.record_success("p", status=200)
    assert h.consecutive_failures("p") == 0
    # Now 2 more failures should NOT banish (counter was reset).
    h.record_failure("p")
    h.record_failure("p")
    assert h.is_alive("p")


def test_success_does_not_unbanish():
    """Banishment is sticky for the run."""
    h = ProxyHealth(banish_threshold=2)
    h.record_failure("p")
    h.record_failure("p")
    assert h.is_banished("p")
    h.record_success("p", status=200)  # should not bring it back
    assert h.is_banished("p")


def test_per_proxy_isolation():
    h = ProxyHealth(banish_threshold=2)
    h.record_failure("a")
    h.record_failure("a")
    h.record_success("b", status=200)
    assert h.is_banished("a")
    assert h.is_alive("b")


# ----- available() filter -----

def test_available_returns_alive_proxies_in_input_order():
    h = ProxyHealth(banish_threshold=1)
    h.record_failure("dead-one")  # banished immediately
    candidates = ["alive-1", "dead-one", "alive-2"]
    assert h.available(candidates) == ["alive-1", "alive-2"]


def test_available_with_all_dead_returns_empty():
    h = ProxyHealth(banish_threshold=1)
    h.record_failure("a")
    h.record_failure("b")
    assert h.available(["a", "b"]) == []


def test_available_with_unseen_proxies_all_alive():
    h = ProxyHealth()
    assert h.available(["x", "y", "z"]) == ["x", "y", "z"]


# ----- manual banish / unbanish -----

def test_manual_banish():
    h = ProxyHealth(banish_threshold=100)  # never auto-banish
    h.banish("p", reason="caught tampering")
    assert h.is_banished("p")
    snap = h.snapshot()
    assert snap["p"]["banished"] is True
    assert snap["p"]["last_reason"] == "caught tampering"


def test_unbanish_restores():
    h = ProxyHealth(banish_threshold=2)
    h.record_failure("p")
    h.record_failure("p")
    assert h.is_banished("p")
    h.unbanish("p")
    assert h.is_alive("p")
    assert h.consecutive_failures("p") == 0


def test_unbanish_on_unseen_proxy_is_noop():
    h = ProxyHealth()
    h.unbanish("never-seen")  # must not raise
    assert h.is_alive("never-seen")


# ----- snapshot shape -----

def test_snapshot_includes_per_proxy_details():
    h = ProxyHealth(banish_threshold=10)
    h.record_success("p", status=200)
    h.record_failure("p", status=503, reason="bad gateway")
    snap = h.snapshot()
    assert "p" in snap
    record = snap["p"]
    assert record["total_successes"] == 1
    assert record["total_failures"] == 1
    assert record["consecutive_failures"] == 1
    assert record["banished"] is False
    assert record["last_status"] == 503
    assert record["last_reason"] == "bad gateway"


# ----- __init__ validation -----

def test_init_rejects_zero_threshold():
    with pytest.raises(ValueError):
        ProxyHealth(banish_threshold=0)


def test_init_rejects_negative_threshold():
    with pytest.raises(ValueError):
        ProxyHealth(banish_threshold=-3)


def test_default_threshold_is_reasonable():
    """Sanity: the default should be small enough to catch dead proxies fast
    but large enough not to trip on transient hiccups."""
    h = ProxyHealth()
    # 3 failures must not banish; 100 definitely must.
    for _ in range(3):
        h.record_failure("transient")
    h.record_success("transient", status=200)
    assert h.is_alive("transient")
    h2 = ProxyHealth()
    for _ in range(100):
        h2.record_failure("dead")
    assert h2.is_banished("dead")
