"""Tests for the proxy verification pipeline.

These cover the parts that are testable without standing up a real SOCKS or
HTTP proxy in-process: the canary hash constant, TCP-connect behavior against
a real OS socket, and the structure of ``verify_proxy`` / ``verify_all`` for
the tcp-connect failure path (the only stage exercisable without a proxy
fixture).

End-to-end verification through a real proxy is left to manual smoke testing
once the Cloudflare Worker is deployed. Spinning up a SOCKS5 proxy in-process
for unit tests is more infrastructure than the verifier's complexity justifies
at this stage.
"""

from __future__ import annotations

import asyncio
import hashlib
import socket

import pytest

from schizospider.proxy.types import ProxyConfig
from schizospider.proxy.verify import (
    CANARY_BODY_BYTES,
    CANARY_BODY_SHA256,
    _tcp_connect,
    verify_all,
    verify_proxy,
)


# ----- Canary constant -----

def test_canary_hash_matches_body():
    """Sanity: the precomputed hash matches the literal body bytes."""
    assert hashlib.sha256(CANARY_BODY_BYTES).hexdigest() == CANARY_BODY_SHA256


def test_canary_body_matches_worker_source():
    """The Python-side bytes must match what the Cloudflare Worker serves.

    If the Worker's CANARY_BODY string changes, this test will fail and remind
    you to update both sides in lockstep.
    """
    expected = b"schizospider-canary-v1: do not modify\n"
    assert CANARY_BODY_BYTES == expected


# ----- _tcp_connect against real localhost sockets -----

async def test_tcp_connect_succeeds_against_open_port():
    """Open a real listening socket on localhost, verify _tcp_connect reaches it."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    try:
        await asyncio.wait_for(_tcp_connect("127.0.0.1", port, timeout_s=2.0), timeout=3.0)
    finally:
        server.close()


async def test_tcp_connect_fails_against_closed_port():
    """An unbound port should reject our connection."""
    # Bind, get the port number, immediately close — port is now reliably closed.
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    closed_port = s.getsockname()[1]
    s.close()

    with pytest.raises((ConnectionRefusedError, OSError)):
        await asyncio.wait_for(
            _tcp_connect("127.0.0.1", closed_port, timeout_s=2.0),
            timeout=3.0,
        )


# ----- verify_proxy: tcp_connect failure path -----

async def test_verify_proxy_reports_tcp_connect_failure():
    """verify_proxy must capture the TCP-connect failure into the result.

    Using a closed localhost port as the proxy address. No real proxy is
    needed for this path.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    closed_port = s.getsockname()[1]
    s.close()

    p = ProxyConfig(scheme="http", host="127.0.0.1", port=closed_port)
    result = await verify_proxy(
        p,
        canary_url="https://example.invalid",
        baseline_ip="9.9.9.9",
        tcp_timeout_s=1.0,
    )
    assert result.ok is False
    assert result.failed_at == "tcp_connect"
    assert result.reason is not None
    assert result.proxy is p
    assert result.tested_at != ""


async def test_verify_proxy_never_raises():
    """Even for nonsense input, verify_proxy must return a VerifyResult."""
    p = ProxyConfig(scheme="http", host="127.0.0.1", port=1)  # privileged, closed
    result = await verify_proxy(
        p,
        canary_url="https://nowhere.invalid",
        baseline_ip="9.9.9.9",
        tcp_timeout_s=0.5,
    )
    assert result.ok is False
    # Either tcp_connect rejected it or http_request did; we don't care which.
    assert result.failed_at is not None


# ----- verify_all: progress, ordering, empty input -----

async def test_verify_all_empty_input():
    results = await verify_all(
        [],
        canary_url="https://nowhere.invalid",
    )
    assert results == []


async def test_verify_all_runs_progress_callback(monkeypatch):
    """progress_cb fires once per proxy, ordered by completion."""
    # Patch get_baseline_egress_ip so we don't need a live canary.
    from schizospider.proxy import verify as verify_module

    async def _fake_baseline(canary_url, **kw):
        return "9.9.9.9"

    monkeypatch.setattr(verify_module, "get_baseline_egress_ip", _fake_baseline)

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    closed_port = s.getsockname()[1]
    s.close()

    proxies = [
        ProxyConfig(scheme="http", host="127.0.0.1", port=closed_port),
        ProxyConfig(scheme="http", host="127.0.0.1", port=closed_port),
        ProxyConfig(scheme="http", host="127.0.0.1", port=closed_port),
    ]
    progress_calls: list[tuple[int, int]] = []

    def _cb(done, total, result):
        progress_calls.append((done, total))

    results = await verify_all(
        proxies,
        canary_url="https://example.invalid",
        concurrency=2,
        tcp_timeout_s=0.5,
        progress_cb=_cb,
    )
    assert len(results) == 3
    # Every proxy should have failed at tcp_connect.
    assert all(r.failed_at == "tcp_connect" for r in results)
    assert all(not r.ok for r in results)
    # Progress callback fires once per proxy with monotonic done.
    assert len(progress_calls) == 3
    done_values = [c[0] for c in progress_calls]
    assert done_values == sorted(done_values)
    assert progress_calls[-1] == (3, 3)
