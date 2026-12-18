# schizospider

[![tests](https://github.com/coldcraft/schizospider/actions/workflows/test.yml/badge.svg)](https://github.com/coldcraft/schizospider/actions/workflows/test.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

> Interactive crawler for weird/artsy websites. Spiders every page on the seed domain, follows off-domain links exactly one hop, screenshots every URL, and produces a self-contained HTML report with a screenshot grid, force-directed link graph, per-page detail views, and search/filter.

Built for exploring sites like [wwwwwwwww.jodi.org](https://wwwwwwwww.jodi.org/) — frameset-heavy, JavaScript-laden, intentionally-broken net.art. Polite enough for ordinary sites too.

![Grid view of the report](docs/screenshots/report-grid.png)

## What it does

- **Full-page screenshots** of every URL it reaches (PNG, captured by headless Chromium via Playwright).
- **Captures the raw DOM** of each page so you can pop it open after the fact.
- **Spiders the whole seed site**, with **registrable-domain** matching so `wwwwwwwww.jodi.org` and `oss.jodi.org` are treated as one site.
- **Follows off-domain links one hop** — if jodi links to cnn.com, you get cnn.com's homepage but not the rest of CNN.
- **Live TUI** (Textual) shows the queue growing, per-worker activity, p50/p95 fetch times, and lets you click into any captured page mid-crawl.
- **HTML report** is a single folder you can zip and share. Open `report.html` in any browser.
- **Resumable**. Re-invoke with the same `--run-id` after a crash or `Ctrl-C` and it picks up where it stopped.
- **Reasonable against hostile pages**: dismisses JavaScript dialogs, closes popups, blocks media files, caps every page at 90 seconds, retries on transient failures, walks every frame in framesets.

## Install

```bash
pip install -e .
playwright install chromium
```

Python 3.11+. Developed on Windows 11; Linux and macOS should work (Playwright supports them) but aren't routinely tested.

## Quick start

```bash
# Default: live TUI, watch it crawl in real time
schizospider --seed https://wwwwwwwww.jodi.org/

# Bounded run — handy for trying a new site
schizospider --seed https://sitcomtheory.org/ --max-pages 200

# Headless run with rolling log
schizospider --seed https://example.com/ --no-tui

# Resume a previous run after Ctrl-C or a crash
schizospider --seed https://example.com/ --run-id my-run

# Rebuild only the HTML report from an existing run's database
schizospider --report-only my-run
```

Output goes to `out/<run-id>/`. Open `out/<run-id>/report.html` in a browser when you're done — no dev server required.

## The live TUI

While the crawler runs, the Textual TUI shows you exactly what's happening — counters, per-worker activity, p50/p95 fetch times, a clickable URL list with a detail panel, and the log tail.

![TUI explorer](docs/screenshots/tui.png)

Hit `r` mid-run to build the HTML report from whatever you've collected so far. Hit `q` to quit cleanly — the crawler stops, the report builds one last time, and the process exits.

## The HTML report

Grid view (thumbnails, searchable, filterable by domain / status / depth):

![Grid view](docs/screenshots/report-grid.png)

Graph view (force-directed; on-domain mint, off-domain orange, errored red, uncrawled grey):

![Graph view](docs/screenshots/report-graph.png)

Per-page detail (screenshot, captured DOM via sandboxed iframe, inbound/outbound links, headers):

![Detail view](docs/screenshots/report-detail.png)

## TUI keybindings

| key | action |
|-----|--------|
| `q` | quit (drains the queue cleanly, builds the report) |
| `r` | build/refresh the HTML report mid-crawl |
| `p` | pause / resume crawling |
| `/` | open the filter input |
| `↑` `↓` | navigate the URL list; selection drives the detail panel |
| `esc` | cancel filter input |

## CLI flags

| flag | default | description |
|------|---------|-------------|
| `--seed URL` | (required) | seed URL to start from |
| `--run-id NAME` | auto | run identifier; output goes to `out/<run-id>/` |
| `--out DIR` | `out` | output root directory |
| `--concurrency N` | `4` | concurrent workers (each is its own browser context) |
| `--politeness-ms MS` | `250` | minimum gap between starts to the same host |
| `--max-pages N` | `0` (unlimited) | stop after N pages have completed |
| `--strict-host` / `--include-subdomains` | include subdomains | on-domain matching mode |
| `--respect-robots` / `--ignore-robots` | ignore | honor robots.txt? |
| `--block-media` / `--no-block-media` | block | drop mp4 / webm / mov / mp3 etc. for speed |
| `--no-tui` | off | headless, prints log lines to stdout |
| `--headed` | off | show the Chromium window (debugging) |
| `--block-host HOST` | — | extra host to skip (repeatable); matches the host and its subdomains |
| `--no-default-blocklist` | off | drop the built-in blocklist of invite and meeting hosts whose preview pages invoke OS protocol handlers |
| `--report-only ID` | — | skip crawling, just (re)build the report |
| `--rescan-html ID` | — | re-extract links from the HTML already captured for a run, enqueue anything new, then exit |
| `--catch-orphans ID` | — | scan sibling runs in `--out` for URLs on this run's seed domain, enqueue any new ones at depth=0, then exit |
| `--with-orphans` | off | run `--catch-orphans` automatically at the start of a new crawl |
| `--verify-proxies INPUT` | — | skip crawling: verify a proxy list and write a JSON shortlist (needs `--canary-url`) |
| `--proxy-output FILE` | `proxies.json` | where `--verify-proxies` writes the shortlist |
| `--canary-url URL` | — | the verification control endpoint (see `src/schizospider/proxy/control/README.md`) |
| `--verify-concurrency N` | `20` | parallel verification workers |
| `--verify-max-latency-ms MS` | `10000` | drop proxies slower than this |
| `--proxy-list FILE` | — | route fetches through the shortlist's passing proxies |
| `--proxy-banish-threshold N` | `5` | drop a proxy after this many consecutive failures |
| `-v` / `--verbose` | off | DEBUG-level logging |

### Pacing

`--politeness-ms` is a floor, not a fixed rate. After each fetch the per-host gap moves halfway toward the observed latency (the update rule from Scrapy's AutoThrottle). It never shrinks after an error, doubles on a 429 or 503, and stays between the floor and 30 seconds. A `Retry-After` header pauses the host for that long, capped at 300 seconds.

### Catching orphans across runs

Some sites have pages that are only reachable from *other* sites — they have no internal links from their own homepage. If you crawl Site A first and it links to `https://siteB.com/secret`, then later crawl `https://siteB.com/` directly, the seeded crawl of Site B won't find `/secret` because nothing on Site B's homepage points to it.

`--catch-orphans` fixes this by scanning every run under `out/` for URLs that fall on the target run's seed domain, then enqueuing the ones the target hasn't seen — as additional depth=0 seeds. Run it standalone after the fact:

```bash
schizospider --catch-orphans siteB-run
schizospider --seed https://siteB.com/ --run-id siteB-run   # resume to fetch
```

Or use `--with-orphans` at the start of a fresh crawl to fold the discovery in automatically:

```bash
schizospider --seed https://siteB.com/ --run-id siteB-run --with-orphans
```

Discovery is read-only against sibling runs (opened with SQLite's `mode=ro` URI) and idempotent — re-running yields zero new candidates once everything's been imported.

### Proxy mode

The crawler can spread fetches across a pool of proxies. Verify the pool first, then crawl with the shortlist:

```bash
schizospider --verify-proxies proxies.txt --canary-url https://<your-worker>/
schizospider --seed https://example.com/ --proxy-list proxies.json
```

The input is one proxy per line, `scheme://host:port` or bare `host:port`. Each proxy must pass, in order: a TCP connect, an HTTPS request to the control endpoint, an egress address that differs from your own, TLS with full certificate validation, a canary body whose SHA-256 matches, and the latency cap. The control endpoint is a small stateless Cloudflare Worker you deploy yourself; see `src/schizospider/proxy/control/README.md`.

In a crawl only entries that passed are used. Throttle state is kept per host and proxy pair. A fetch that fails because of the proxy (a network error, or a 407, 502, 503 or 504) is retried through a different proxy, up to 3 attempts; failures that belong to the target site are not retried.

## Architecture

```
src/schizospider/
  cli.py            click entrypoint, builds Settings, launches loop
  config.py         immutable Settings + run-dir resolver
  urls.py           canonicalize, classify, same-site (tldextract); javascript:href extraction
  store.py          SQLite DAO with WAL; lease / complete / fail; auto-resume
  fetcher.py        Playwright wrapper; dialog/popup handlers; per-step timeouts
  extractor.py      frame-tree walker; a/area/frame/iframe + inline-script URL harvest
  crawler.py        async worker pool; per-host pacing; 90s hard ceiling; p50/p95 stats
  events.py         pub-sub bus crawler→TUI
  tui/app.py        Textual app: counters, worker bar, URL list, detail panel, log
  report/build.py   reads SQLite → renders Jinja2 templates + writes data.js + thumbnails
  report/templates/ HTML / CSS / JS (vanilla, no build step) + bundled vis-network
```

State lives in `out/<run-id>/db.sqlite` (WAL mode). Workers `lease_next()` atomically; on startup any `in_flight` rows from a previous crash are requeued automatically.

## Anti-jodi defenses

Crawling jodi.org and similar art sites surfaced a lot of edge cases. Current defenses:

| failure mode | defense |
|--------------|---------|
| `alert/confirm/prompt` popups | context-level `dialog.dismiss()` |
| `window.open()` popups | per-page `popup` listener that closes the spawned page |
| navigation never settles | `wait_until="domcontentloaded"` + lenient `networkidle` follow-up |
| page hangs past per-step timeouts | outer 90 s hard ceiling on the whole fetch |
| infinite redirects | Playwright caps; we also limit `redirected_from` chain |
| huge pages | full-page screenshot clipped, captured HTML capped at 5 MB |
| binary masquerading as HTML | content-type check before screenshotting |
| encoding garbage | `chardet` fallback when `<meta charset>` is missing or lies |
| `javascript:` hrefs | regex-extract embedded URLs from `window.open` / `location.href` patterns; never execute |
| mixed-content / bad certs | `ignore_https_errors=True` |
| inline video hanging the page | media file routes aborted by default (`--no-block-media` to disable) |
| hostile JS in captured DOM | iframe view uses a strict CSP (`script-src 'none'`); a separate `pages_safe/` copy with `<base href>` so framesets render without running scripts |

## Safety note on captured HTML

The crawler stores **two views** of each captured page:

- `pages/<sha>.html` — the **raw** captured DOM, untouched. Opening this file directly will let the page's JavaScript run unrestricted (whatever the original site shipped — possibly hostile, possibly trying to navigate or redirect). The detail page exposes this as a red **"raw capture ⚠"** button.
- `pages_safe/<sha>.html` — the **sandboxed** copy with `Content-Security-Policy: script-src 'none'` and a `<base href>` so relative URLs in framesets / images resolve against the original site (which loads over the network if you're online). This is what the iframe button and the "open sandboxed copy in new tab" button use.

Default to the sandboxed copy unless you really want to see the original behavior.

## Development

```bash
pip install -e ".[dev]"
pytest        # unit tests: urls, extractor, store, throttle, orphans, proxy
ruff check .
```

## License

MIT. See [LICENSE](LICENSE) .
