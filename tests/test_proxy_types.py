"""Tests for ProxyConfig and VerifyResult dataclasses."""

from __future__ import annotations

import pytest

from schizospider.proxy.types import ProxyConfig, VerifyResult


# ----- ProxyConfig validation -----

def test_proxy_config_basic():
    p = ProxyConfig(scheme="socks5", host="1.2.3.4", port=1080)
    assert p.scheme == "socks5"
    assert p.host == "1.2.3.4"
    assert p.port == 1080
    assert p.username is None
    assert p.password is None


def test_proxy_config_rejects_bad_scheme():
    with pytest.raises(ValueError):
        ProxyConfig(scheme="ftp", host="1.2.3.4", port=21)  # type: ignore[arg-type]


def test_proxy_config_rejects_empty_host():
    with pytest.raises(ValueError):
        ProxyConfig(scheme="http", host="", port=80)


@pytest.mark.parametrize("port", [0, -1, 65536, 99999])
def test_proxy_config_rejects_out_of_range_port(port):
    with pytest.raises(ValueError):
        ProxyConfig(scheme="http", host="example.com", port=port)


def test_proxy_config_url_no_auth():
    p = ProxyConfig(scheme="http", host="1.2.3.4", port=8080)
    assert p.url == "http://1.2.3.4:8080"


def test_proxy_config_url_with_user_only():
    p = ProxyConfig(scheme="socks5", host="h", port=1080, username="u")
    assert p.url == "socks5://u@h:1080"


def test_proxy_config_url_with_user_and_password():
    p = ProxyConfig(scheme="socks5", host="h", port=1080, username="u", password="p")
    assert p.url == "socks5://u:p@h:1080"


def test_proxy_config_id_distinguishes_scheme():
    a = ProxyConfig(scheme="http", host="h", port=80)
    b = ProxyConfig(scheme="https", host="h", port=80)
    assert a.id != b.id


def test_proxy_config_host_port_property():
    p = ProxyConfig(scheme="http", host="example.com", port=3128)
    assert p.host_port == "example.com:3128"


def test_proxy_config_is_hashable_and_frozen():
    # frozen dataclass should be hashable and immutable
    p = ProxyConfig(scheme="http", host="h", port=80)
    s = {p}
    assert p in s
    with pytest.raises(Exception):  # FrozenInstanceError, AttributeError, etc.
        p.host = "other"  # type: ignore[misc]


# ----- VerifyResult JSON shape -----

def test_verify_result_default_ok_false():
    r = VerifyResult(proxy=ProxyConfig(scheme="http", host="h", port=80))
    assert r.ok is False
    assert r.failed_at is None
    assert r.latency_ms is None
    assert r.https_ok is False
    assert r.canary_ok is False


def test_verify_result_as_json_failed():
    r = VerifyResult(
        proxy=ProxyConfig(scheme="http", host="h", port=80),
        ok=False,
        failed_at="tcp_connect",
        reason="ConnectionRefusedError",
        tested_at="2026-05-15T18:00:00+00:00",
    )
    j = r.as_json_record()
    assert j["url"] == "http://h:80"
    assert j["scheme"] == "http"
    assert j["host"] == "h"
    assert j["port"] == 80
    assert j["ok"] is False
    assert j["failed_at"] == "tcp_connect"
    assert j["reason"] == "ConnectionRefusedError"
    # https_ok / canary_ok only present for ok results
    assert "https_ok" not in j
    assert "canary_ok" not in j


def test_verify_result_as_json_passed():
    r = VerifyResult(
        proxy=ProxyConfig(scheme="socks5", host="h", port=1080),
        ok=True,
        latency_ms=412,
        egress_ip="1.2.3.4",
        https_ok=True,
        canary_ok=True,
        tested_at="2026-05-15T18:00:00+00:00",
    )
    j = r.as_json_record()
    assert j["ok"] is True
    assert j["latency_ms"] == 412
    assert j["egress_ip"] == "1.2.3.4"
    assert j["https_ok"] is True
    assert j["canary_ok"] is True
    assert "failed_at" not in j


def test_verify_result_extra_passthrough():
    r = VerifyResult(
        proxy=ProxyConfig(scheme="http", host="h", port=80),
        ok=False,
        failed_at="canary_tampered",
        extra={"received_body_prefix": "<html>..."},
    )
    j = r.as_json_record()
    assert j["extra"]["received_body_prefix"].startswith("<html>")
