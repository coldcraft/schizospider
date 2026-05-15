"""Proxy support for schizospider.

Two distinct concerns live here:

* ``types`` — the shared dataclasses (``ProxyConfig``, ``VerifyResult``).
* ``sources`` — parsers that load proxy lists from various sources
  (advanced.name HTML, plain text files, etc.). Each parser returns
  ``list[ProxyConfig]``; failures are dropped silently and logged.
* ``verify`` — the async pipeline that takes a list of ``ProxyConfig`` and
  returns ``list[VerifyResult]``, attempting each stage (TCP connect, HTTP
  through proxy, identity check, HTTPS cert validation, canary hash) and
  short-circuiting on first failure.
* ``control/`` — the Cloudflare Worker source for the verification control
  endpoint. Not imported by Python; lives here so it's versioned alongside
  the verifier that depends on it.
"""

from schizospider.proxy.types import ProxyConfig, VerifyResult

__all__ = ["ProxyConfig", "VerifyResult"]
