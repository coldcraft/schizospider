"""Tests for the Crawler's proxy-mode initialization and helpers.

The full crawl loop launches a Playwright browser, which is too heavy for
unit tests. These tests cover the lighter pieces that we *can* exercise
without a real browser:

* ``__init__`` correctly populates ``_is_proxy_mode``, ``proxy_health``,
  ``_all_proxy_ids``, ``_proxy_by_id`` based on Settings.
* ``_select_proxy_and_ctx`` returns the right thing in direct vs. proxy
  mode, including the "all proxies banished" stop condition.
* ``_proxy_at_fault`` correctly classifies fetch outcomes.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from schizospider.config import Settings
from schizospider.crawler import Crawler
from schizospider.events import Bus
from schizospider.proxy.types import ProxyConfig
from schizospider.store import Store
from schizospider.throttle import DIRECT_PROXY_ID


def _make_settings(proxies=()):
    return Settings(
        seed="https://example.com/",
        run_id="test-run",
        out_root=Path("/tmp/test-out"),
        proxies=proxies,
        proxy_banish_threshold=3,
    )


def _make_crawler(proxies=()):
    settings = _make_settings(proxies=proxies)
    store = Store(
        db_path=settings.db_path,
        seed_url=settings.seed,
        host_mode=settings.host_mode,
        bus=None,
    )
    bus = Bus()
    return Crawler(settings, store, bus)


# ----- direct mode init -----

def test_crawler_direct_mode_when_no_proxies():
    c = _make_crawler()
    assert c._is_proxy_mode is False
    assert c.proxy_health is None
    assert c._all_proxy_ids == ()
    assert c._proxy_by_id == {}


def test_crawler_direct_mode_select_returns_worker_ctx():
    c = _make_crawler()
    # Populate the direct-mode worker context map manually.
    c._worker_ctxs = {0: "ctx0", 1: "ctx1", 2: "ctx2"}
    pid, ctx = c._select_proxy_and_ctx("any.example", worker_id=1)
    assert pid == DIRECT_PROXY_ID
    assert ctx == "ctx1"


# ----- proxy mode init -----

def test_crawler_proxy_mode_when_proxies_given():
    proxies = (
        ProxyConfig(scheme="http", host="1.1.1.1", port=80),
        ProxyConfig(scheme="socks5", host="2.2.2.2", port=1080),
    )
    c = _make_crawler(proxies=proxies)
    assert c._is_proxy_mode is True
    assert c.proxy_health is not None
    assert c._all_proxy_ids == (
        "http://1.1.1.1:80",
        "socks5://2.2.2.2:1080",
    )
    assert set(c._proxy_by_id.keys()) == set(c._all_proxy_ids)


def test_crawler_proxy_health_uses_settings_threshold():
    proxies = (ProxyConfig(scheme="http", host="1.1.1.1", port=80),)
    c = _make_crawler(proxies=proxies)
    assert c.proxy_health is not None
    assert c.proxy_health.banish_threshold == 3  # _make_settings sets this


def test_crawler_proxy_mode_select_returns_a_proxy_and_its_ctx():
    proxies = (
        ProxyConfig(scheme="http", host="1.1.1.1", port=80),
        ProxyConfig(scheme="http", host="2.2.2.2", port=80),
    )
    c = _make_crawler(proxies=proxies)
    # Populate the proxy-mode context map manually.
    c._proxy_ctxs = {
        "http://1.1.1.1:80": "ctx-A",
        "http://2.2.2.2:80": "ctx-B",
    }
    pid, ctx = c._select_proxy_and_ctx("any.example", worker_id=0)
    assert pid in {"http://1.1.1.1:80", "http://2.2.2.2:80"}
    assert ctx in {"ctx-A", "ctx-B"}


def test_crawler_proxy_mode_select_returns_none_when_all_banished():
    proxies = (
        ProxyConfig(scheme="http", host="1.1.1.1", port=80),
        ProxyConfig(scheme="http", host="2.2.2.2", port=80),
    )
    c = _make_crawler(proxies=proxies)
    c._proxy_ctxs = {p.id: f"ctx-{p.host}" for p in proxies}
    # Banish both proxies.
    assert c.proxy_health is not None
    for p in proxies:
        c.proxy_health.banish(p.id, reason="test")
    pid, ctx = c._select_proxy_and_ctx("any.example", worker_id=0)
    assert pid is None
    assert ctx is None


def test_crawler_proxy_mode_select_excludes_tried_proxies():
    """The exclude set lets the retry loop avoid re-picking a flaky proxy."""
    proxies = (
        ProxyConfig(scheme="http", host="a.example", port=80),
        ProxyConfig(scheme="http", host="b.example", port=80),
        ProxyConfig(scheme="http", host="c.example", port=80),
    )
    c = _make_crawler(proxies=proxies)
    c._proxy_ctxs = {p.id: f"ctx-{p.host}" for p in proxies}
    # First call: any of the three is fair game.
    pid1, _ = c._select_proxy_and_ctx("any.example", worker_id=0)
    # Second call: exclude the first one, must pick a different one.
    pid2, _ = c._select_proxy_and_ctx(
        "any.example", worker_id=0, exclude={pid1}
    )
    assert pid2 != pid1
    # Third call: exclude both, must pick the remaining one.
    pid3, _ = c._select_proxy_and_ctx(
        "any.example", worker_id=0, exclude={pid1, pid2}
    )
    assert pid3 not in {pid1, pid2}


def test_crawler_proxy_mode_select_returns_none_when_all_excluded():
    proxies = (
        ProxyConfig(scheme="http", host="a.example", port=80),
        ProxyConfig(scheme="http", host="b.example", port=80),
    )
    c = _make_crawler(proxies=proxies)
    c._proxy_ctxs = {p.id: f"ctx-{p.host}" for p in proxies}
    excluded = {p.id for p in proxies}
    pid, ctx = c._select_proxy_and_ctx(
        "any.example", worker_id=0, exclude=excluded
    )
    assert pid is None
    assert ctx is None


def test_crawler_proxy_mode_select_skips_banished():
    """Banished proxies are filtered out before throttle picks the soonest."""
    proxies = (
        ProxyConfig(scheme="http", host="dead.example", port=80),
        ProxyConfig(scheme="http", host="alive.example", port=80),
    )
    c = _make_crawler(proxies=proxies)
    c._proxy_ctxs = {p.id: f"ctx-{p.host}" for p in proxies}
    assert c.proxy_health is not None
    c.proxy_health.banish("http://dead.example:80", reason="test")
    for _ in range(5):
        pid, ctx = c._select_proxy_and_ctx("any.example", worker_id=0)
        assert pid == "http://alive.example:80"
        assert ctx == "ctx-alive.example"


# ----- _proxy_at_fault classification -----

@pytest.mark.parametrize(
    "status,had_exc,error,expected",
    [
        # Network-level failures: proxy's fault.
        (None, False, None, True),
        (None, True, "ConnectError", True),
        # Proxy-specific HTTP codes.
        (407, False, None, True),  # proxy auth
        (502, False, None, True),  # bad gateway
        (503, False, None, True),  # service unavailable
        (504, False, None, True),  # gateway timeout
        # Target-site error codes — proxy did its job.
        (200, False, None, False),
        (301, False, None, False),
        (404, False, None, False),
        (500, False, None, False),
        # Navigation timeout: target's fault.
        (None, False, "navigation: domcontentloaded timeout", True),  # status=None overrides
    ],
)
def test_proxy_at_fault_classification(status, had_exc, error, expected):
    assert Crawler._proxy_at_fault(status, had_exception=had_exc, error=error) is expected
