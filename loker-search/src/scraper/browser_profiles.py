"""Browser impersonation pool for curl_cffi, each TLS profile paired with a
matching real-world User-Agent.

A mismatched pair — TLS/HTTP2 fingerprint says Firefox, ``User-Agent`` header
says Chrome — is itself a trivially-detectable bot signal, so every entry here
is a self-consistent (impersonate, User-Agent) pair. Never mix one profile's
TLS choice with another's UA string.

This is a cheap, UNPROVEN mitigation for the pattern documented in recon/README.md
§7, not a fix for it: it does nothing about the two structural gaps noted
there (no JS execution, and the sequential-many-distinct-user_ids request
pattern). It only spreads runs across several TLS/HTTP2 fingerprints instead
of always presenting the exact same one — every run since 2026-08-11 used
``chrome124``, and ``endpoints.py`` already notes ``chrome131`` became
"widely blocklisted in 2026", i.e. Instagram is known to blocklist by
impersonation signature at some level, not only by behaviour. Worth trying;
not guaranteed to change anything.
"""

from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass(frozen=True)
class BrowserProfile:
    impersonate: str   # curl_cffi profile name
    user_agent: str
    label: str          # human-readable, for the run-start log line


POOL: tuple[BrowserProfile, ...] = (
    BrowserProfile(
        "chrome124",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Windows / Chrome 124",
    ),
    BrowserProfile(
        "chrome131",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Windows / Chrome 131",
    ),
    BrowserProfile(
        "chrome136",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
        "Windows / Chrome 136",
    ),
    BrowserProfile(
        "chrome142",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
        "Windows / Chrome 142",
    ),
    BrowserProfile(
        "chrome146",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
        "Windows / Chrome 146",
    ),
    BrowserProfile(
        "firefox133",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
        "Windows / Firefox 133",
    ),
    BrowserProfile(
        "firefox144",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:144.0) Gecko/20100101 Firefox/144.0",
        "Windows / Firefox 144",
    ),
    BrowserProfile(
        "safari18_0",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/18.0 Safari/605.1.15",
        "macOS / Safari 18.0",
    ),
    BrowserProfile(
        "safari184",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/18.4 Safari/605.1.15",
        "macOS / Safari 18.4",
    ),
)

_BY_NAME = {p.impersonate: p for p in POOL}


def resolve(configured: str | None) -> BrowserProfile:
    """Turn ``scraper.impersonate`` (settings.yaml / ``--config`` overlay) into
    one concrete, self-consistent profile for this process.

    * unset / ``"auto"`` / ``"rotate"``        -> a random profile from the pool
    * a name already in the pool (e.g. ``"chrome124"``) -> that exact profile, pinned
    * any other curl_cffi profile name          -> used as-is with the generic
      desktop Chrome UA (manual override still works even for a profile this
      pool doesn't know about yet)
    """
    if not configured or configured.lower() in ("auto", "rotate"):
        return random.choice(POOL)
    if configured in _BY_NAME:
        return _BY_NAME[configured]
    from . import endpoints  # deferred: avoids a module-load-time cycle

    return BrowserProfile(configured, endpoints.DESKTOP_UA, configured)
