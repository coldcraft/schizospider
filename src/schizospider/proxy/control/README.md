# schizospider verification control endpoint

A tiny [Cloudflare Worker](https://developers.cloudflare.com/workers/) used
by `schizospider --verify-proxies` to detect untrustworthy proxies. Deploy
once, point the verifier at it forever.

## What it does

Three endpoints, all `GET`, all `Cache-Control: no-store`:

| Path | Returns | Used to detect |
|---|---|---|
| `/ip` | text/plain — the IP Cloudflare saw connecting | transparent proxies that pass through your real IP |
| `/canary` | text/plain — deterministic bytes | content-modifying proxies (compare hash) |
| `/headers` | application/json — inbound request headers | header injection / stripping (diagnostic) |

The Worker is stateless, has no secrets, holds no data. It is safe to leave
publicly exposed forever.

## Deploy

You need a free Cloudflare account.

```bash
npm install -g wrangler   # one-time
wrangler login            # one-time, opens browser
cd src/schizospider/proxy/control
wrangler deploy
```

After deploy, wrangler will print a URL like:

```
https://schizospider-canary.<your-account>.workers.dev
```

That's your canary URL. Pass it to the verifier:

```bash
schizospider --verify-proxies proxies.txt \
             --canary-url https://schizospider-canary.<acct>.workers.dev \
             --proxy-output shortlist.json
```

## Updating

Edit `index.js`, re-run `wrangler deploy`. The previous version is replaced
atomically.

## Cost

Cloudflare's free plan covers 100,000 Worker requests per day. A typical
verification run does 3-5 requests per proxy candidate, so even verifying
1,000 candidates uses 5,000 requests — well within free tier limits. You
will never pay for this.
