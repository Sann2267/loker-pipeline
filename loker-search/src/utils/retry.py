"""Retry policy and HTTP response classification.

Follows ``.ai/conventions/error-handling.md``:

* the call that produces the response is wrapped, so a transport exception
  (DNS/TLS/timeout — there is no response object to classify) maps to the same
  ``retry`` verdict a 503 would;
* retries are bounded and exponential with jitter — never an unbounded loop;
* an access-control verdict (``auth_required``) is **terminal**. We record it
  and move on; we never retry our way past a login wall.
"""

from __future__ import annotations

import logging
import random
import time
from typing import Callable, Iterable, TypeVar

log = logging.getLogger(__name__)

T = TypeVar("T")


class ScraperError(Exception):
    """Base for every error this project raises."""


class TransientError(ScraperError):
    """Recoverable: timeout, connection reset, 5xx, empty 200."""


class RateLimited(TransientError):
    """HTTP 429 — back off harder than a normal transient error."""


class NotFoundError(ScraperError):
    """The entity does not exist (404) or was removed. Per-input failure."""


class AuthRequiredError(ScraperError):
    """Instagram requires a logged-in session for this surface.

    Terminal by design. The scraper records the limitation and continues with
    other permitted sources — it does not attempt to satisfy the requirement.
    """


class EndpointLoginWalled(AuthRequiredError):
    """This ENDPOINT now needs a login for everyone — it is not about the account.

    Measured live 2026-08-12 on ``web_profile_info``::

        HTTP 401 {"message":"Please wait a few minutes before you try again.",
                  "require_login":true,"igweb_rollout":true,"status":"fail"}

    Distinguished from both a rate limit and an IP block by measurement, not
    inference: identical 401/119B across 9 TLS profiles on one IP; unchanged
    after a 157-minute idle window; and ``/{username}/`` (200, 827KB) plus
    ``/api/v1/feed/user/{id}/`` (200, 310KB) kept working in the same session
    seconds later.

    The "Please wait a few minutes" text is boilerplate shipped alongside
    ``igweb_rollout`` and is what made a whole-endpoint change look like a
    temporary throttle. Waiting does not clear it; the caller must switch
    surface. This must NEVER become a per-account verdict — 16 real Lampung
    seed accounts were skipped as "not available anonymously" because of it.
    """


class BlockedError(ScraperError):
    """403 / challenge / CAPTCHA. Also terminal — we do not try to solve it."""


class SessionRevoked(AuthRequiredError):
    """``auth.mode: cookie`` and Instagram stopped accepting the session.

    A require_login answer, a checkpoint/challenge, or a current_user probe
    that comes back anonymous. Nothing here is retried, waited out or solved:
    the run ends with exit 2 and the operator exports a fresh session from a
    browser. Hammering a checkpointed account is how it gets banned.
    """


class RequestBudgetExhausted(ScraperError):
    """``auth.max_requests_per_run`` reached. The province run stops cleanly;
    accounts not finished stay off the checkpoint so the next run resumes."""


class UnexpectedShape(ScraperError):
    """Upstream JSON no longer matches what the parser expects.

    Category 3 in the error-handling convention: do NOT emit a record, do NOT
    swallow it — let it surface so the shape change gets investigated.
    """


# A challenge/checkpoint is a wall on any surface.
_BLOCK_MARKERS = (
    b"checkpoint_required",
    b"challenge_required",
    b"Please wait a few minutes before you try again",
)
# A redirect-to-login inside the BODY only means "wall" when we asked for JSON
# and got a page instead. The signed-out profile page — now the primary profile
# surface — legitimately contains login links in its own chrome, so applying
# this to HTML would reject every profile the scraper fetches.
_JSON_ONLY_BLOCK_MARKERS = (b"/accounts/login/?next=",)


def classify_response(status: int, body: bytes, content_type: str = "",
                      expect: str = "json") -> str:
    """Map an HTTP response to a verdict.

    Returns one of: ``ok``, ``retry``, ``rate_limited``, ``not_found``,
    ``auth_required``, ``login_walled``, ``blocked``, ``fatal``.

    ``expect`` says which kind of document the caller asked for; it only relaxes
    the body-marker set for HTML, never the status handling.
    """
    head = body[:8192] if body else b""

    if status == 200:
        markers = _BLOCK_MARKERS if expect == "html" else _BLOCK_MARKERS + _JSON_ONLY_BLOCK_MARKERS
        if any(marker in head for marker in markers):
            return "blocked"
        if not body:
            # Empty 200 — a transient edge hiccup, not a wall. Checked BEFORE
            # the JSON-shape test below, which would otherwise read an empty
            # body as "not JSON" and misreport it as a login wall.
            return "retry"
        if expect == "json" and "json" in content_type and head.lstrip()[:1] not in (b"{", b"["):
            # A JSON endpoint that answered with an HTML shell is a soft wall.
            return "auth_required"
        return "ok"

    if status in (301, 302, 303, 307, 308):
        return "auth_required"  # every observed IG redirect goes to /accounts/login/
    if status == 401:
        # `require_login` marks an endpoint-wide rollout, not a per-account wall
        # and not a rate limit — see EndpointLoginWalled. Retrying and waiting
        # are both useless; the caller has to use a different surface.
        if b"require_login" in head:
            return "login_walled"
        return "auth_required"
    if status == 403:
        return "blocked"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limited"
    if status in (500, 502, 503, 504, 408):
        return "retry"
    if status == 400:
        return "not_found"  # IG answers 400 for malformed/nonexistent usernames
    return "fatal"


VERDICT_TO_ERROR = {
    "retry": TransientError,
    "rate_limited": RateLimited,
    "not_found": NotFoundError,
    "auth_required": AuthRequiredError,
    "login_walled": EndpointLoginWalled,
    "blocked": BlockedError,
}


def backoff_delay(attempt: int, base: float = 2.0, cap: float = 60.0) -> float:
    """Exponential backoff with full jitter, capped."""
    raw = min(cap, base * (2 ** attempt))
    return random.uniform(raw * 0.5, raw)


def retry_call(
    fn: Callable[[], T],
    *,
    max_retries: int = 3,
    base: float = 2.0,
    cap: float = 60.0,
    retry_on: Iterable[type[BaseException]] = (TransientError,),
    label: str = "request",
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Callable[[int, BaseException], None] | None = None,
) -> T:
    """Call ``fn`` with bounded exponential backoff.

    Only exceptions in ``retry_on`` are retried. ``AuthRequiredError``,
    ``BlockedError``, ``NotFoundError`` and ``UnexpectedShape`` propagate on the
    first occurrence — retrying them is pointless at best and abusive at worst.
    """
    retry_types = tuple(retry_on)
    last: BaseException | None = None

    for attempt in range(max_retries + 1):
        try:
            return fn()
        except retry_types as exc:
            last = exc
            if attempt >= max_retries:
                break
            delay = backoff_delay(attempt, base, cap)
            if isinstance(exc, RateLimited):
                delay *= 3  # a 429 deserves a much longer pause than a 503
            log.warning(
                "%s failed (attempt %d/%d): %s — retrying in %.1fs",
                label, attempt + 1, max_retries + 1, exc, delay,
            )
            if on_retry:
                on_retry(attempt, exc)
            sleep(delay)

    assert last is not None
    log.error("%s exhausted %d retries: %s", label, max_retries, last)
    raise last
