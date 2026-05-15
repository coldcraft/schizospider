// schizospider verification control endpoint.
//
// This is a tiny Cloudflare Worker used by `schizospider --verify-proxies`
// to detect transparent proxies, content-tampering proxies, and HTTPS-rewriting
// proxies. It is deliberately public; it returns no secrets.
//
// Deploy (one-time):
//   npm install -g wrangler
//   wrangler login                    # one Cloudflare account login
//   cd src/schizospider/proxy/control
//   wrangler deploy                   # uses wrangler.toml; deploys to *.workers.dev
//
// The deployed URL (e.g. https://schizospider-canary.<your-acct>.workers.dev)
// is then passed to the verifier via --canary-url.
//
// Endpoints:
//   GET /         informational
//   GET /ip       returns the client-perceived IP as text/plain (no newline). Used to
//                 detect "transparent" proxies that pass through your real IP.
//   GET /canary   returns the exact bytes of CANARY_BODY, with a stable Content-Type.
//                 Used to detect content-modifying proxies by hash comparison.
//   GET /headers  returns inbound request headers as JSON. Useful for diagnostics
//                 (which proxies inject X-Forwarded-For, strip Accept-Language, etc).

const CANARY_BODY = "schizospider-canary-v1: do not modify\n";

// Cache-control on every response: free-list proxies sometimes cache responses
// aggressively and return stale canaries — `no-store` minimizes that.
const NO_STORE = { "cache-control": "no-store, no-cache, must-revalidate" };

export default {
  async fetch(request) {
    const url = new URL(request.url);
    const pathname = url.pathname.replace(/\/+$/, "") || "/";

    if (pathname === "/ip") {
      const ip = request.headers.get("cf-connecting-ip") || "";
      return new Response(ip, {
        headers: { ...NO_STORE, "content-type": "text/plain; charset=utf-8" },
      });
    }

    if (pathname === "/canary") {
      return new Response(CANARY_BODY, {
        headers: { ...NO_STORE, "content-type": "text/plain; charset=utf-8" },
      });
    }

    if (pathname === "/headers") {
      const obj = {};
      for (const [k, v] of request.headers) obj[k] = v;
      return new Response(JSON.stringify(obj, null, 2), {
        headers: { ...NO_STORE, "content-type": "application/json; charset=utf-8" },
      });
    }

    if (pathname === "/") {
      return new Response(
        "schizospider verification control endpoint\n" +
        "paths:\n" +
        "  /ip      - echo client IP (text/plain)\n" +
        "  /canary  - return deterministic bytes for tamper detection\n" +
        "  /headers - echo request headers (JSON)\n",
        { headers: { ...NO_STORE, "content-type": "text/plain; charset=utf-8" } }
      );
    }

    return new Response("not found\n", {
      status: 404,
      headers: { ...NO_STORE, "content-type": "text/plain; charset=utf-8" },
    });
  },
};
