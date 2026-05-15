"""Proxy list parsers.

Each parser is a pure function that takes input (HTML text, a file path,
list lines) and returns ``list[ProxyConfig]``. Network fetching is kept
separate so the parsers themselves are trivially testable from fixtures.

Adding a new source:
    - Write a ``parse_<name>(text: str) -> list[ProxyConfig]`` function.
    - Add a ``load_<name>(...)`` async wrapper if it needs network access.
    - Add tests with a fixture sample.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import re
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlsplit

from schizospider.proxy.types import VALID_SCHEMES, ProxyConfig, ProxyScheme

log = logging.getLogger("schizospider.proxy.sources")


# --- advanced.name/freeproxy ---

# advanced.name lightly obfuscates the IP and port by storing each cell's
# value as base64 in a data-attribute, with the protocol carried by the
# anchor tag's ?type=… query. The HTML for one row looks roughly like:
#
#   <tr>
#     <td>1</td>
#     <td data-ip="MTE5LjE0OC42Mi40Mg=="></td>
#     <td data-port="MjIxMjI="></td>
#     <td>
#       <a href="https://advanced.name/freeproxy?type=socks5" ...>SOCKS5</a>
#     </td>
#     ...
#   </tr>
#
# We pull (ip_b64, port_b64, scheme) per row via a single regex and decode.

_ADVANCED_NAME_ROW = re.compile(
    r'<td\s+data-ip="([^"]+)"></td>\s*'
    r'<td\s+data-port="([^"]+)"></td>\s*'
    r'<td>\s*'
    r'<a[^>]*\?type=(\w+)"',
    re.IGNORECASE | re.DOTALL,
)

ADVANCED_NAME_URL = "https://advanced.name/freeproxy"


def parse_advanced_name_html(html: str) -> list[ProxyConfig]:
    """Parse one page of advanced.name/freeproxy HTML.

    Rows whose base64 fails to decode, or whose scheme is unrecognized, are
    silently skipped (logged at debug). The parser tolerates whitespace
    variation and intermixed markup between rows.
    """
    out: list[ProxyConfig] = []
    for match in _ADVANCED_NAME_ROW.finditer(html):
        ip_b64, port_b64, scheme_raw = match.group(1), match.group(2), match.group(3).lower()
        if scheme_raw not in VALID_SCHEMES:
            log.debug("advanced.name: skipping row with unknown scheme %r", scheme_raw)
            continue
        try:
            ip = base64.b64decode(ip_b64, validate=False).decode("ascii").strip()
            port_str = base64.b64decode(port_b64, validate=False).decode("ascii").strip()
        except (binascii.Error, UnicodeDecodeError) as e:
            log.debug("advanced.name: base64 decode failed: %s", e)
            continue
        try:
            port = int(port_str)
        except ValueError:
            log.debug("advanced.name: port %r not an integer", port_str)
            continue
        try:
            out.append(ProxyConfig(scheme=scheme_raw, host=ip, port=port))  # type: ignore[arg-type]
        except ValueError as e:
            log.debug("advanced.name: rejected row (%s)", e)
            continue
    return out


async def load_advanced_name(
    *,
    max_pages: int = 5,
    page_delay_s: float = 1.5,
    user_agent: str = "Mozilla/5.0 (compatible; schizospider/0.1 proxy-verifier)",
    fetch: Optional[callable] = None,
) -> list[ProxyConfig]:
    """Fetch and parse advanced.name/freeproxy across ``max_pages`` pages.

    Polite by default: sleeps ``page_delay_s`` between page fetches. The
    optional ``fetch(url) -> str`` injection point lets tests stub out
    network access.
    """
    if fetch is None:
        fetch = _httpx_fetch_text  # type: ignore[assignment]

    all_proxies: list[ProxyConfig] = []
    seen: set[str] = set()  # dedupe by id across pages
    for page in range(1, max_pages + 1):
        url = ADVANCED_NAME_URL if page == 1 else f"{ADVANCED_NAME_URL}/?page={page}"
        try:
            html = await fetch(url, user_agent=user_agent)
        except Exception as e:  # noqa: BLE001 - parser is intentionally permissive
            log.warning("advanced.name: page %d fetch failed: %s", page, e)
            break
        parsed = parse_advanced_name_html(html)
        log.info("advanced.name: page %d parsed %d proxies", page, len(parsed))
        new_count = 0
        for p in parsed:
            if p.id not in seen:
                seen.add(p.id)
                all_proxies.append(p)
                new_count += 1
        if new_count == 0:
            # No new entries on this page — pagination likely exhausted.
            log.info("advanced.name: page %d had 0 new entries; stopping", page)
            break
        if page < max_pages:
            await asyncio.sleep(page_delay_s)
    return all_proxies


async def _httpx_fetch_text(url: str, *, user_agent: str) -> str:
    """Default fetcher used by ``load_advanced_name``. Imports httpx lazily
    so that pure-parser tests don't need httpx installed."""
    import httpx  # local import

    async with httpx.AsyncClient(
        timeout=30.0,
        headers={"user-agent": user_agent},
        follow_redirects=True,
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.text


# --- plain text file ---

_TEXT_LINE_SCHEMED = re.compile(
    r"^\s*(http|https|socks4|socks5)://"   # scheme
    r"(?:([^:@/\s]+)(?::([^@/\s]*))?@)?"   # optional user[:pass]@
    r"([^:/\s]+):(\d+)\s*$",                # host:port
    re.IGNORECASE,
)

_TEXT_LINE_BARE = re.compile(
    r"^\s*([^:/\s]+):(\d+)\s*$",  # bare host:port, scheme inferred
)


def parse_text_lines(
    lines: Iterable[str],
    *,
    default_scheme: ProxyScheme = "http",
) -> list[ProxyConfig]:
    """Parse a free-form text list of proxies.

    Accepts:
        * ``scheme://[user[:pass]@]host:port`` (one per line)
        * Bare ``host:port`` lines, which take ``default_scheme``.

    Blank lines and lines starting with ``#`` are comments. Malformed lines
    are skipped silently (logged at debug).
    """
    out: list[ProxyConfig] = []
    seen: set[str] = set()
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        scheme: ProxyScheme
        host: str
        port: int
        user: Optional[str] = None
        password: Optional[str] = None
        m = _TEXT_LINE_SCHEMED.match(line)
        if m:
            scheme = m.group(1).lower()  # type: ignore[assignment]
            user = m.group(2)
            password = m.group(3) if m.group(3) is not None else None
            host = m.group(4)
            port = int(m.group(5))
        else:
            m2 = _TEXT_LINE_BARE.match(line)
            if not m2:
                log.debug("text source: unparseable line %r", line)
                continue
            scheme = default_scheme
            host = m2.group(1)
            port = int(m2.group(2))
        try:
            cfg = ProxyConfig(
                scheme=scheme, host=host, port=port,
                username=user, password=password,
            )
        except ValueError as e:
            log.debug("text source: rejected %r (%s)", line, e)
            continue
        if cfg.id in seen:
            continue
        seen.add(cfg.id)
        out.append(cfg)
    return out


def parse_text_file(path: Path | str, *, default_scheme: ProxyScheme = "http") -> list[ProxyConfig]:
    """Read a text file (UTF-8) and parse via :func:`parse_text_lines`."""
    p = Path(path)
    with p.open("r", encoding="utf-8", errors="replace") as f:
        return parse_text_lines(f, default_scheme=default_scheme)


# --- URL parsing for round-trip / CLI input ---

def load_shortlist(path: Path | str) -> list[ProxyConfig]:
    """Load proxies from a ``--verify-proxies`` JSON output file.

    Only entries with ``ok: true`` are returned, in the order they appear in
    the file. Raises ``FileNotFoundError`` if the path doesn't exist;
    ``ValueError`` on malformed JSON or schema; entries with bad scheme/host/
    port are silently dropped (logged at debug).
    """
    import json

    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"shortlist not found: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"shortlist {p} is not valid JSON: {e}") from e
    entries = data.get("proxies")
    if not isinstance(entries, list):
        raise ValueError(
            f"shortlist {p} missing 'proxies' array (got {type(entries).__name__})"
        )
    out: list[ProxyConfig] = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("ok"):
            continue
        try:
            cfg = ProxyConfig(
                scheme=entry["scheme"],
                host=entry["host"],
                port=int(entry["port"]),
                username=entry.get("username"),
                password=entry.get("password"),
            )
        except (KeyError, TypeError, ValueError) as e:
            log.debug("shortlist: skipping malformed entry %r (%s)", entry, e)
            continue
        out.append(cfg)
    return out


def parse_proxy_url(url: str) -> ProxyConfig:
    """Parse a single ``scheme://host:port`` URL into a ProxyConfig.

    Raises ``ValueError`` on malformed input (no fallback). Used by the CLI
    for ``--proxy URL`` style flags.
    """
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in VALID_SCHEMES:
        raise ValueError(f"unsupported proxy scheme {scheme!r}; expected one of {VALID_SCHEMES}")
    if not parts.hostname:
        raise ValueError(f"no host in proxy URL {url!r}")
    if parts.port is None:
        raise ValueError(f"no port in proxy URL {url!r}")
    return ProxyConfig(
        scheme=scheme,  # type: ignore[arg-type]
        host=parts.hostname,
        port=parts.port,
        username=parts.username,
        password=parts.password,
    )
