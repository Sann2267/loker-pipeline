"""crawl_account_feed's exception handling: which failures are transient.

The distinction under test matters downstream — src/pipeline.py only skips the
checkpoint and counts toward the circuit breaker when
``AccountCrawlResult.transient_failure`` is True. Get this wrong in either
direction and either a truly-dead account gets retried forever, or a
recoverable one gets marked "done" and silently loses its data for good.
"""

from __future__ import annotations

import datetime as _dt

import pytest

from src.scraper.pagination import crawl_account_feed
from src.utils.dates import DateWindow
from src.utils.retry import AuthRequiredError, BlockedError, EndpointLoginWalled, NotFoundError, TransientError


class _FakeFetcher:
    """Just enough of Fetcher's surface for crawl_account_feed: one get_json call."""

    def __init__(self, raises: Exception):
        self._raises = raises

    def get_json(self, url, username=None, *, label="GET"):
        raise self._raises


def _window() -> DateWindow:
    return DateWindow(
        start=_dt.datetime(2026, 8, 1, tzinfo=_dt.timezone.utc),
        end=_dt.datetime(2026, 8, 20, tzinfo=_dt.timezone.utc),
    )


class TestEndpointLoginWalledIsTransient:
    """2026-08-19 finding: feed/user's login-wall cleared on its own within the
    same session — 4/4 originally-failing accounts and 6/6 untouched accounts
    across five other provinces all succeeded on a cold, isolated retry. The
    2026-08-12 "permanent, never retry" precedent this used to inherit was
    measured against web_profile_info, an endpoint this scraper no longer
    calls (see endpoints.py). Real occurrences today are all feed/user, and
    are temporary.
    """

    def test_login_walled_sets_transient_failure(self):
        fetcher = _FakeFetcher(EndpointLoginWalled("require_login"))
        result = crawl_account_feed(fetcher, "acc", "123", _window())

        assert result.transient_failure is True
        assert result.stop_reason == "login_walled_transient"

    def test_login_walled_does_not_raise(self):
        """Same contract as every other per-account stop reason: recorded on
        the result, not propagated — one blocked account must not kill the
        province the way UnexpectedShape deliberately does."""
        fetcher = _FakeFetcher(EndpointLoginWalled("require_login"))
        result = crawl_account_feed(fetcher, "acc", "123", _window())

        assert result.error is not None
        assert "EndpointLoginWalled" in result.error


class TestOtherAccessControlErrorsStayTerminal:
    """EndpointLoginWalled's sibling verdicts have no evidence of clearing on
    their own — a private account or a genuine CAPTCHA/403 is a real,
    persistent state about that specific account, not a session-wide soft
    block. These must NOT be swept into the same transient treatment."""

    @pytest.mark.parametrize("exc", [
        AuthRequiredError("plain 401, no require_login marker"),
        BlockedError("403 / challenge"),
    ])
    def test_stays_terminal(self, exc):
        fetcher = _FakeFetcher(exc)
        result = crawl_account_feed(fetcher, "acc", "123", _window())

        assert result.transient_failure is False
        assert result.stop_reason == "access_denied"

    def test_not_found_stays_terminal(self):
        fetcher = _FakeFetcher(NotFoundError("404"))
        result = crawl_account_feed(fetcher, "acc", "123", _window())

        assert result.transient_failure is False
        assert result.stop_reason == "not_found"


class TestTransportTimeoutStillTransient:
    """The original case this mechanism was built for must keep working
    unchanged alongside the new EndpointLoginWalled path."""

    def test_transient_error_sets_transient_failure(self):
        fetcher = _FakeFetcher(TransientError("connection timed out"))
        result = crawl_account_feed(fetcher, "acc", "123", _window())

        assert result.transient_failure is True
        assert result.stop_reason == "fetch_failed"
