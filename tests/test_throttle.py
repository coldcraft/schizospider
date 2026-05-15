"""Tests for the per-host adaptive throttler.

These cover the pure update logic (record / delay_for / parse_retry_after)
without needing real time to pass, plus a couple of asyncio-aware tests for
wait_turn that use the existing pytest-asyncio harness.
"""

from __future__ import annotations

import asyncio
import time
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone

import pytest

from schizospider.throttle import HostThrottle, parse_retry_after


# ----- parse_retry_after -----

def test_retry_after_none():
    assert parse_retry_after(None) is None
    assert parse_retry_after("") is None
    assert parse_retry_after("   ") is None


def test_retry_after_seconds():
    assert parse_retry_after("0") == 0.0
    assert parse_retry_after("5") == 5.0
    assert parse_retry_after("120") == 120.0


def test_retry_after_seconds_clamps_to_max():
    assert parse_retry_after("99999", max_s=300.0) == 300.0
    assert parse_retry_after("301", max_s=300.0) == 300.0
    assert parse_retry_after("299", max_s=300.0) == 299.0


def test_retry_after_http_date_future():
    now = datetime.now(timezone.utc)
    future = now + timedelta(seconds=42)
    header = format_datetime(future)
    parsed = parse_retry_after(header, now_wall=now.timestamp(), max_s=300.0)
    assert parsed is not None
    assert 40 <= parsed <= 44  # tolerate 1-2s of rounding


def test_retry_after_http_date_past_is_zero():
    now = datetime.now(timezone.utc)
    past = now - timedelta(seconds=60)
    header = format_datetime(past)
    parsed = parse_retry_after(header, now_wall=now.timestamp(), max_s=300.0)
    assert parsed == 0.0


def test_retry_after_garbage_is_none():
    assert parse_retry_after("not a number") is None
    assert parse_retry_after("tomorrow at noon") is None


# ----- HostThrottle.record / delay_for -----

def _t(min_delay=0.1, max_delay=30.0, target=1.0):
    return HostThrottle(
        min_delay_s=min_delay,
        max_delay_s=max_delay,
        target_concurrency=target,
    )


def test_delay_for_unknown_host_returns_min():
    t = _t(min_delay=0.25)
    assert t.delay_for("unseen.example") == pytest.approx(0.25)


def test_record_200_low_latency_holds_at_min():
    t = _t(min_delay=0.5)
    # Very fast response, target_concurrency=1.0 -> target_delay = 0.001, clamped to 0.5
    for _ in range(10):
        t.record("a.example", status=200, latency_ms=10)
    assert t.delay_for("a.example") == pytest.approx(0.5)


def test_record_200_high_latency_raises_delay_toward_latency():
    t = _t(min_delay=0.1, max_delay=30.0, target=1.0)
    # latency = 4000ms -> target_delay = 4.0; smoothing averages with current delay (0.1)
    # so each call moves halfway toward 4.0.
    for _ in range(20):
        t.record("slow.example", status=200, latency_ms=4000)
    # Should be very close to 4.0 after many iterations.
    assert 3.5 <= t.delay_for("slow.example") <= 4.0


def test_record_429_without_retry_after_doubles_delay():
    t = _t(min_delay=0.5, max_delay=30.0)
    # Seed at min_delay
    t.record("h.example", status=200, latency_ms=100)
    base = t.delay_for("h.example")
    t.record("h.example", status=429, latency_ms=100)
    after = t.delay_for("h.example")
    # 429 without Retry-After: smoothing gives at-least-current, then ×2.
    assert after >= 2 * base - 1e-6


def test_record_503_without_retry_after_doubles_delay():
    t = _t(min_delay=0.5, max_delay=30.0)
    t.record("h.example", status=200, latency_ms=100)
    base = t.delay_for("h.example")
    t.record("h.example", status=503, latency_ms=100)
    assert t.delay_for("h.example") >= 2 * base - 1e-6


def test_record_429_with_retry_after_sets_block():
    t = HostThrottle(min_delay_s=0.5, max_delay_s=30.0, max_retry_after_s=300.0)
    t.record("h.example", status=429, latency_ms=100, retry_after="10")
    blocked = t.blocked_for("h.example")
    assert 9.5 <= blocked <= 10.5  # approx 10s, allow scheduling slop
    # Delay should also be doubled for the resume.
    assert t.delay_for("h.example") == pytest.approx(1.0)


def test_record_429_with_retry_after_clamps():
    t = HostThrottle(min_delay_s=0.5, max_delay_s=30.0, max_retry_after_s=5.0)
    t.record("h.example", status=429, latency_ms=100, retry_after="9999")
    blocked = t.blocked_for("h.example")
    assert 4.5 <= blocked <= 5.5


def test_record_error_never_speeds_up():
    t = _t(min_delay=0.1, max_delay=30.0)
    # Build delay up with high latency
    for _ in range(20):
        t.record("h.example", status=200, latency_ms=4000)
    high = t.delay_for("h.example")
    # Now feed a fast-response *error*. Algorithm should NOT speed up.
    t.record("h.example", status=500, latency_ms=10)
    assert t.delay_for("h.example") >= high - 1e-6


def test_record_clean_response_after_high_returns_toward_target():
    t = _t(min_delay=0.1, max_delay=30.0, target=1.0)
    # Crank it up
    for _ in range(20):
        t.record("h.example", status=200, latency_ms=4000)
    assert t.delay_for("h.example") > 1.0
    # Now feed clean fast responses: smoothing should drag delay back down.
    for _ in range(20):
        t.record("h.example", status=200, latency_ms=50)
    assert t.delay_for("h.example") < 0.5


def test_record_per_host_isolation():
    t = _t(min_delay=0.1, max_delay=30.0)
    t.record("a.example", status=429, latency_ms=100, retry_after="20")
    t.record("b.example", status=200, latency_ms=50)
    assert t.blocked_for("a.example") > 15
    assert t.blocked_for("b.example") == 0
    assert t.delay_for("a.example") > t.delay_for("b.example")


def test_record_max_delay_caps():
    t = _t(min_delay=0.1, max_delay=2.0, target=1.0)
    for _ in range(50):
        t.record("h.example", status=429, latency_ms=10_000)
    assert t.delay_for("h.example") == pytest.approx(2.0)


def test_record_none_status_treated_as_error():
    """Network-level failures (timeout, connection refused) come in as status=None."""
    t = _t(min_delay=0.1, max_delay=30.0)
    # Build a delay
    for _ in range(10):
        t.record("h.example", status=200, latency_ms=2000)
    high = t.delay_for("h.example")
    # A status=None with fast latency must NOT lower it.
    t.record("h.example", status=None, latency_ms=50)
    assert t.delay_for("h.example") >= high - 1e-6


def test_snapshot_shape():
    from schizospider.throttle import DIRECT_PROXY_ID

    t = _t()
    t.record("a.example", status=200, latency_ms=100)
    t.record("b.example", status=429, latency_ms=100, retry_after="5")
    snap = t.snapshot()
    # Default proxy_id is DIRECT_PROXY_ID; keys are (host, proxy_id) tuples.
    assert set(snap.keys()) == {
        ("a.example", DIRECT_PROXY_ID),
        ("b.example", DIRECT_PROXY_ID),
    }
    for v in snap.values():
        assert "delay_s" in v and "blocked_for_s" in v and "samples" in v


# ----- HostThrottle.wait_turn (async) -----

async def test_wait_turn_first_call_does_not_block():
    t = _t(min_delay=0.05)
    start = time.monotonic()
    await asyncio.wait_for(t.wait_turn("h.example"), timeout=1.0)
    elapsed = time.monotonic() - start
    assert elapsed < 0.5  # near-instant for first call


async def test_wait_turn_enforces_gap_between_calls():
    t = _t(min_delay=0.2)
    await t.wait_turn("h.example")
    start = time.monotonic()
    await asyncio.wait_for(t.wait_turn("h.example"), timeout=2.0)
    elapsed = time.monotonic() - start
    # Should have waited approximately min_delay = 0.2s.
    assert 0.15 <= elapsed <= 0.6


async def test_wait_turn_respects_hard_block_from_retry_after():
    t = _t(min_delay=0.05, max_delay=30.0)
    t.record("h.example", status=429, latency_ms=100, retry_after="1")
    start = time.monotonic()
    await asyncio.wait_for(t.wait_turn("h.example"), timeout=3.0)
    elapsed = time.monotonic() - start
    # Roughly 1s of hard block.
    assert 0.8 <= elapsed <= 1.6


async def test_wait_turn_concurrent_callers_serialize():
    """Two callers to the same host must not both fire immediately."""
    t = _t(min_delay=0.15)
    # Prime by reserving the first slot
    await t.wait_turn("h.example")
    start = time.monotonic()
    # Two new callers race for the next slot
    await asyncio.gather(
        t.wait_turn("h.example"),
        t.wait_turn("h.example"),
    )
    elapsed = time.monotonic() - start
    # After the prime call, each of the two callers must wait min_delay
    # before its own slot. They serialize, so total >= 2 * 0.15 = 0.3s.
    assert elapsed >= 0.25


async def test_wait_turn_different_hosts_do_not_block_each_other():
    t = _t(min_delay=1.0)  # big delay so blocking would be obvious
    await t.wait_turn("a.example")
    start = time.monotonic()
    await asyncio.wait_for(t.wait_turn("b.example"), timeout=1.0)
    elapsed = time.monotonic() - start
    assert elapsed < 0.2  # b.example unaffected by a.example's delay


# ----- HostThrottle.__init__ validation -----

def test_init_rejects_negative_min_delay():
    with pytest.raises(ValueError):
        HostThrottle(min_delay_s=-0.1, max_delay_s=10.0)


def test_init_rejects_max_below_min():
    with pytest.raises(ValueError):
        HostThrottle(min_delay_s=5.0, max_delay_s=1.0)


def test_init_rejects_nonpositive_target():
    with pytest.raises(ValueError):
        HostThrottle(min_delay_s=0.1, max_delay_s=10.0, target_concurrency=0)
    with pytest.raises(ValueError):
        HostThrottle(min_delay_s=0.1, max_delay_s=10.0, target_concurrency=-1.0)


# ============================================================================
# Proxy-aware keying: state per (host, proxy_id) bucket.
# ============================================================================

from schizospider.throttle import DIRECT_PROXY_ID  # noqa: E402


def test_record_per_proxy_buckets_are_independent():
    """Two proxies for the same host must have independent throttle state."""
    t = _t(min_delay=0.1, max_delay=30.0)
    # Hammer proxy A; leave proxy B untouched.
    for _ in range(20):
        t.record("h.example", proxy_id="proxyA", status=200, latency_ms=4000)
    assert t.delay_for("h.example", proxy_id="proxyA") > 1.0
    assert t.delay_for("h.example", proxy_id="proxyB") == pytest.approx(0.1)


def test_record_429_on_one_proxy_does_not_block_others():
    """A Retry-After on proxy A must not block proxy B for the same host."""
    t = _t(min_delay=0.1, max_delay=30.0)
    t.record(
        "h.example",
        proxy_id="proxyA",
        status=429,
        latency_ms=100,
        retry_after="60",
    )
    # proxyA is blocked.
    assert t.blocked_for("h.example", proxy_id="proxyA") > 50
    # proxyB is unaffected — still 0 wait.
    assert t.blocked_for("h.example", proxy_id="proxyB") == 0.0


def test_direct_and_proxied_state_are_distinct():
    """DIRECT_PROXY_ID is just another bucket; it doesn't bleed into proxies."""
    t = _t(min_delay=0.1)
    # Hammer direct (no proxy_id arg).
    for _ in range(20):
        t.record("h.example", status=200, latency_ms=4000)
    high = t.delay_for("h.example")  # direct
    fresh = t.delay_for("h.example", proxy_id="some-proxy")
    assert high > 1.0
    assert fresh == pytest.approx(0.1)


def test_default_proxy_id_is_direct():
    """Existing single-arg call sites continue to work via DIRECT_PROXY_ID."""
    t = _t(min_delay=0.5)
    t.record("h.example", status=200, latency_ms=100)
    # Same state visible whether you ask without proxy_id or with the sentinel.
    assert t.delay_for("h.example") == t.delay_for(
        "h.example", proxy_id=DIRECT_PROXY_ID
    )


async def test_wait_turn_different_proxies_do_not_block_each_other():
    """Two proxies for the same host can fire simultaneously after their primes."""
    t = _t(min_delay=1.0)  # big delay so blocking would be obvious
    await t.wait_turn("h.example", proxy_id="A")
    start = time.monotonic()
    # B has never been used → immediate.
    await asyncio.wait_for(
        t.wait_turn("h.example", proxy_id="B"), timeout=1.0
    )
    elapsed = time.monotonic() - start
    assert elapsed < 0.2


def test_soonest_proxy_for_empty_list_returns_none():
    t = _t()
    assert t.soonest_proxy_for("h.example", []) is None


def test_soonest_proxy_for_prefers_fresh_proxy():
    """An untouched (host, proxy) bucket beats any used one."""
    t = _t(min_delay=0.1)
    # Burn down proxyA — give it a real delay.
    for _ in range(10):
        t.record("h.example", proxy_id="proxyA", status=200, latency_ms=4000)
    # Fresh proxyB hasn't been touched at all for this host.
    pick = t.soonest_proxy_for("h.example", ["proxyA", "proxyB"])
    assert pick == "proxyB"


def test_soonest_proxy_for_picks_least_blocked_when_all_used():
    """With both proxies in active use, pick the one whose next slot is earlier."""
    t = _t(min_delay=0.1, max_delay=30.0)
    # proxyA hit with a Retry-After (long block).
    t.record(
        "h.example", proxy_id="proxyA",
        status=429, latency_ms=100, retry_after="120",
    )
    # proxyB has a fast clean response (small per-host delay).
    t.record("h.example", proxy_id="proxyB", status=200, latency_ms=100)
    # B should win — A is hard-blocked for ~120s, B is just gap-delayed.
    pick = t.soonest_proxy_for("h.example", ["proxyA", "proxyB"])
    assert pick == "proxyB"


def test_soonest_proxy_for_returns_only_member_of_singleton_list():
    t = _t()
    t.record(
        "h.example", proxy_id="only",
        status=429, latency_ms=100, retry_after="60",
    )
    # Even though "only" is heavily blocked, with no alternative it's still
    # the answer.
    assert t.soonest_proxy_for("h.example", ["only"]) == "only"
