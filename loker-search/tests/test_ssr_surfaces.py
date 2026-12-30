"""The signed-out profile + post-page surfaces that replaced feed/user.

Fixtures are the real Relay preloads captured 2026-09-05 from
@infolokerbandung (tests/fixtures/ssr_profile_posts.json, trimmed to three
nodes; tests/fixtures/ssr_post_page.json, trimmed to two carousel children).
"""

from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

import pytest

from src.models.job_post import RawPost
from src.scraper.discovery import Account
from src.scraper.pagination import AccountCrawlResult, crawl_account_profile
from src.scraper.parser import (
    parse_post_page_html,
    parse_profile_html,
    parse_profile_posts_html,
)
from src.utils.dates import DateWindow
from src.utils.logging import RunStats
from src.utils.retry import (
    AuthRequiredError,
    EndpointLoginWalled,
    NotFoundError,
    TransientError,
    UnexpectedShape,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _wrap(block: dict) -> str:
    """Embed a preload the way the live page does: JSON inside a <script>."""
    # Compact separators, like the live page; the parser tolerates either.
    return (
        '<html><head><meta property="og:title" content="X (@x)" /></head><body>'
        '<script type="application/json" data-sjs>'
        + json.dumps({"require": [["ScheduledServerJS", "handle", None, [{"__bbox": {"result": block}}]]]},
                     separators=(",", ":"))
        + "</script></body></html>"
    )


@pytest.fixture(scope="module")
def profile_block() -> dict:
    return json.loads((FIXTURES / "ssr_profile_posts.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def post_block() -> dict:
    return json.loads((FIXTURES / "ssr_post_page.json").read_text(encoding="utf-8"))


def _window(start="2026-09-01", end="2026-09-06") -> DateWindow:
    return DateWindow(
        start=_dt.datetime.fromisoformat(start).replace(tzinfo=_dt.timezone.utc),
        end=_dt.datetime.fromisoformat(end).replace(tzinfo=_dt.timezone.utc),
    )


# ---------------------------------------------------------------- parser ----

class TestParseProfilePosts:
    def test_reads_every_embedded_node(self, profile_block):
        posts, cursor = parse_profile_posts_html(_wrap(profile_block))
        assert len(posts) == 3
        assert cursor, "has_next_page was true, so the cursor is recorded"
        for p in posts:
            assert p.surface == "profile"
            assert p.needs_detail is True
            assert p.pk.isdigit() and p.code
            assert p.username == "infolokerbandung" and p.user_pk == "3014247243"

    def test_media_types_are_ints_and_typenames_agree(self, profile_block):
        posts, _ = parse_profile_posts_html(_wrap(profile_block))
        by_code = {p.code: p for p in posts}
        assert by_code["Dc5iVzejzqO"].media_type == 8      # XIGPolarisCarouselMedia
        assert by_code["Dc3Q8M1vAVx"].media_type == 2      # XIGPolarisVideoMedia
        assert by_code["Dc3Q8M1vAVx"].product_type == "clips"

    def test_date_comes_from_the_accessibility_caption(self, profile_block):
        posts, _ = parse_profile_posts_html(_wrap(profile_block))
        p = next(p for p in posts if p.code == "Dc5iVzejzqO")
        # "Photo by ... on September 05, 2026." -> noon UTC that day
        assert p.published_at == _dt.datetime(2026, 9, 5, 12, 0, tzinfo=_dt.timezone.utc)
        assert p.taken_at is None, "the profile node carries no timestamp"

    def test_cover_image_only(self, profile_block):
        posts, _ = parse_profile_posts_html(_wrap(profile_block))
        p = next(p for p in posts if p.code == "Dc5iVzejzqO")
        assert len(p.image_urls) == 1 and p.image_urls[0].startswith("https://")

    def test_page_without_the_preload_is_empty_not_an_error(self):
        posts, cursor = parse_profile_posts_html("<html><body>nothing here</body></html>")
        assert posts == [] and cursor is None

    def test_the_profile_header_preload_is_skipped(self, profile_block):
        """The page embeds two xig_user_by_username objects; only the posts
        tab carries the timeline. The header one must not short-circuit."""
        header = {"data": {"xig_user_by_username": {"pk": "3014247243", "follower_count": 1}}}
        page = _wrap(header) + _wrap(profile_block)
        posts, _ = parse_profile_posts_html(page)
        assert len(posts) == 3

    def test_parse_profile_html_carries_the_posts_along(self, profile_block):
        page = (
            '<html><head><meta property="og:title" content="Info Loker Bandung (@infolokerbandung)" />'
            '<meta property="og:description" content="539K Followers, 1 Following, 3,392 Posts" /></head>'
            '<body>"profilePage_3014247243" "follower_count":539755 "media_count":3392 "is_private":false'
            + _wrap(profile_block)
            + "</body></html>"
        )
        profile = parse_profile_html(page, "infolokerbandung")
        assert profile["user_id"] == "3014247243"
        assert len(profile["inline_posts"]) == 3
        assert profile["posts_cursor"]


class TestParsePostPage:
    def test_full_node(self, post_block):
        p = parse_post_page_html(_wrap(post_block), "Dc5iVzejzqO")
        assert p.surface == "post_page" and p.needs_detail is False
        assert p.pk == "3979362777722469006" and p.code == "Dc5iVzejzqO"
        assert p.taken_at == 1788597001
        assert p.published_at == _dt.datetime.fromtimestamp(1788597001, tz=_dt.timezone.utc)
        assert p.published_at.date() == _dt.date(2026, 9, 5)
        assert p.media_type == 8 and p.product_type == "carousel_container"
        assert p.like_count == 150 and p.comment_count == 2
        assert p.username == "infolokerbandung" and p.full_name == "Info Loker Bandung #ILB 💙"
        assert p.caption_text and "CASHIER" in p.caption_text

    def test_one_image_per_carousel_slide(self, post_block):
        p = parse_post_page_html(_wrap(post_block), "Dc5iVzejzqO")
        assert len(p.image_urls) == 2, "two children in the trimmed fixture"
        assert len(set(p.image_urls)) == 2

    def test_the_original_candidate_is_chosen_over_resized_copies(self, post_block):
        import re

        p = parse_post_page_html(_wrap(post_block), "Dc5iVzejzqO")
        # Candidates carry no width. The original has no p720x720-style
        # resize segment in its URL; the copies do. The original must win.
        for url in p.image_urls:
            assert not re.search(r"[sp]\d{3,4}x\d{3,4}", url), url

    def test_gated_post_is_auth_required_not_a_shape_error(self, post_block):
        gated = json.loads(json.dumps(post_block))
        gated["data"]["xig_polaris_media"]["if_not_gated_logged_out"] = None
        gated["data"]["xig_polaris_media"]["gating_ruling"] = "LOGIN_REQUIRED"
        with pytest.raises(AuthRequiredError):
            parse_post_page_html(_wrap(gated), "Dc5iVzejzqO")

    def test_missing_preload_fails_loud(self):
        with pytest.raises(UnexpectedShape):
            parse_post_page_html("<html><body>just a shell</body></html>", "abc")

    def test_not_found_shell(self):
        with pytest.raises(NotFoundError):
            parse_post_page_html("<html><body>PolarisErrorRoot</body></html>", "abc")


# ------------------------------------------------------------ pagination ----

class _FakeFetcher:
    """get_html serves a post page per code, or raises what it was told to."""

    def __init__(self, post_block: dict, raises: Exception | None = None):
        self.page = _wrap(post_block)
        self.raises = raises
        self.calls: list[str] = []

    def get_html(self, url, *, referer=None, label="GET-html", max_retries=None):
        self.calls.append(url)
        if self.raises:
            raise self.raises
        return self.page


def _hint(code: str, day: int, pk: str = "1") -> RawPost:
    return RawPost(
        pk=pk, code=code, surface="profile", needs_detail=True,
        published_at=_dt.datetime(2026, 9, day, 12, 0, tzinfo=_dt.timezone.utc),
    )


class TestCrawlAccountProfile:
    def test_reads_in_window_posts_from_their_post_pages(self, post_block):
        fetcher = _FakeFetcher(post_block)
        stats = RunStats()
        result = crawl_account_profile(
            fetcher, "infolokerbandung", "3014247243", _window(),
            inline_posts=[_hint("Dc5iVzejzqO", 5, pk="3979362777722469006")], stats=stats,
        )
        assert len(result.posts) == 1
        assert result.posts[0].taken_at == 1788597001, "the post page's timestamp wins"
        assert len(result.posts[0].image_urls) == 2
        assert result.pages_fetched == 1 and stats.post_pages_fetched == 1
        assert result.stop_reason == "profile_surface_exhausted"
        assert result.transient_failure is False

    def test_date_gate_skips_old_posts_without_a_request(self, post_block):
        fetcher = _FakeFetcher(post_block)
        stats = RunStats()
        old = RawPost(pk="9", code="old", surface="profile", needs_detail=True,
                      published_at=_dt.datetime(2026, 8, 20, 12, 0, tzinfo=_dt.timezone.utc))
        result = crawl_account_profile(
            fetcher, "acc", "1", _window(start="2026-09-01", end="2026-09-06"),
            inline_posts=[old], stats=stats,
        )
        assert result.posts == [] and fetcher.calls == []
        assert stats.posts_out_of_range_old == 1

    def test_date_gate_has_a_day_of_tolerance(self, post_block):
        """A post whose caption names the day BEFORE the window start is still
        fetched: the accessibility date has no time and no zone, so "September
        04" can be any instant from Sep 3 12:00 UTC to Sep 5 12:00 UTC. The
        post page's real timestamp (Sep 5 08:30 UTC here) then decides."""
        fetcher = _FakeFetcher(post_block)
        result = crawl_account_profile(
            fetcher, "acc", "1", _window(start="2026-09-05T08:00:00", end="2026-09-06"),
            inline_posts=[_hint("Dc5iVzejzqO", 4, pk="3979362777722469006")],
        )
        assert fetcher.calls, "fetched despite the hint day being before the window start"
        assert len(result.posts) == 1

    def test_date_gate_still_drops_a_clearly_older_post(self, post_block):
        fetcher = _FakeFetcher(post_block)
        result = crawl_account_profile(
            fetcher, "acc", "1", _window(start="2026-09-05T08:00:00", end="2026-09-06"),
            inline_posts=[_hint("Dc5iVzejzqO", 3, pk="3979362777722469006")],  # Sep 3: > 1 day out
        )
        assert fetcher.calls == [] and result.posts == []

    def test_known_gate_skips_the_fetch(self, post_block):
        fetcher = _FakeFetcher(post_block)
        stats = RunStats()
        result = crawl_account_profile(
            fetcher, "acc", "1", _window(),
            inline_posts=[_hint("Dc5iVzejzqO", 5, pk="3979362777722469006")],
            is_known=lambda raw: raw.pk == "3979362777722469006", stats=stats,
        )
        assert result.posts == [] and fetcher.calls == []
        assert stats.post_pages_skipped_known == 1
        assert stats.duplicates_skipped_before_ocr == 1

    def test_login_wall_on_the_post_page_is_transient(self, post_block):
        fetcher = _FakeFetcher(post_block, raises=EndpointLoginWalled("require_login"))
        result = crawl_account_profile(
            fetcher, "acc", "1", _window(), inline_posts=[_hint("Dc5iVzejzqO", 5)],
        )
        assert result.transient_failure is True
        assert result.stop_reason == "login_walled_transient"

    def test_one_hung_post_page_is_skipped_not_fatal(self, post_block):
        """2026-09-05: one 8 s / 0-byte timeout after ~40 good requests must not
        abandon an account, let alone a province."""

        class Flaky(_FakeFetcher):
            def get_html(self, url, **kw):
                self.calls.append(url)
                if len(self.calls) == 1:
                    raise TransientError("timeout")
                return self.page

        fetcher = Flaky(post_block)
        stats = RunStats()
        result = crawl_account_profile(
            fetcher, "acc", "1", _window(),
            inline_posts=[_hint("hung", 5, pk="1"), _hint("Dc5iVzejzqO", 5, pk="3979362777722469006")],
            stats=stats,
        )
        assert result.transient_failure is False
        assert len(result.posts) == 1, "the post after the hung one was still read"
        assert stats.errors.get("TransientError") == 1

    def test_consecutive_hung_pages_stop_the_account_as_transient(self, post_block):
        """The tolerance is stated here, not inherited from settings.yaml: it was
        raised 2 -> 4 on 2026-09-08 and this test is about the mechanism."""
        fetcher = _FakeFetcher(post_block, raises=TransientError("timeout"))
        hints = [_hint(c, 5, pk=str(i)) for i, c in enumerate("abcde")]
        result = crawl_account_profile(fetcher, "acc", "1", _window(), inline_posts=hints, max_timeouts=2)
        assert result.transient_failure is True and result.stop_reason == "fetch_failed"
        assert len(fetcher.calls) == 2, "stopped at the second hang, the third was never tried"

    def test_the_default_tolerates_a_couple_of_blackholed_pages(self, post_block):
        fetcher = _FakeFetcher(post_block, raises=TransientError("timeout"))
        hints = [_hint(c, 5, pk=str(i)) for i, c in enumerate("abcde")]
        result = crawl_account_profile(fetcher, "acc", "1", _window(), inline_posts=hints)
        assert len(fetcher.calls) == 4, "the default (4) is what stops it, not 2"
        assert result.transient_failure is True

    def test_gated_or_deleted_post_skips_just_that_post(self, post_block):
        for exc in (AuthRequiredError("gated"), NotFoundError("gone")):
            fetcher = _FakeFetcher(post_block, raises=exc)
            result = crawl_account_profile(fetcher, "acc", "1", _window(), inline_posts=[_hint("x", 5)])
            assert result.posts == [] and result.transient_failure is False

    def test_profile_with_posts_but_no_preload_fails_loud(self, post_block):
        with pytest.raises(UnexpectedShape):
            crawl_account_profile(
                _FakeFetcher(post_block), "acc", "1", _window(),
                inline_posts=[], posts_total=3392, is_private=False,
            )

    def test_empty_or_private_profile_is_just_empty(self, post_block):
        r = crawl_account_profile(_FakeFetcher(post_block), "acc", "1", _window(), inline_posts=[], posts_total=0)
        assert r.stop_reason == "empty_profile" and r.posts == []
        r = crawl_account_profile(_FakeFetcher(post_block), "acc", "1", _window(), inline_posts=[], posts_total=50, is_private=True)
        assert r.stop_reason == "empty_profile"


# -------------------------------------------------------------- pipeline ----

class TestPipelineSurfaceSwitch:
    """A login-walled feed/user flips the run to the profile surface once."""

    @pytest.fixture()
    def pipeline(self, cfg):
        from src.pipeline import Pipeline

        p = Pipeline(cfg)
        yield p
        p.close()

    def _account(self, name: str) -> Account:
        return Account(username=name, province="Jawa Barat", user_id="1", full_name=name,
                       followers=1000, origin="seed", posts_total=10,
                       inline_posts=[_hint("c1", 5, pk="1")])

    def test_falls_back_and_remembers(self, pipeline, monkeypatch):
        feed_calls: list[str] = []
        profile_calls: list[str] = []

        def fake_feed(fetcher, username, user_id, window, **kw):
            feed_calls.append(username)
            return AccountCrawlResult(username=username, user_id=user_id,
                                      stop_reason="login_walled_transient",
                                      error="EndpointLoginWalled: x", transient_failure=True)

        def fake_profile(fetcher, username, user_id, window, **kw):
            profile_calls.append(username)
            # Bound methods are fresh objects on every access: compare, don't `is`.
            assert kw["is_known"] == pipeline._is_known_post
            return AccountCrawlResult(username=username, user_id=user_id, stop_reason="profile_surface_exhausted")

        monkeypatch.setattr("src.pipeline.crawl_account_feed", fake_feed)
        monkeypatch.setattr("src.pipeline.crawl_account_profile", fake_profile)

        first = pipeline._crawl_account(self._account("a"))
        second = pipeline._crawl_account(self._account("b"))

        assert first.stop_reason == "profile_surface_exhausted", "the walled feed result never surfaces"
        assert first.transient_failure is False, "so the breaker does not trip on a login wall"
        assert pipeline._feed_walled is True
        assert feed_calls == ["a"], "the second account never pays for the 401"
        assert profile_calls == ["a", "b"]
        assert pipeline.stats.surface_fallbacks == 1

    def test_post_surface_feed_disables_the_fallback(self, pipeline, monkeypatch):
        pipeline.cfg.scraper["post_surface"] = "feed"
        monkeypatch.setattr("src.pipeline.crawl_account_feed", lambda *a, **k: AccountCrawlResult(
            username="a", user_id="1", stop_reason="login_walled_transient", transient_failure=True))
        monkeypatch.setattr("src.pipeline.crawl_account_profile",
                            lambda *a, **k: pytest.fail("profile surface must not be used"))
        result = pipeline._crawl_account(self._account("a"))
        assert result.transient_failure is True and pipeline._feed_walled is False

    def test_post_surface_profile_skips_the_feed(self, pipeline, monkeypatch):
        pipeline.cfg.scraper["post_surface"] = "profile"
        monkeypatch.setattr("src.pipeline.crawl_account_feed",
                            lambda *a, **k: pytest.fail("feed must not be called"))
        monkeypatch.setattr("src.pipeline.crawl_account_profile",
                            lambda *a, **k: AccountCrawlResult(username="a", user_id="1", stop_reason="profile_surface_exhausted"))
        assert pipeline._crawl_account(self._account("a")).stop_reason == "profile_surface_exhausted"

    def test_is_known_post_registers_nothing(self, pipeline):
        raw = RawPost(pk="424242", code="zzz")
        assert pipeline._is_known_post(raw) is False
        # Still unseen: the real dedup pass must be the first to register it.
        assert pipeline.dedup.is_duplicate({"post_id": "424242", "post_url": raw.post_url}) is False
        assert pipeline._is_known_post(raw) is True


class _PerCodeFetcher:
    """get_html serves a different page per post code; '' means a page without the preload."""

    def __init__(self, post_block: dict, pages: dict[str, str]):
        self.good = _wrap(post_block)
        self.pages = pages
        self.calls: list[str] = []

    def get_html(self, url, *, referer=None, label="GET-html", max_retries=None):
        self.calls.append(url)
        code = url.rstrip("/").rsplit("/", 1)[-1]
        page = self.pages.get(code, "good")
        return self.good if page == "good" else "<html><body>variant without the media preload</body></html>" * 3


class TestOddPostPageIsSkippedNotFatal:
    """2026-09-07: one post page without xig_polaris_media aborted a 38-province batch."""

    def test_one_page_without_preload_is_skipped_and_the_run_continues(self, post_block, tmp_path, monkeypatch):
        monkeypatch.setattr("src.scraper.pagination._keep_page_for_diagnosis", lambda page, u, c: "kept")
        fetcher = _PerCodeFetcher(post_block, {"odd": "bad"})
        stats = RunStats()
        result = crawl_account_profile(
            fetcher, "acc", "1", _window(),
            inline_posts=[_hint("odd", 5, pk="9"), _hint("Dc5iVzejzqO", 5, pk="3979362777722469006")], stats=stats,
        )
        assert len(result.posts) == 1 and result.transient_failure is False
        assert stats.parse_failures == 1 and stats.errors.get("UnexpectedShape") == 1
        assert result.stop_reason == "profile_surface_exhausted"

    def test_three_in_a_row_still_fail_loud(self, post_block, monkeypatch):
        monkeypatch.setattr("src.scraper.pagination._keep_page_for_diagnosis", lambda page, u, c: "kept")
        fetcher = _PerCodeFetcher(post_block, {"a": "bad", "b": "bad", "c": "bad"})
        with pytest.raises(UnexpectedShape):
            crawl_account_profile(fetcher, "acc", "1", _window(),
                                  inline_posts=[_hint("a", 5, pk="1"), _hint("b", 5, pk="2"), _hint("c", 5, pk="3")])
        assert len(fetcher.calls) == 3

    def test_a_good_page_resets_the_streak(self, post_block, monkeypatch):
        monkeypatch.setattr("src.scraper.pagination._keep_page_for_diagnosis", lambda page, u, c: "kept")
        fetcher = _PerCodeFetcher(post_block, {"a": "bad", "b": "bad", "d": "bad", "e": "bad"})
        result = crawl_account_profile(
            fetcher, "acc", "1", _window(),
            inline_posts=[_hint("a", 5, pk="1"), _hint("b", 5, pk="2"), _hint("Dc5iVzejzqO", 5, pk="3979362777722469006"),
                          _hint("d", 5, pk="4"), _hint("e", 5, pk="5")],
        )
        assert len(result.posts) == 1
