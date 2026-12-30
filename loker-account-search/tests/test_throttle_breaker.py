"""Offline regression tests for the throttle circuit breaker.

These cover the exact failure mode observed live on 2026-08-11 (see
.ai/skills/instagram-volume-throttle/SKILL.md): Instagram's silent
request-volume tarpit, and the two bugs it exposed --
  1. a transient failure crashing the whole run, and
  2. a real account being recorded as a permanent rejection because the
     request that would have proved it exists never got answered.

Run: venv/bin/python3 -m pytest tests/ -q     (or: python3 tests/test_throttle_breaker.py)
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import load_config
from src.discovery import DiscoveryEngine, ThrottleStop
from src.fetcher import EndpointLoginWalled, NotFoundError, Stats, ThrottleSuspected
from src.models import Candidate

PROVINCE = "Lampung"

# Smallest page that the SSR parser accepts as a real profile: an id and an
# og:title. Mirrors the live shape measured 2026-08-12.
def fake_profile_page(username: str, user_id: str = "12345", private: bool = False) -> str:
    return (
        f'<html><head><meta property="og:title" content="Test ({username}) '
        f'&#x2022; Instagram photos and videos" />'
        f'<meta property="og:description" content="1,234 Followers, 5 Following, '
        f'67 Posts - See Instagram photos and videos" /></head>'
        f'<body>"profilePage_{user_id}" "full_name":"Test" '
        f'"biography":"loker {PROVINCE}" "follower_count":1234 "media_count":67 '
        f'"is_private":{str(private).lower()}</body></html>'
    )


class FakeFetcher:
    """Replays scripted outcomes.

    Profile resolution is now two calls (SSR page, then feed), so outcomes drive
    ``get_html`` -- the call that decides whether a candidate resolves at all --
    and the feed returns an empty-but-valid payload unless scripted otherwise.
    """

    def __init__(self, outcomes: list, feed_outcomes: list | None = None):
        self.outcomes = list(outcomes)
        self.feed_outcomes = list(feed_outcomes or [])
        self.stats = Stats()
        self.calls: list[str] = []
        self.feed_calls: list[str] = []

    def get_html(self, url, *, referer=None, label=""):
        self.calls.append(url.rstrip("/").rsplit("/", 1)[-1])
        self.stats.sent += 1
        outcome = self.outcomes.pop(0) if self.outcomes else NotFoundError("exhausted")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def get_json(self, url, *, username=None, label=""):
        self.feed_calls.append(username or url)
        self.stats.sent += 1
        if self.feed_outcomes:
            outcome = self.feed_outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return {"items": [], "status": "ok"}


def _candidate(username: str) -> Candidate:
    return Candidate(
        username=username, origin="template", matched_province=PROVINCE,
        matched_region="Bandar Lampung", source_query="test",
    )


def test_breaker_trips_after_consecutive_throttles():
    cfg = load_config()
    limit = cfg.settings["discovery"]["throttle_breaker_consecutive_failures"]
    fetcher = FakeFetcher([ThrottleSuspected("no response bytes")] * (limit + 2))
    engine = DiscoveryEngine(cfg, fetcher)  # type: ignore[arg-type]

    tripped = False
    for i in range(limit + 2):
        try:
            engine._fetch_and_cache(_candidate(f"lokertest{i}"))
        except ThrottleStop as stop:
            tripped = True
            assert stop.consecutive == limit, stop.consecutive
            break
    assert tripped, "breaker never tripped"
    # It must stop AT the limit, not keep grinding past it.
    assert len(fetcher.calls) == limit, fetcher.calls
    assert engine.throttled is True
    print(f"PASS breaker trips at exactly {limit} consecutive throttles")


def test_throttled_candidate_is_not_recorded_as_rejection():
    """The bug that cost a real account: a candidate we never got an answer for
    must stay UNKNOWN (retryable), never become a permanent 'does_not_exist'.
    """
    cfg = load_config()
    fetcher = FakeFetcher([ThrottleSuspected("no response bytes")])
    engine = DiscoveryEngine(cfg, fetcher)  # type: ignore[arg-type]

    engine._fetch_and_cache(_candidate("lokerlampungterkini"))

    assert engine.rejected == [], f"must not reject on transport failure: {engine.rejected}"
    assert "lokerlampungterkini" in engine.skipped_transient
    # Not left in _tried, so a later run retries it instead of skipping forever.
    assert "lokerlampungterkini" not in engine._tried
    print("PASS throttled candidate stays retryable, not rejected")


def test_real_notfound_does_reject_and_resets_breaker():
    """A genuine not-found IS a real answer: reject it, and treat it as proof
    the network path is healthy (breaker resets).
    """
    cfg = load_config()
    fetcher = FakeFetcher([
        ThrottleSuspected("no response bytes"),
        NotFoundError("404"),
        ThrottleSuspected("no response bytes"),
    ])
    engine = DiscoveryEngine(cfg, fetcher)  # type: ignore[arg-type]

    engine._fetch_and_cache(_candidate("a_throttled"))
    assert engine._consecutive_transient == 1
    engine._fetch_and_cache(_candidate("b_notfound"))
    assert engine._consecutive_transient == 0, "a real 404 must reset the breaker"
    engine._fetch_and_cache(_candidate("c_throttled"))
    assert engine._consecutive_transient == 1

    reasons = [r.rejection_reason for r in engine.rejected]
    assert reasons == ["does_not_exist"], reasons
    print("PASS real not-found rejects and resets the breaker")


def test_http_401_is_throttle_not_a_permanent_rejection():
    """A bare HTTP 401 stays the retryable throttle verdict.

    Measured live 2026-08-11: 0 of the first 331 candidates got a 401, then 228
    of the next 229 did -- and re-probing them later returned 404/404/404 plus
    one 200 EXISTS. Classifying 401 as auth_required had therefore permanently
    rejected a real account (@lokerbandarlampungupdate). It must be retryable.
    """
    from src.fetcher import classify

    assert classify(401, b'{"message":"..."}', "application/json") == "throttled"
    # A redirect to the login page IS a genuine auth wall -- must not regress.
    assert classify(302, b"", "text/html") == "auth_required"
    # And 403/404 keep their meanings.
    assert classify(403, b"", "text/html") == "blocked"
    assert classify(404, b"", "text/html") == "not_found"

    cfg = load_config()
    fetcher = FakeFetcher([ThrottleSuspected("HTTP 401 (throttled)")])
    engine = DiscoveryEngine(cfg, fetcher)  # type: ignore[arg-type]
    engine._fetch_and_cache(_candidate("lokerbandarlampungupdate"))
    assert engine.rejected == [], "a 401 must never become a rejection row"
    assert "lokerbandarlampungupdate" in engine.skipped_transient
    print("PASS HTTP 401 treated as throttle, stays retryable; 302 still auth_required")


def test_401_with_require_login_is_endpoint_wide_not_per_account():
    """The 2026-08-12 wall: 401 + require_login means the ENDPOINT is gone.

    Measured: identical across 9 TLS profiles, unchanged after 157 idle minutes,
    while /{username}/ and feed/user kept returning 200 on the same IP. It must
    stop the run rather than write one rejection row per candidate -- a subclass
    of AuthRequiredError, so the except-ordering in _fetch_and_cache is what is
    actually under test here.
    """
    from src.fetcher import classify

    walled = (b'{"message":"Please wait a few minutes before you try again.",'
              b'"require_login":true,"igweb_rollout":true,"status":"fail"}')
    assert classify(401, walled, "application/json") == "login_walled"

    cfg = load_config()
    fetcher = FakeFetcher([EndpointLoginWalled("HTTP 401 require_login")])
    engine = DiscoveryEngine(cfg, fetcher)  # type: ignore[arg-type]
    try:
        engine._fetch_and_cache(_candidate("lokerbandarlampung"))
    except ThrottleStop as stop:
        assert "login-walled" in str(stop)
        assert engine.rejected == [], "an endpoint-wide wall must not reject accounts"
        assert "lokerbandarlampung" not in engine._tried, "must stay retryable"
        print("PASS 401+require_login stops the run without blacklisting anyone")
        return
    raise AssertionError("a login-walled endpoint must stop the run")


def test_ssr_parser_only_rejects_on_a_positive_not_found_marker():
    """'no id in the page' must NEVER be enough to call an account absent.

    Instagram serves HTTP 200 for a missing username, so the parser cannot lean
    on the status code. If a future SSR change hides the id, the safe failure is
    a loud UnexpectedShape -- not silently wiping out every real account.
    """
    from src.profile import UnexpectedShape, parse_profile_html

    facts = parse_profile_html(fake_profile_page("lokertest", "9988"), "lokertest")
    assert facts.user_id == "9988"
    assert facts.followers == 1234 and facts.posts_total == 67
    assert facts.biography and "loker" in facts.biography

    # Real not-found shell: no id, carries Instagram's error marker.
    try:
        parse_profile_html("<html><body>PolarisErrorRoot</body></html>", "nope")
        raise AssertionError("expected NotFoundError")
    except NotFoundError:
        pass

    # Looks like a profile (og:title) but the id vanished => shape change.
    try:
        parse_profile_html(
            '<html><meta property="og:title" content="X (@x)" /><body>x</body></html>', "x")
        raise AssertionError("expected UnexpectedShape")
    except UnexpectedShape:
        pass
    print("PASS SSR parser rejects only on a positive marker, else fails loud")


def test_request_cap_stops_preventively():
    cfg = load_config()
    cap = cfg.settings["discovery"]["max_requests_per_run"]
    fetcher = FakeFetcher([])
    fetcher.stats.sent = cap
    engine = DiscoveryEngine(cfg, fetcher)  # type: ignore[arg-type]
    try:
        engine._check_request_cap()
    except ThrottleStop as stop:
        assert "cap" in str(stop)
        print(f"PASS request cap ({cap}) stops preventively")
        return
    raise AssertionError("cap did not stop the run")


if __name__ == "__main__":
    test_breaker_trips_after_consecutive_throttles()
    test_throttled_candidate_is_not_recorded_as_rejection()
    test_real_notfound_does_reject_and_resets_breaker()
    test_http_401_is_throttle_not_a_permanent_rejection()
    test_401_with_require_login_is_endpoint_wide_not_per_account()
    test_ssr_parser_only_rejects_on_a_positive_not_found_marker()
    test_request_cap_stops_preventively()
    print("\nall throttle-breaker tests passed")
