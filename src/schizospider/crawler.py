from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Optional

from schizospider.config import Settings
from schizospider.events import Bus
from schizospider.fetcher import fetch, launch_browser, new_worker_context
from schizospider.store import (
    PageRow,
    Store,
    sha16,
)
from schizospider.proxy.health import ProxyHealth
from schizospider.throttle import DIRECT_PROXY_ID, HostThrottle
from schizospider.urls import host_of, same_site

log = logging.getLogger("schizospider.crawler")

# Hard ceiling per page so a single pathological URL can never stall a worker
# indefinitely. Per-step timeouts inside fetcher add up to ~70s worst case;
# this outer guard catches stuck Playwright RPC calls that ignore their own
# timeouts (e.g. evaluate() blocked on a hostile JS loop).
PAGE_HARD_TIMEOUT_S = 90


class Crawler:
    def __init__(self, settings: Settings, store: Store, bus: Bus):
        self.settings = settings
        self.store = store
        self.bus = bus
        self.stopping = asyncio.Event()
        self.paused = asyncio.Event()
        self.paused.set()  # initially "not paused" — set means proceed
        # Per-host adaptive pacing. politeness_ms is the floor; the throttler
        # raises the effective per-host delay up to max_pace_ms in response to
        # 429/503 or slow responses, and honors Retry-After.
        self.throttle = HostThrottle(
            min_delay_s=max(0.0, settings.politeness_ms / 1000.0),
            max_delay_s=max(
                settings.politeness_ms / 1000.0, settings.max_pace_ms / 1000.0
            ),
        )
        self._idle_workers = 0
        self._worker_count = 0
        # Rolling window of recent fetch times (ms) for p50/p95 in the TUI.
        self._fetch_times_ms: deque[int] = deque(maxlen=200)
        # Worker -> "url currently being fetched" so the TUI can show progress.
        self._worker_urls: dict[int, str] = {}
        self._worker_started_at: dict[int, float] = {}
        # Proxy mode state. When settings.proxies is non-empty, the crawler
        # builds one BrowserContext per proxy in run() and routes each fetch
        # through whichever proxy the throttler picks; in direct mode the
        # current "one ctx per worker" model is preserved unchanged.
        self._is_proxy_mode: bool = bool(settings.proxies)
        self._all_proxy_ids: tuple[str, ...] = tuple(
            p.id for p in settings.proxies
        )
        self._proxy_by_id: dict[str, object] = {p.id: p for p in settings.proxies}
        # Filled in by run():
        self._worker_ctxs: dict[int, object] = {}   # direct mode: worker_id -> ctx
        self._proxy_ctxs: dict[str, object] = {}    # proxy mode:  proxy_id -> ctx
        self.proxy_health: Optional[ProxyHealth] = (
            ProxyHealth(banish_threshold=settings.proxy_banish_threshold)
            if self._is_proxy_mode
            else None
        )

    # --- stats (for TUI) ---
    def fetch_percentile_ms(self, pct: float) -> Optional[int]:
        """Return p50/p95/etc of fetch durations (ms). None if not enough samples."""
        if len(self._fetch_times_ms) < 5:
            return None
        sorted_times = sorted(self._fetch_times_ms)
        idx = max(0, min(len(sorted_times) - 1, int(round(pct * (len(sorted_times) - 1)))))
        return sorted_times[idx]

    def active_workers_view(self) -> list[tuple[int, str, float]]:
        """Snapshot of (worker_id, url, seconds_elapsed) for active workers."""
        now = time.time()
        out = []
        for wid, url in list(self._worker_urls.items()):
            started = self._worker_started_at.get(wid, now)
            out.append((wid, url, now - started))
        return out

    # --- control ---
    def stop(self) -> None:
        self.stopping.set()
        self.paused.set()  # unblock any waiting workers so they can exit

    def pause(self) -> None:
        self.paused.clear()

    def resume(self) -> None:
        self.paused.set()

    @property
    def is_paused(self) -> bool:
        return not self.paused.is_set()

    # --- main loop ---
    async def run(self) -> None:
        await self.store.enqueue_seed()
        async with launch_browser(self.settings) as (_, browser):
            contexts_to_close: list = []
            try:
                if self._is_proxy_mode:
                    # One BrowserContext per proxy, shared across all workers.
                    # Playwright contexts handle concurrent pages fine, so N
                    # workers can issue fetches against M proxy-bound contexts
                    # at the same time.
                    for p in self.settings.proxies:
                        ctx = await new_worker_context(
                            browser, self.settings, proxy=p  # type: ignore[arg-type]
                        )
                        self._proxy_ctxs[p.id] = ctx
                        contexts_to_close.append(ctx)
                    self._worker_count = self.settings.concurrency
                    self.bus.publish(
                        "log",
                        f"proxy mode: {len(self._proxy_ctxs)} proxy contexts, "
                        f"{self._worker_count} workers, "
                        f"banish-threshold={self.settings.proxy_banish_threshold}",
                    )
                else:
                    # Direct mode: one BrowserContext per worker (preserves
                    # cookie-jar isolation between workers).
                    for i in range(self.settings.concurrency):
                        ctx = await new_worker_context(browser, self.settings)
                        self._worker_ctxs[i] = ctx
                        contexts_to_close.append(ctx)
                    self._worker_count = len(self._worker_ctxs)

                workers = [
                    asyncio.create_task(self._worker(i))
                    for i in range(self._worker_count)
                ]
                await asyncio.gather(*workers, return_exceptions=True)
            finally:
                for ctx in contexts_to_close:
                    try:
                        await ctx.close()
                    except Exception:
                        pass

    async def _worker(self, worker_id: int) -> None:
        log.debug("worker %d start", worker_id)
        while not self.stopping.is_set():
            await self.paused.wait()
            if self.stopping.is_set():
                break

            # Honor max-pages cap (counts done + error pages).
            if self.settings.max_pages > 0:
                done = await self.store.done_count()
                err = await self.store.error_count()
                if done + err >= self.settings.max_pages:
                    self.stop()
                    break

            row = await self.store.lease_next()
            if row is None:
                # No work right now. If everyone else is also idle AND queue
                # and in-flight are both empty, we're done — signal all workers
                # to exit, otherwise the worker that *doesn't* hit the predicate
                # itself will loop forever.
                self._idle_workers += 1
                try:
                    qsz = await self.store.queue_size()
                    ifsz = await self.store.in_flight_size()
                    if qsz == 0 and ifsz == 0 and self._idle_workers >= self._worker_count:
                        self.stopping.set()
                        break
                    await asyncio.sleep(0.25)
                    continue
                finally:
                    self._idle_workers -= 1

            await self._process(worker_id, row)
        log.debug("worker %d done", worker_id)

    def _select_proxy_and_ctx(
        self,
        host: str,
        worker_id: int,
        *,
        exclude: Optional[set[str]] = None,
    ) -> tuple[Optional[str], Optional[object]]:
        """Pick the (proxy_id, BrowserContext) for the next fetch.

        Direct mode: returns ``(DIRECT_PROXY_ID, self._worker_ctxs[worker_id])``
        always — every worker has its own dedicated ctx.

        Proxy mode: filters the proxy pool through ProxyHealth (drops banished
        proxies), then asks HostThrottle to pick the proxy whose
        ``(host, proxy)`` bucket is most-ready. ``exclude`` skips proxies
        already tried for the current URL on this attempt — used by the
        retry-on-failure loop in ``_process`` so we don't immediately pick
        the same flaky proxy twice. Returns ``(None, None)`` if no eligible
        proxy remains.
        """
        if not self._is_proxy_mode:
            return DIRECT_PROXY_ID, self._worker_ctxs[worker_id]
        assert self.proxy_health is not None
        available = self.proxy_health.available(self._all_proxy_ids)
        if exclude:
            available = [pid for pid in available if pid not in exclude]
        if not available:
            return None, None
        proxy_id = self.throttle.soonest_proxy_for(host, available)
        if proxy_id is None:
            return None, None
        return proxy_id, self._proxy_ctxs[proxy_id]

    @staticmethod
    def _proxy_at_fault(
        status: Optional[int], had_exception: bool, error: Optional[str]
    ) -> bool:
        """Heuristic: did the proxy fail us, or was this the target site?

        Network-level failures and proxy-specific HTTP statuses count against
        the proxy. Target-site error codes (404, 500) and target-site timeouts
        do not — the proxy did its job by passing the traffic through.
        """
        if had_exception:
            return True
        if status is None:
            return True
        if status in (407, 502, 503, 504):
            return True
        if error and "navigation:" in error.lower():
            # Playwright nav timeout / aborted — usually the target, not the
            # proxy. We don't penalize the proxy for this.
            return False
        return False

    async def _process(self, worker_id: int, row: PageRow) -> None:
        """Process one URL.

        Direct mode: try once, succeed or fail.

        Proxy mode: try up to ``proxy_max_attempts_per_url`` times with a
        different proxy each attempt. Retry only when the failure is the
        proxy's fault (network error or proxy-specific HTTP status). On a
        target-site failure (404, 500, navigation timeout) we don't retry —
        a different proxy won't change the target's behavior.
        """
        host = host_of(row.url_canonical)
        max_attempts = (
            self.settings.proxy_max_attempts_per_url if self._is_proxy_mode else 1
        )
        tried_proxies: set[str] = set()
        last_reason: Optional[str] = None
        self._worker_urls[worker_id] = row.url_canonical

        try:
            for attempt in range(1, max_attempts + 1):
                proxy_id, ctx = self._select_proxy_and_ctx(
                    host, worker_id, exclude=tried_proxies
                )
                if proxy_id is None or ctx is None:
                    # Two distinct cases collapse here:
                    #  - Proxy mode, ran out of un-tried alive proxies for
                    #    this URL: fail this URL but keep crawling.
                    #  - Proxy mode, every proxy banished globally:
                    #    fail this URL AND stop the whole crawl.
                    reason = (
                        f"exhausted alive proxies after {attempt-1} attempts"
                        + (f"; last: {last_reason}" if last_reason else "")
                    )
                    await self.store.fail(row.id, reason)
                    self.bus.publish(
                        "log", f"ERR {row.url_canonical}: {reason}"
                    )
                    if self.proxy_health is not None and not self.proxy_health.available(
                        self._all_proxy_ids
                    ):
                        self.bus.publish(
                            "log", "stopping: no live proxies remaining"
                        )
                        self.stop()
                    return
                tried_proxies.add(proxy_id)

                outcome = await self._attempt_fetch(
                    worker_id, ctx, proxy_id, host, row
                )
                if outcome["success"]:
                    return  # handled inside helper (store.complete + log)

                last_reason = outcome.get("reason")
                if not outcome.get("retry"):
                    # Target-site failure — don't burn other proxies on it.
                    await self.store.fail(row.id, last_reason or "unknown")
                    self.bus.publish(
                        "log",
                        f"ERR {row.url_canonical}: {last_reason}",
                    )
                    return
                # else: retry loop continues with a different proxy.

            # All attempts exhausted, last attempt was proxy-fault.
            reason = f"exhausted {max_attempts} proxy attempts; last: {last_reason}"
            await self.store.fail(row.id, reason)
            self.bus.publish("log", f"ERR {row.url_canonical}: {reason}")
        finally:
            self._worker_urls.pop(worker_id, None)
            self._worker_started_at.pop(worker_id, None)

    async def _attempt_fetch(
        self,
        worker_id: int,
        ctx,
        proxy_id: str,
        host: str,
        row: PageRow,
    ) -> dict:
        """Run one fetch attempt. Returns a dict:

            {"success": bool, "retry": bool, "reason": Optional[str]}

        On success, the result has already been written to the store and a
        GOT line logged — the caller just returns. On non-retryable failure
        (target-site issue), the caller is expected to log ERR and store.fail.
        On retryable failure (proxy fault), the caller picks another proxy
        and re-invokes us.
        """
        await self.throttle.wait_turn(host, proxy_id)
        start = time.time()
        self._worker_started_at[worker_id] = start

        try:
            result = await asyncio.wait_for(
                fetch(ctx, row.url_canonical, self.settings),
                timeout=PAGE_HARD_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            elapsed_ms = int((time.time() - start) * 1000)
            self.throttle.record(
                host, proxy_id=proxy_id, status=None, latency_ms=elapsed_ms
            )
            if self.proxy_health is not None:
                self.proxy_health.record_failure(
                    proxy_id, status=None,
                    reason=f"hard-timeout {PAGE_HARD_TIMEOUT_S}s",
                )
            self.bus.publish(
                "log",
                f"TMO {row.url_canonical} via {proxy_id} ({PAGE_HARD_TIMEOUT_S}s ceiling)",
            )
            return {
                "success": False, "retry": True,
                "reason": f"hard-timeout via {proxy_id}",
            }
        except Exception as e:
            elapsed_ms = int((time.time() - start) * 1000)
            self.throttle.record(
                host, proxy_id=proxy_id, status=None, latency_ms=elapsed_ms
            )
            if self.proxy_health is not None:
                self.proxy_health.record_failure(
                    proxy_id, status=None, reason=f"{type(e).__name__}: {e}",
                )
            self.bus.publish(
                "log", f"ERR {row.url_canonical} via {proxy_id}: {e}"
            )
            return {
                "success": False, "retry": True,
                "reason": f"exception via {proxy_id}: {type(e).__name__}: {e}",
            }

        elapsed_ms = int((time.time() - start) * 1000)
        self._fetch_times_ms.append(elapsed_ms)

        retry_after = None
        if result.headers:
            # Playwright lowercases response header names.
            retry_after = result.headers.get("retry-after")
        self.throttle.record(
            host, proxy_id=proxy_id,
            status=result.http_status, latency_ms=elapsed_ms,
            retry_after=retry_after,
        )

        if self.proxy_health is not None:
            if self._proxy_at_fault(
                result.http_status, had_exception=False, error=result.error
            ):
                self.proxy_health.record_failure(
                    proxy_id,
                    status=result.http_status, reason=result.error,
                )
                self.bus.publish(
                    "log",
                    f"PFAULT {row.url_canonical} via {proxy_id}: "
                    f"status={result.http_status} error={result.error}",
                )
                return {
                    "success": False, "retry": True,
                    "reason": f"proxy fault via {proxy_id}: status={result.http_status}",
                }
            else:
                self.proxy_health.record_success(
                    proxy_id, status=result.http_status
                )

        if result.error:
            # Target-site failure (proxy did its job). Don't retry — same
            # target will fail again through any other proxy.
            return {
                "success": False, "retry": False,
                "reason": f"{result.error} ({elapsed_ms}ms)",
            }

        # Success.
        screenshot_rel = await self._write_screenshot(row, result)
        html_rel = await self._write_html(row, result)
        await self.store.complete(
            row.id, result, screenshot_rel=screenshot_rel, html_rel=html_rel
        )

        on_domain = same_site(
            result.final_url or row.url_canonical,
            self.settings.seed, self.settings.host_mode,
        )
        if on_domain:
            await self.store.enqueue_many(
                result.outlinks, depth=row.depth + 1, src_id=row.id
            )
        else:
            await self.store.record_links_only(row.id, result.outlinks)

        throttle_note = ""
        if result.http_status in (429, 503):
            delay = self.throttle.delay_for(host, proxy_id=proxy_id)
            blocked = self.throttle.blocked_for(host, proxy_id=proxy_id)
            if blocked > 0:
                throttle_note = f" [throttle: bucket blocked {blocked:.0f}s]"
            else:
                throttle_note = f" [throttle: bucket delay={delay:.1f}s]"
        via = "" if proxy_id == DIRECT_PROXY_ID else f" via {proxy_id}"

        self.bus.publish(
            "log",
            f"GOT {row.url_canonical} -> {result.http_status} "
            f"({elapsed_ms}ms, {len(result.outlinks)} links){via}{throttle_note}",
        )
        return {"success": True, "retry": False, "reason": None}

    async def _write_screenshot(self, row: PageRow, result) -> Optional[str]:
        if not result.screenshot_bytes:
            return None
        try:
            name = f"{sha16(row.url_canonical)}.png"
            path = self.settings.screenshots_dir / name
            await asyncio.to_thread(path.write_bytes, result.screenshot_bytes)
            return f"screenshots/{name}"
        except Exception as e:
            log.debug("screenshot write failed: %s", e)
            return None

    async def _write_html(self, row: PageRow, result) -> Optional[str]:
        if not result.html:
            return None
        try:
            name = f"{sha16(row.url_canonical)}.html"
            path = self.settings.pages_dir / name
            await asyncio.to_thread(
                path.write_text, result.html, "utf-8", "replace"
            )
            return f"pages/{name}"
        except Exception as e:
            log.debug("html write failed: %s", e)
            return None
