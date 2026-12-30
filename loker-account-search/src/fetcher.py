"""HTTP layer -- curl_cffi chrome124 impersonation (TLS-fingerprint-first,
verified working live 2026-08-11), bounded retries, explicit verdicts.

Anonymous only: never carries a login cookie, never solves a CAPTCHA, never
retries past an access-control response. A 401/403/redirect-to-login is
recorded as a terminal ``AuthRequired``/``Blocked`` result, not worked around.
"""
from __future__ import annotations

import logging
import random
import time
from typing import Any, Callable, Optional, TypeVar

from curl_cffi import requests as cffi

from . import endpoints

log = logging.getLogger(__name__)
T = TypeVar("T")


class FetchError(Exception):
    """Base class for every error this module raises."""


class TransientError(FetchError):
    """Timeout, connection reset, 5xx, empty 200 -- worth retrying."""


class RateLimited(TransientError):
    pass


class ThrottleSuspected(TransientError):
    """Instagram's silent request-volume tarpit.

    Signature (measured live 2026-08-11): TCP connect and TLS handshake both
    SUCCEED, then Instagram sends **zero HTTP response bytes** until the client
    gives up -- ``curl (28) Operation timed out ... with 0 bytes received``.
    There is no 429 and no 403; the connection is simply blackholed.

    Triggered here by cumulative request volume from one IP (~670 calls to
    web_profile_info in ~90 min), and it clears on its own after roughly ten
    idle minutes -- verified by re-fetching two usernames that had each timed
    out 4x, which then answered in under a second, one of them a REAL account.

    So this is a rate-limit, not a block, and definitely not a broken network:
    do NOT respond by retrying harder. Retrying at 30s x 4 attempts per
    candidate keeps the pressure on, and the pile of hanging sockets is what
    then takes down WSL2's NAT DNS proxy, producing misleading
    ``curl (6) Could not resolve host`` errors that look like a local fault.
    Trip the circuit breaker and stop the run instead.
    """


class NotFoundError(FetchError):
    """404, or IG's 400-for-nonexistent-username behaviour."""


class AuthRequiredError(FetchError):
    """IG asked for a login. Terminal -- not attempted."""


class EndpointLoginWalled(AuthRequiredError):
    """This ENDPOINT now requires a login for everyone -- not this account.

    Measured live 2026-08-12 on ``web_profile_info``:

        HTTP 401  {"message":"Please wait a few minutes before you try again.",
                   "require_login":true,"igweb_rollout":true,"status":"fail"}

    Three measurements separate this from the volume throttle it was previously
    mistaken for:

      * **Fingerprint-independent** -- identical 401/119B across 9 TLS profiles
        (chrome120/124/131/136, safari17_0/18_0, edge101, firefox133,
        chrome99_android) on one IP, so it is not a JA3 block.
      * **Does not clear with idle time** -- still 401 after a 157-minute pause,
        against the "clears in ~10 idle minutes" throttle signature.
      * **The same IP is served normally elsewhere in the same session** --
        ``/{username}/`` returned 200/827KB and ``/api/v1/feed/user/{id}/``
        returned 200/310KB seconds later. An IP-level block would take those
        down too.

    ``igweb_rollout:true`` is Instagram's own flag for a staged web rollout, and
    the "Please wait a few minutes" text is boilerplate that ships with it -- it
    is what made this look like a rate limit. Waiting does not help; the fix is
    to stop calling the endpoint. Never a verdict about an account.
    """


class BlockedError(FetchError):
    """403 / checkpoint / challenge. Terminal -- not attempted."""


# A challenge/checkpoint is a wall on ANY surface.
_BLOCK_MARKERS = (
    b"checkpoint_required",
    b"challenge_required",
)
# A redirect-to-login inside the body only means "wall" when we asked for JSON
# and got a page instead. The signed-out profile page legitimately contains
# login links in its own chrome, so treating this as a block there would
# reject every profile we fetch -- the surface the project now depends on.
_JSON_ONLY_BLOCK_MARKERS = (b"/accounts/login/?next=",)


def classify(status: int, body: bytes, content_type: str, expect: str = "json") -> str:
    head = body[:8192] if body else b""
    if status == 200:
        markers = _BLOCK_MARKERS if expect == "html" else _BLOCK_MARKERS + _JSON_ONLY_BLOCK_MARKERS
        if any(m in head for m in markers):
            return "blocked"
        if not body:
            return "retry"
        if expect == "json" and "json" in content_type and head.lstrip()[:1] not in (b"{", b"["):
            return "auth_required"
        return "ok"
    if status in (301, 302, 303, 307, 308):
        return "auth_required"
    if status == 401:
        # Two different things answer 401 here, and conflating them is what
        # burned this project twice (see EndpointLoginWalled).
        #
        #   require_login present -> the ENDPOINT is login-walled for everyone.
        #     Re-measured 2026-08-12: fingerprint-independent, does not clear
        #     with idle time, other surfaces on the same IP stay 200. Waiting
        #     and retrying are both useless; the caller must switch surface.
        #
        #   otherwise -> the older silent-throttle signature. Kept as a
        #     retryable throttle verdict so the circuit breaker still works.
        #
        # Neither is ever a verdict about the account itself.
        if b'"require_login":true' in head or b"require_login" in head:
            return "login_walled"
        return "throttled"
    if status == 403:
        return "blocked"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limited"
    if status in (500, 502, 503, 504, 408):
        return "retry"
    if status == 400:
        # IG answers 400 both for malformed usernames AND (documented,
        # sibling-project RECON.md) a platform-side serializer bug on a
        # subset of Business-category accounts. Indistinguishable from the
        # response alone; treated as not_found (per-input failure, not fatal).
        return "not_found"
    return "fatal"


_VERDICT_ERR = {
    "retry": TransientError,
    "rate_limited": RateLimited,
    "not_found": NotFoundError,
    "auth_required": AuthRequiredError,
    "login_walled": EndpointLoginWalled,
    "blocked": BlockedError,
    "throttled": ThrottleSuspected,
}


def _backoff(attempt: int, base: float = 2.0, cap: float = 60.0) -> float:
    raw = min(cap, base * (2**attempt))
    return random.uniform(raw * 0.5, raw)


class Stats:
    def __init__(self) -> None:
        self.sent = 0
        self.retried = 0
        self.failed = 0
        self.errors: dict[str, int] = {}

    def bump_error(self, name: str) -> None:
        self.errors[name] = self.errors.get(name, 0) + 1


class Fetcher:
    def __init__(
        self,
        *,
        impersonate: str = "chrome124",
        # A healthy web_profile_info answers in well under 1s (measured:
        # dns 0.03-0.11s, tls 0.38s, total 0.63-0.77s). 30s bought nothing
        # except long-lived hanging sockets during a throttle event.
        timeout: int = 15,
        max_retries: int = 2,
        delay: float = 3.0,
        stats: Optional[Stats] = None,
    ):
        self.impersonate = impersonate
        self.timeout = timeout
        self.max_retries = max_retries
        self.delay = delay
        self.stats = stats or Stats()
        self._session: Optional[cffi.Session] = None
        self._last_request_at = 0.0

    @property
    def session(self) -> cffi.Session:
        if self._session is None:
            self._session = cffi.Session(impersonate=self.impersonate, timeout=self.timeout)
        return self._session

    def warm_up(self) -> None:
        try:
            self._raw_get(endpoints.BASE + "/", endpoints.browser_headers())
        except Exception as exc:  # best-effort by design
            log.debug("warm-up failed (continuing anyway): %r", exc)

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
            self._session = None

    def __enter__(self) -> "Fetcher":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _throttle(self) -> None:
        elapsed = time.time() - self._last_request_at
        if self._last_request_at and elapsed < self.delay:
            time.sleep(self.delay - elapsed)

    def _raw_get(self, url: str, headers: dict[str, str]):
        self._throttle()
        try:
            r = self.session.get(url, headers=headers, allow_redirects=False)
        except Exception as exc:
            self.stats.failed += 1
            msg = str(exc)
            # "0 bytes received" == connection established, server sent nothing:
            # the throttle tarpit, not a network fault. See ThrottleSuspected.
            if "0 bytes received" in msg:
                raise ThrottleSuspected(
                    f"no response bytes from {url} (TCP/TLS succeeded) -- "
                    f"Instagram request-volume throttle suspected: {type(exc).__name__}"
                ) from exc
            raise TransientError(f"transport error for {url}: {type(exc).__name__}: {exc}") from exc
        finally:
            self._last_request_at = time.time()
        self.stats.sent += 1
        return r

    def get_html(self, url: str, *, referer: str | None = None, label: str = "GET-html") -> str:
        """Fetch a server-rendered page as text.

        Separate from :meth:`get_json` because the profile page is the surface
        that replaced the login-walled ``web_profile_info``: it is HTML, it must
        be sent with document (not XHR) headers, and an ``Accept`` mismatch is
        enough to change what Instagram returns.
        """

        def attempt():
            r = self._raw_get(url, endpoints.html_headers(referer))
            ctype = r.headers.get("content-type", "")
            verdict = classify(r.status_code, r.content or b"", ctype, expect="html")
            if verdict == "ok":
                return r
            detail = f"{label} {url} -> HTTP {r.status_code} ({verdict}), {len(r.content or b'')}B"
            exc_type = _VERDICT_ERR.get(verdict)
            if exc_type is None:
                raise (TransientError(detail) if r.status_code >= 500 else NotFoundError(detail))
            raise exc_type(detail)

        last: Exception | None = None
        for i in range(self.max_retries + 1):
            try:
                return attempt().content.decode("utf-8", "replace")
            except ThrottleSuspected:
                raise
            except (TransientError, RateLimited) as exc:
                last = exc
                if i >= self.max_retries:
                    break
                delay = _backoff(i) * (3 if isinstance(exc, RateLimited) else 1)
                log.warning("%s failed (%d/%d): %s -- retrying in %.1fs",
                            label, i + 1, self.max_retries + 1, exc, delay)
                self.stats.retried += 1
                time.sleep(delay)
        assert last is not None
        raise last

    def get_json(self, url: str, *, username: str | None = None, label: str = "GET") -> Any:
        def attempt():
            r = self._raw_get(url, endpoints.api_headers(username))
            ctype = r.headers.get("content-type", "")
            verdict = classify(r.status_code, r.content or b"", ctype)
            if verdict == "ok":
                return r
            detail = f"{label} {url} -> HTTP {r.status_code} ({verdict}), {len(r.content or b'')}B"
            exc_type = _VERDICT_ERR.get(verdict)
            if exc_type is None:
                raise (TransientError(detail) if r.status_code >= 500 else NotFoundError(detail))
            raise exc_type(detail)

        last: Exception | None = None
        for i in range(self.max_retries + 1):
            try:
                r = attempt()
                try:
                    return r.json()
                except ValueError as exc:
                    raise TransientError(f"{label} non-JSON body") from exc
            except ThrottleSuspected:
                # Never retried: the tarpit does not clear in seconds, and each
                # extra 15s hanging socket is what escalated a rate-limit into
                # an apparent local network failure. Propagate so the caller's
                # circuit breaker can stop the run.
                raise
            except (TransientError, RateLimited) as exc:
                last = exc
                if i >= self.max_retries:
                    break
                delay = _backoff(i) * (3 if isinstance(exc, RateLimited) else 1)
                log.warning("%s failed (%d/%d): %s -- retrying in %.1fs", label, i + 1, self.max_retries + 1, exc, delay)
                self.stats.retried += 1
                time.sleep(delay)
        assert last is not None
        raise last
