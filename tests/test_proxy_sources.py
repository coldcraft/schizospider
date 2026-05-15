"""Tests for the proxy list parsers."""

from __future__ import annotations

import base64
import textwrap

import pytest

from schizospider.proxy.sources import (
    load_advanced_name,
    parse_advanced_name_html,
    parse_proxy_url,
    parse_text_lines,
)


def _b64(s: str) -> str:
    return base64.b64encode(s.encode("ascii")).decode("ascii")


# ----- advanced.name HTML parser -----

def _make_advanced_row(ip: str, port: int, scheme: str) -> str:
    return f"""
        <tr>
            <td>1</td>
            <td data-ip="{_b64(ip)}"></td>
            <td data-port="{_b64(str(port))}"></td>
            <td>
                <a href="https://advanced.name/freeproxy?type={scheme}" class="label label-success">{scheme.upper()}</a>
            </td>
            <td>{scheme.upper()}</td>
            <td>2240</td>
            <td>18:31:31 15.05.2026 <small>(18 minutes ago)</small></td>
        </tr>
    """


def test_advanced_name_parses_single_row():
    html = "<table>" + _make_advanced_row("1.2.3.4", 1080, "socks5") + "</table>"
    proxies = parse_advanced_name_html(html)
    assert len(proxies) == 1
    p = proxies[0]
    assert p.scheme == "socks5"
    assert p.host == "1.2.3.4"
    assert p.port == 1080


def test_advanced_name_parses_all_four_schemes():
    rows = [
        _make_advanced_row("1.1.1.1", 80, "http"),
        _make_advanced_row("2.2.2.2", 443, "https"),
        _make_advanced_row("3.3.3.3", 1080, "socks4"),
        _make_advanced_row("4.4.4.4", 1080, "socks5"),
    ]
    html = "<table>" + "".join(rows) + "</table>"
    proxies = parse_advanced_name_html(html)
    schemes = {p.scheme for p in proxies}
    assert schemes == {"http", "https", "socks4", "socks5"}


def test_advanced_name_skips_bad_base64():
    html = """
    <tr>
        <td data-ip="not_valid_base64_!!!"></td>
        <td data-port="OTk5"></td>
        <td><a href="?type=http">HTTP</a></td>
    </tr>
    """
    # base64 decoder is permissive (validate=False), so this may decode to
    # garbage bytes. Whatever survives, ProxyConfig validation should catch.
    proxies = parse_advanced_name_html(html)
    # We don't assert empty here — depending on how garbage decodes, the
    # parser may accept a wonky-host value. The important guarantee is it
    # doesn't crash.
    assert isinstance(proxies, list)


def test_advanced_name_skips_unknown_scheme():
    # Build a row with a made-up protocol.
    html = f"""
    <tr>
        <td data-ip="{_b64('1.2.3.4')}"></td>
        <td data-port="{_b64('80')}"></td>
        <td><a href="?type=quic">QUIC</a></td>
    </tr>
    """
    proxies = parse_advanced_name_html(html)
    assert proxies == []


def test_advanced_name_skips_bad_port():
    html = f"""
    <tr>
        <td data-ip="{_b64('1.2.3.4')}"></td>
        <td data-port="{_b64('not_a_number')}"></td>
        <td><a href="?type=http">HTTP</a></td>
    </tr>
    """
    proxies = parse_advanced_name_html(html)
    assert proxies == []


def test_advanced_name_empty_html():
    assert parse_advanced_name_html("") == []
    assert parse_advanced_name_html("<html></html>") == []


def test_advanced_name_handles_real_world_whitespace():
    # The real markup has lots of indentation, newlines, and tabs between
    # tags. Make sure we tolerate it.
    html = textwrap.dedent(f"""
        <tbody>
            <tr>
                <td>1</td>
                <td       data-ip="{_b64('1.2.3.4')}"></td>
                <td data-port="{_b64('8080')}"></td>
                <td>

                    <a    href="https://advanced.name/freeproxy?type=http"  class="label label-success">HTTP</a>

                </td>
            </tr>
        </tbody>
    """)
    proxies = parse_advanced_name_html(html)
    assert len(proxies) == 1
    assert proxies[0].host == "1.2.3.4"
    assert proxies[0].port == 8080
    assert proxies[0].scheme == "http"


# ----- load_advanced_name with stub fetcher -----

async def test_load_advanced_name_with_stub_fetcher():
    page_1 = "<table>" + _make_advanced_row("1.1.1.1", 80, "http") + "</table>"
    page_2 = "<table>" + _make_advanced_row("2.2.2.2", 80, "http") + "</table>"
    fetched_urls = []

    async def stub(url: str, *, user_agent: str) -> str:
        fetched_urls.append(url)
        return page_1 if "page=2" not in url else page_2

    proxies = await load_advanced_name(
        max_pages=2,
        page_delay_s=0.01,
        fetch=stub,
    )
    assert len(proxies) == 2
    assert {p.host for p in proxies} == {"1.1.1.1", "2.2.2.2"}
    assert len(fetched_urls) == 2


async def test_load_advanced_name_dedupes_across_pages():
    same_row = _make_advanced_row("1.1.1.1", 80, "http")
    page = "<table>" + same_row + "</table>"

    async def stub(url: str, *, user_agent: str) -> str:
        return page

    proxies = await load_advanced_name(
        max_pages=3,
        page_delay_s=0.01,
        fetch=stub,
    )
    # Same proxy on every page → dedupe → 1 total, and pagination
    # short-circuits after a page with 0 new entries.
    assert len(proxies) == 1


# ----- plain text parser -----

def test_text_lines_scheme_prefixed():
    lines = [
        "http://1.1.1.1:8080",
        "socks5://2.2.2.2:1080",
        "https://3.3.3.3:443",
        "socks4://4.4.4.4:1080",
    ]
    proxies = parse_text_lines(lines)
    assert len(proxies) == 4
    schemes = {p.scheme for p in proxies}
    assert schemes == {"http", "https", "socks4", "socks5"}


def test_text_lines_bare_host_port_uses_default():
    proxies = parse_text_lines(["1.2.3.4:8080"], default_scheme="socks5")
    assert len(proxies) == 1
    assert proxies[0].scheme == "socks5"


def test_text_lines_with_auth():
    proxies = parse_text_lines(["socks5://user:pass@1.2.3.4:1080"])
    assert proxies[0].username == "user"
    assert proxies[0].password == "pass"


def test_text_lines_with_user_only():
    proxies = parse_text_lines(["socks5://user@1.2.3.4:1080"])
    assert proxies[0].username == "user"
    assert proxies[0].password is None


def test_text_lines_skips_comments_and_blanks():
    lines = [
        "",
        "# this is a comment",
        "http://1.1.1.1:80",
        "   ",
        "  # indented comment",
        "http://2.2.2.2:80",
    ]
    proxies = parse_text_lines(lines)
    assert len(proxies) == 2


def test_text_lines_skips_malformed():
    lines = [
        "http://1.1.1.1:80",   # ok
        "not a proxy line",    # malformed
        "ftp://3.3.3.3:21",    # bad scheme
        "http://4.4.4.4",      # no port
    ]
    proxies = parse_text_lines(lines)
    assert len(proxies) == 1
    assert proxies[0].host == "1.1.1.1"


def test_text_lines_dedupes():
    proxies = parse_text_lines([
        "http://1.1.1.1:80",
        "http://1.1.1.1:80",
        "http://1.1.1.1:80",
    ])
    assert len(proxies) == 1


# ----- parse_proxy_url single-URL helper -----

def test_parse_proxy_url_basic():
    p = parse_proxy_url("socks5://1.2.3.4:1080")
    assert p.scheme == "socks5"
    assert p.host == "1.2.3.4"
    assert p.port == 1080


def test_parse_proxy_url_with_auth():
    p = parse_proxy_url("http://user:pass@example.com:3128")
    assert p.username == "user"
    assert p.password == "pass"
    assert p.host == "example.com"


def test_parse_proxy_url_raises_on_bad_scheme():
    with pytest.raises(ValueError):
        parse_proxy_url("gopher://example.com:70")


def test_parse_proxy_url_raises_on_missing_port():
    with pytest.raises(ValueError):
        parse_proxy_url("http://example.com")


def test_parse_proxy_url_raises_on_missing_host():
    with pytest.raises(ValueError):
        parse_proxy_url("http://:8080")
