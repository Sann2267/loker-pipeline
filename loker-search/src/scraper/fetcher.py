"""HTTP layer: one session, bounded retries, explicit verdicts.

Uses ``curl_cffi`` browser impersonation because Instagram gates on the TLS
fingerprint before it looks at headers (``.ai/CLAUDE.md`` core principle #2).
Profile ``chrome124`` was verified working on 2026-08-11; ``chrome131`` is
widely blocklisted in 2026.

Signed-out by default. With ``auth.mode: cookie`` the operator's own browser
session is attached (see ``session_cookies.py``); a challenge, checkpoint or
require_login answer is still terminal — nothing is solved or bypassed, the
run ends with :class:`~src.utils.retry.SessionRevoked`.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional
from urllib.parse import urlsplit

from curl_cffi import requests as cffi

from ..utils.logging import RunStats
from ..utils.retry import (
    AuthRequiredError,
    BlockedError,
    EndpointLoginWalled,
    NotFoundError,
    RateLimited,
    RequestBudgetExhausted,
    SessionRevoked,
    TransientError,
    VERDICT_TO_ERROR,
    classify_response,
    retry_call,
)
from . import endpoints

log = logging.getLogger(__name__)

#: Hosts that serve post images. These are a CDN (fbcdn / cdninstagram), NOT
#: the API, and they do not share its rate limit -- an ordinary browser pulls
#: six of them at once while loading a single page. Pacing them at the API's
#: rate was costing this project more wall-clock than anything else it did:
#: measured on the 2026-08-26 run, 3,359 image downloads x 2.5s = 2h20m of a
#: 5h41m run, spent waiting on a limit that does not apply to them.
_MEDIA_HOST_MARKERS = ("cdninstagram.com", "fbcdn.net")


def is_media_host(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return any(marker in host for marker in _MEDIA_HOST_MARKERS)


class Response:
    """Minimal response wrapper so callers do not depend on curl_cffi's type."""

    __slots__ = ("status", "headers", "content", "url", "elapsed_ms")

    def __init__(self, status: int, headers: dict, content: bytes, url: str, elapsed_ms: int):
        self.status = status
        self.headers = headers
        self.content = content
        self.url = url
        self.elapsed_ms = elapsed_ms

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "")

    def json(self) -> Any:
        import json as _json

        return _json.loads(self.content.decode("utf-8", "replace"))

    def text(self) -> str:
        return self.content.decode("utf-8", "replace")


class Fetcher:
    """A polite, single-threaded HTTP client for Instagram's public surfaces."""

    def __init__(
        self,
        *,
        impersonate: str = "chrome124",
        user_agent: str | None = None,
        timeout: int = 30,
        max_retries: int = 3,
        backoff_base: float = 2.0,
        backoff_max: float = 60.0,
        delay_between_requests: float = 2.5,
        media_delay: float = 0.0,
        adaptive: bool = True,
        max_delay: float = 8.0,
        proxy: str | None = None,
        stats: RunStats | None = None,
        cookies: dict[str, str] | None = None,
        request_budget: int = 0,
    ):
        self.impersonate = impersonate
        #: auth.mode=cookie: the browser export, attached to the session on
        #: first use. Empty means signed-out, the default.
        self.cookies = dict(cookies or {})
        #: auth.max_requests_per_run: API requests this fetcher may send before
        #: RequestBudgetExhausted. 0 = unlimited. Media (CDN) is not counted.
        self.request_budget = int(request_budget or 0)
        self._api_requests = 0
        # Must match `impersonate`'s TLS/HTTP2 fingerprint — see
        # src/scraper/browser_profiles.py. Defaults to the generic desktop
        # Chrome UA for callers that don't care (tests, ad-hoc scripts).
        self.user_agent = user_agent or endpoints.DESKTOP_UA
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.delay = delay_between_requests
        #: Media comes off a CDN on its own clock -- see _MEDIA_HOST_MARKERS.
        self.media_delay = media_delay
        #: Start at the configured delay and let the run tune itself: slow down
        #: when Instagram starts refusing, speed back up when it stops. A fixed
        #: delay has to be set for the worst moment of the run and then pays
        #: that price for all of it.
        self.adaptive = adaptive
        self.max_delay = max_delay
        self.proxy = proxy
        self.stats = stats or RunStats()
        self._session: Optional[cffi.Session] = None
        self._api_delay = delay_between_requests
        self._ok_streak = 0
        #: One clock per host class, so a CDN fetch never has to wait out an
        #: API fetch and vice versa.
        self._last_api_at = 0.0
        self._last_media_at = 0.0
        self._warmed = False

    # -- lifecycle -----------------------------------------------------------
    @property
    def session(self) -> cffi.Session:
        if self._session is None:
            kwargs: dict[str, Any] = {"impersonate": self.impersonate, "timeout": self.timeout}
            if self.proxy:
                # curl_cffi takes the same {scheme: url} mapping requests does.
                kwargs["proxies"] = {"http": self.proxy, "https": self.proxy}
            self._session = cffi.Session(**kwargs)
            for name, value in self.cookies.items():
                self._session.cookies.set(name, value, domain=".instagram.com", path="/")
        return self._session

    @property
    def authenticated(self) -> bool:
        return bool(self.cookies.get("sessionid"))

    def _with_session_headers(self, url: str, headers: dict[str, str]) -> dict[str, str]:
        """The web app sends its CSRF token on every same-origin XHR; so do we."""
        if not self.authenticated or is_media_host(url):
            return headers
        out = dict(headers)
        if self.cookies.get("csrftoken"):
            out["X-CSRFToken"] = self.cookies["csrftoken"]
        return out

    def _check_budget(self, url: str) -> None:
        if self.request_budget and not is_media_host(url) and self._api_requests >= self.request_budget:
            raise RequestBudgetExhausted(
                f"auth.max_requests_per_run={self.request_budget} reached; stopping this run before Instagram does"
            )

    def verify_session(self) -> dict[str, str]:
        """auth.mode=cookie: ask Instagram who this session is.

        One short attempt against the endpoint the web app itself uses on its
        settings page. Anything but a JSON body with a username means the
        cookies are not (or no longer) accepted.
        """
        # Measured 2026-09-06 with a real session: accounts/current_user answers
        # 400 on the web host; the settings page's own form-data call answers
        # 200 with the username, and users/{id}/info/ agrees.
        url = endpoints.BASE + "/api/v1/accounts/edit/web_form_data/"
        try:
            resp = self.get(url, endpoints.api_headers(user_agent=self.user_agent), label="session-check", max_retries=1)
            data = resp.json()
        except (AuthRequiredError, BlockedError, NotFoundError) as exc:
            raise SessionRevoked(f"session check refused: {exc}") from exc
        except ValueError as exc:
            raise SessionRevoked("session check answered a non-JSON body") from exc
        form = (data or {}).get("form_data") or {}
        if not isinstance(form, dict) or not form.get("username"):
            raise SessionRevoked(f"session check answered without a user (status={data.get('status')!r})")
        return {"username": str(form.get("username")), "user_id": str(self.cookies.get("ds_user_id") or "")}

    def warm_up(self) -> None:
        """Load the public homepage once to pick up ``csrftoken``/``mid`` cookies.

        Recon proved a cold session also works (recon/README.md §3.3), so this is not
        required — it just makes the later calls look like ordinary browsing.
        """
        if self._warmed:
            return
        try:
            self._raw_get(endpoints.BASE + "/", endpoints.browser_headers(user_agent=self.user_agent))
            log.debug("warm-up cookies: %s", sorted(self.session.cookies.keys()))
        except Exception as exc:  # warm-up is best-effort by design
            log.debug("warm-up failed (continuing anyway): %r", exc)
        self._warmed = True

    def close(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            finally:
                self._session = None

    def __enter__(self) -> "Fetcher":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- core ----------------------------------------------------------------
    def _throttle(self, url: str) -> bool:
        """Wait out this host class's pacing. Returns True if it was media."""
        media = is_media_host(url)
        delay = self.media_delay if media else self._api_delay
        last = self._last_media_at if media else self._last_api_at
        if last and delay:
            elapsed = time.time() - last
            if elapsed < delay:
                time.sleep(delay - elapsed)
        return media

    def _slow_down(self) -> None:
        """A refusal means the current pace is too fast for right now."""
        if not self.adaptive:
            return
        self._ok_streak = 0
        before = self._api_delay
        self._api_delay = min(self._api_delay * 2 or 1.0, self.max_delay)
        if self._api_delay != before:
            log.info("pacing: backing off %.2fs -> %.2fs after a refusal",
                     before, self._api_delay)

    def _speed_up(self) -> None:
        """Twenty clean responses in a row: give some of the backoff back.

        Recovery is deliberately slower than backoff -- a throttle costs hours
        to clear, so it is worth being slow to re-approach the limit.
        """
        if not self.adaptive or self._api_delay <= self.delay:
            return
        self._ok_streak += 1
        if self._ok_streak >= 20:
            self._ok_streak = 0
            before = self._api_delay
            self._api_delay = max(self.delay, self._api_delay * 0.75)
            log.info("pacing: recovered %.2fs -> %.2fs after 20 clean responses",
                     before, self._api_delay)

    def _raw_get(self, url: str, headers: dict[str, str]) -> Response:
        self._check_budget(url)
        headers = self._with_session_headers(url, headers)
        media = self._throttle(url)
        started = time.time()
        try:
            r = self.session.get(url, headers=headers, allow_redirects=False)
        except Exception as exc:
            # No response object exists, so classify_response cannot run. Map
            # the transport failure onto the same verdict a 503 would produce.
            self.stats.bump("requests_failed")
            if not media:
                self._slow_down()
            raise TransientError(f"transport error for {url}: {type(exc).__name__}: {exc}") from exc
        finally:
            if media:
                self._last_media_at = time.time()
            else:
                self._last_api_at = time.time()

        self.stats.bump("requests_sent")
        if not media:
            self._api_requests += 1
            if r.status_code == 429 or r.status_code >= 500:
                self._slow_down()
            else:
                self._speed_up()
        return Response(
            status=r.status_code,
            headers={k.lower(): v for k, v in r.headers.items()},
            content=r.content or b"",
            url=url,
            elapsed_ms=int((time.time() - started) * 1000),
        )

    def get(self, url: str, headers: dict[str, str] | None = None, *, label: str = "GET",
            expect: str = "json", max_retries: int | None = None) -> Response:
        """GET with retries. Raises a typed error rather than returning a bad body.

        ``max_retries`` overrides the fetcher-wide default for this one call —
        used by the post-failure diagnostic probe (src/pipeline.py) so a dead
        session is confirmed in one short attempt instead of the full retry
        budget.
        """

        def attempt() -> Response:
            resp = self._raw_get(url, headers or endpoints.browser_headers(user_agent=self.user_agent))
            verdict = classify_response(resp.status, resp.content, resp.content_type, expect)
            if verdict == "ok":
                return resp
            exc_type = VERDICT_TO_ERROR.get(verdict)
            detail = (
                f"{label} {url} -> HTTP {resp.status} ({verdict}), "
                f"{len(resp.content)}B, ct={resp.content_type.split(';')[0]}"
            )
            if exc_type is None:
                raise TransientError(detail) if resp.status >= 500 else NotFoundError(detail)
            raise exc_type(detail)

        return retry_call(
            attempt,
            max_retries=self.max_retries if max_retries is None else max_retries,
            base=self.backoff_base,
            cap=self.backoff_max,
            retry_on=(TransientError, RateLimited),
            label=label,
            on_retry=lambda *_: self.stats.bump("requests_retried"),
        )

    def get_json(self, url: str, username: str | None = None, *, label: str = "GET") -> Any:
        """GET an API surface and decode JSON, failing loud on a non-JSON body."""
        resp = self.get(url, endpoints.api_headers(username, user_agent=self.user_agent), label=label)
        try:
            return resp.json()
        except ValueError as exc:
            head = resp.content[:200]
            raise TransientError(f"{label} returned non-JSON body ({len(resp.content)}B): {head!r}") from exc

    def get_html(self, url: str, *, referer: str | None = None, label: str = "GET-html",
                 max_retries: int | None = None) -> str:
        """Fetch a server-rendered page as text.

        This is how profiles are resolved now that ``web_profile_info`` is
        login-walled. It must go out with document headers, not the XHR set —
        Instagram varies its response on ``Accept``.
        """
        resp = self.get(
            url,
            endpoints.browser_headers(referer or (endpoints.BASE + "/"), user_agent=self.user_agent),
            label=label,
            expect="html",
            max_retries=max_retries,
        )
        return resp.text()

    def get_bytes(self, url: str, *, label: str = "GET-bin") -> bytes:
        """Download a binary asset (post image) with the browser header set."""
        resp = self.get(
            url, endpoints.browser_headers(endpoints.BASE + "/", user_agent=self.user_agent), label=label
        )
        return resp.content


__all__ = [
    "Fetcher",
    "Response",
    "AuthRequiredError",
    "BlockedError",
    "EndpointLoginWalled",
    "NotFoundError",
    "RequestBudgetExhausted",
    "SessionRevoked",
    "TransientError",
]
