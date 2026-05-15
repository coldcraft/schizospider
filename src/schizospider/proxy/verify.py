"""Async proxy verification pipeline.

For each ``ProxyConfig``, runs a series of checks in increasing cost order and
short-circuits on the first failure:

    1. TCP connect                    — is the port reachable at all?
    2. HTTP request through proxy     — does it pass traffic?
    3. Identity check                 — does the proxy actually use a different
                                        egress IP than ours? (filters transparent
                                        proxies that leak your real IP)
    4. HTTPS via proxy                — does TLS work end-to-end with cert
                                        validation? (filters re-encrypting MITM)
    5. Canary hash match              — does the canary response body match the
                                        expected bytes? (filters content-modifying
                                        proxies)
    6. Latency cap                    — is the round-trip fast enough to use?

Stages 2–5 share a single HTTP request each — we hit /ip over HTTPS to cover
both identity and HTTPS-cert at once, then /canary over HTTPS for the hash
check. So the network cost per proxy is ~2 HTTPS round-trips, not 5.

The control endpoint is your deployed Cloudflare Worker. See
``schizospider/proxy/control/README.md`` for deployment instructions.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import socket
import time
from datetime import datetime, timezone
from typing import Optional

from schizospider.proxy.types import ProxyConfig, VerifyResult

log = logging.getLogger("schizospider.proxy.verify")

# Hash of the canary body served by the Worker. Must stay in sync with
# CANARY_BODY in src/schizospider/proxy/control/index.js.
CANARY_BODY_BYTES = b"schizospider-canary-v1: do not modify\n"
CANARY_BODY_SHA256 = hashlib.sha256(CANARY_BODY_BYTES).hexdigest()


async def get_baseline_egress_ip(canary_url: str, *, timeout_s: float = 10.0) -> str:
    """Hit ``<canary_url>/ip`` directly (no proxy) to learn our own egress IP.

    Used as the baseline for the identity-leak check. Raises on failure;
    callers should treat that as fatal (we can't verify without a baseline).
    """
    import httpx  # local import; only required when verify is actually run

    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.get(f"{canary_url.rstrip('/')}/ip")
        resp.raise_for_status()
        ip = resp.text.strip()
        if not ip:
            raise RuntimeError(f"baseline /ip endpoint returned empty body")
        return ip


async def verify_proxy(
    proxy: ProxyConfig,
    *,
    canary_url: str,
    baseline_ip: str,
    tcp_timeout_s: float = 3.0,
    http_timeout_s: float = 15.0,
    max_latency_ms: int = 10_000,
) -> VerifyResult:
    """Run the full pipeline against one proxy. Never raises; failures are
    captured in the returned ``VerifyResult``.
    """
    result = VerifyResult(
        proxy=proxy,
        tested_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    canary_base = canary_url.rstrip("/")

    # --- Stage 1: TCP connect ---
    try:
        await _tcp_connect(proxy.host, proxy.port, timeout_s=tcp_timeout_s)
    except Exception as e:
        result.failed_at = "tcp_connect"
        result.reason = f"{type(e).__name__}: {e}"
        return result

    # --- Stages 2–5: single HTTPS round-trip to /ip, then to /canary ---
    try:
        import httpx  # local import
    except ImportError as e:  # pragma: no cover - documented dep
        result.failed_at = "http_request"
        result.reason = f"httpx not installed: {e}"
        return result

    # Build an httpx AsyncClient with the proxy attached. httpx supports
    # http://, https://, socks4://, socks5:// proxies natively (with socksio).
    proxy_url = proxy.url

    start = time.monotonic()
    try:
        async with httpx.AsyncClient(
            proxy=proxy_url,
            timeout=http_timeout_s,
            verify=True,  # full cert validation
            follow_redirects=False,
            trust_env=False,
        ) as client:
            # Stage 2 + 3: HTTPS /ip.
            try:
                ip_resp = await client.get(f"{canary_base}/ip")
            except httpx.HTTPError as e:
                result.failed_at = "http_request"
                result.reason = f"{type(e).__name__}: {e}"
                return result

            if ip_resp.status_code != 200:
                result.failed_at = "http_request"
                result.reason = f"/ip returned HTTP {ip_resp.status_code}"
                return result

            egress = ip_resp.text.strip()
            result.egress_ip = egress
            if not egress:
                result.failed_at = "http_request"
                result.reason = "/ip endpoint returned empty body"
                return result

            # An /ip response that exactly equals our baseline IP means the
            # proxy is transparent (passes our real IP through).
            if egress == baseline_ip:
                result.failed_at = "identity_leak"
                result.reason = f"egress IP equals baseline ({egress})"
                return result

            # If we got here over HTTPS with verify=True, the cert chain is fine.
            result.https_ok = True

            # Stage 5: canary hash.
            try:
                canary_resp = await client.get(f"{canary_base}/canary")
            except httpx.HTTPError as e:
                result.failed_at = "http_request"
                result.reason = f"canary fetch: {type(e).__name__}: {e}"
                return result
            if canary_resp.status_code != 200:
                result.failed_at = "http_request"
                result.reason = f"/canary returned HTTP {canary_resp.status_code}"
                return result
            body = canary_resp.content
            got_sha = hashlib.sha256(body).hexdigest()
            if got_sha != CANARY_BODY_SHA256:
                result.failed_at = "canary_tampered"
                result.reason = (
                    f"canary body sha256 mismatch: got {got_sha[:12]}…, "
                    f"expected {CANARY_BODY_SHA256[:12]}… "
                    f"(received {len(body)} bytes)"
                )
                result.extra["received_body_prefix"] = body[:200].decode(
                    "utf-8", errors="replace"
                )
                return result
            result.canary_ok = True

    except Exception as e:  # noqa: BLE001 - we don't want partial state escaping
        result.failed_at = result.failed_at or "http_request"
        result.reason = result.reason or f"{type(e).__name__}: {e}"
        return result

    # --- Stage 6: latency cap ---
    latency_ms = int((time.monotonic() - start) * 1000)
    result.latency_ms = latency_ms
    if latency_ms > max_latency_ms:
        result.failed_at = "latency"
        result.reason = f"round-trip {latency_ms}ms exceeds cap {max_latency_ms}ms"
        return result

    result.ok = True
    return result


async def _tcp_connect(host: str, port: int, *, timeout_s: float) -> None:
    """Open and immediately close a TCP connection. Raises on failure."""
    loop = asyncio.get_event_loop()
    # socket.gethostbyname can block; do the connect in the thread pool to
    # honor the timeout cleanly.
    def _do_connect() -> None:
        s = socket.create_connection((host, port), timeout=timeout_s)
        try:
            s.close()
        except OSError:
            pass

    await asyncio.wait_for(loop.run_in_executor(None, _do_connect), timeout=timeout_s + 1.0)


async def verify_all(
    proxies: list[ProxyConfig],
    *,
    canary_url: str,
    concurrency: int = 20,
    tcp_timeout_s: float = 3.0,
    http_timeout_s: float = 15.0,
    max_latency_ms: int = 10_000,
    progress_cb: Optional[callable] = None,
) -> list[VerifyResult]:
    """Verify a list of proxies in parallel with bounded concurrency.

    ``progress_cb(done, total, result)`` is called after each proxy finishes
    so callers can render a progress indicator.
    """
    if not proxies:
        return []

    baseline_ip = await get_baseline_egress_ip(canary_url)
    log.info("verify: baseline egress IP is %s", baseline_ip)

    sem = asyncio.Semaphore(concurrency)
    results: list[Optional[VerifyResult]] = [None] * len(proxies)
    done_count = 0
    lock = asyncio.Lock()

    async def _one(idx: int, proxy: ProxyConfig) -> None:
        nonlocal done_count
        async with sem:
            r = await verify_proxy(
                proxy,
                canary_url=canary_url,
                baseline_ip=baseline_ip,
                tcp_timeout_s=tcp_timeout_s,
                http_timeout_s=http_timeout_s,
                max_latency_ms=max_latency_ms,
            )
        results[idx] = r
        async with lock:
            done_count += 1
            local_done = done_count
        if progress_cb is not None:
            try:
                progress_cb(local_done, len(proxies), r)
            except Exception:  # noqa: BLE001 - progress is best-effort
                log.debug("progress_cb raised", exc_info=True)

    await asyncio.gather(*(_one(i, p) for i, p in enumerate(proxies)))
    # All slots populated by gather() completion.
    return [r for r in results if r is not None]
