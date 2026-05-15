"""Dataclasses for proxy configuration and verification results.

Kept separate from sources.py and verify.py so both can import without circular
dependencies, and so tests can construct these without pulling network code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Optional

ProxyScheme = Literal["http", "https", "socks4", "socks5"]
VALID_SCHEMES: tuple[ProxyScheme, ...] = ("http", "https", "socks4", "socks5")


@dataclass(frozen=True)
class ProxyConfig:
    """A single proxy endpoint.

    ``scheme`` controls the proxying protocol, not the protocol of the target
    URL — an ``http`` proxy can still tunnel HTTPS via CONNECT.
    """

    scheme: ProxyScheme
    host: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = None

    def __post_init__(self) -> None:
        if self.scheme not in VALID_SCHEMES:
            raise ValueError(f"invalid scheme {self.scheme!r}; expected one of {VALID_SCHEMES}")
        if not self.host:
            raise ValueError("host must be non-empty")
        if not (1 <= self.port <= 65535):
            raise ValueError(f"port {self.port} out of range 1..65535")

    @property
    def url(self) -> str:
        """Render as a proxy URL string for httpx / Playwright consumption."""
        auth = ""
        if self.username:
            auth = self.username
            if self.password:
                auth += f":{self.password}"
            auth += "@"
        return f"{self.scheme}://{auth}{self.host}:{self.port}"

    @property
    def host_port(self) -> str:
        """`host:port` form for logging / use as a stable proxy identifier."""
        return f"{self.host}:{self.port}"

    @property
    def id(self) -> str:
        """Stable identifier used as a throttle key. Includes the scheme so
        two proxies on the same host/port over different schemes are distinct.
        """
        return f"{self.scheme}://{self.host}:{self.port}"


@dataclass
class VerifyResult:
    """Outcome of running one proxy through the verification pipeline.

    Stages are tried in order; on the first failure, ``ok`` stays False and
    ``failed_at`` records which stage failed. A fully-passed proxy has
    ``ok=True``, ``failed_at=None``, and populated ``latency_ms``,
    ``egress_ip``, ``https_ok``, ``canary_ok`` fields.
    """

    proxy: ProxyConfig
    ok: bool = False
    failed_at: Optional[str] = None  # "tcp_connect"|"http_request"|"identity_leak"|"https_cert"|"canary_tampered"|"latency"
    reason: Optional[str] = None  # human-readable error detail
    latency_ms: Optional[int] = None
    egress_ip: Optional[str] = None
    https_ok: bool = False
    canary_ok: bool = False
    tested_at: str = ""  # ISO 8601 timestamp at start of verification
    extra: dict = field(default_factory=dict)  # arbitrary per-stage diagnostics

    def as_json_record(self) -> dict:
        """Render as a plain dict for the proxies.json output file."""
        out: dict = {
            "url": self.proxy.url,
            "scheme": self.proxy.scheme,
            "host": self.proxy.host,
            "port": self.proxy.port,
            "ok": self.ok,
            "tested_at": self.tested_at,
        }
        if self.failed_at is not None:
            out["failed_at"] = self.failed_at
        if self.reason is not None:
            out["reason"] = self.reason
        if self.latency_ms is not None:
            out["latency_ms"] = self.latency_ms
        if self.egress_ip is not None:
            out["egress_ip"] = self.egress_ip
        if self.ok:
            out["https_ok"] = self.https_ok
            out["canary_ok"] = self.canary_ok
        if self.extra:
            out["extra"] = self.extra
        return out
