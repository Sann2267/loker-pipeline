"""End-to-end pipeline behaviour against saved payloads (no network)."""

from __future__ import annotations

import pytest

from src.models.job_post import JobPost
from src.pipeline import Pipeline
from src.scraper.discovery import Account
from src.scraper.parser import parse_feed_page
from src.utils.dates import DateWindow
from src.utils.retry import (
    AuthRequiredError,
    NotFoundError,
    RateLimited,
    TransientError,
    classify_response,
    retry_call,
)


@pytest.fixture()
def account():
    return Account(username="infolokerbandung", province="Jawa Barat",
                   user_id="3014247243", full_name="Info Loker Bandung",
                   followers=539755, origin="seed")


@pytest.fixture()
def pipeline(cfg):
    p = Pipeline(cfg)
    yield p
    p.close()


class TestProcessPost:
    def test_produces_a_valid_record(self, pipeline, feed_page, account):
        posts, _, _ = parse_feed_page(feed_page)
        record = pipeline.process_post(posts[0], account)
        assert isinstance(record, JobPost)
        assert record.post_id == posts[0].pk
        assert record.post_url.startswith("https://www.instagram.com/p/")
        assert record.published_at.endswith("Z")
        assert record.scraped_at.endswith("Z")
        assert record.source == "instagram"

    def test_all_fixture_posts_process(self, pipeline, feed_page, account):
        posts, _, _ = parse_feed_page(feed_page)
        records = [pipeline.process_post(p, account) for p in posts]
        assert all(r is not None for r in records)
        assert len(records) == 12

    def test_most_posts_classify_as_jobs(self, pipeline, feed_page, account):
        posts, _, _ = parse_feed_page(feed_page)
        records = [pipeline.process_post(p, account) for p in posts]
        assert sum(1 for r in records if r.is_job_post) >= 9

    def test_province_is_detected(self, pipeline, feed_page, account):
        posts, _, _ = parse_feed_page(feed_page)
        records = [pipeline.process_post(p, account) for p in posts]
        detected = [r.province for r in records if r.province]
        assert detected and all(p == "Jawa Barat" for p in detected)

    def test_hashtags_and_images_carried_through(self, pipeline, feed_page, account):
        posts, _, _ = parse_feed_page(feed_page)
        records = [pipeline.process_post(p, account) for p in posts]
        assert any(r.hashtags for r in records)
        assert all(r.image_urls for r in records)

    def test_ocr_disabled_leaves_raw_text_null_and_urls_intact(self, pipeline, feed_page, account):
        """With OCR off the post must still be usable — the spec's degrade path."""
        posts, _, _ = parse_feed_page(feed_page)
        record = pipeline.process_post(posts[0], account)
        assert record.image_ocr_text is None
        assert record.ocr_status == "disabled"
        assert record.post_url and record.image_urls

    def test_nothing_is_fabricated(self, pipeline, feed_page, account):
        """Unextractable fields must be null, never invented."""
        posts, _, _ = parse_feed_page(feed_page)
        for record in (pipeline.process_post(p, account) for p in posts):
            for name in ("job_title", "company_name", "salary", "requirements"):
                value = getattr(record, name)
                assert value is None or (isinstance(value, str) and value.strip())

    def test_timestamps_are_both_utc_and_local(self, pipeline, feed_page, account):
        posts, _, _ = parse_feed_page(feed_page)
        record = pipeline.process_post(posts[0], account)
        assert record.published_at.endswith("Z")
        assert "+0700" in record.published_at_local


class TestDateFiltering:
    def test_window_excludes_out_of_range_posts(self, feed_page):
        posts, _, _ = parse_feed_page(feed_page)
        window = DateWindow.from_config("2026-08-09", "2026-08-11", "Asia/Jakarta")
        kept = [p for p in posts if window.contains(p.published_at)]
        assert 0 < len(kept) < len(posts)

    def test_a_narrow_past_window_keeps_nothing(self, feed_page):
        posts, _, _ = parse_feed_page(feed_page)
        window = DateWindow.from_config("2020-01-01", "2020-01-02", "Asia/Jakarta")
        assert not [p for p in posts if window.contains(p.published_at)]

    def test_reverse_chronological_ordering_holds(self, feed_page):
        """The early-cutoff optimisation depends on this property."""
        posts, _, _ = parse_feed_page(feed_page)
        stamps = [p.published_at for p in posts]
        assert stamps == sorted(stamps, reverse=True)


class TestDeduplicationInPipeline:
    def test_same_page_twice_yields_no_new_records(self, pipeline, feed_page, account):
        posts, _, _ = parse_feed_page(feed_page)
        first = [r for p in posts if not pipeline.dedup.is_duplicate(
            (r := pipeline.process_post(p, account)).model_dump())]
        second = [r for p in posts if not pipeline.dedup.is_duplicate(
            (r := pipeline.process_post(p, account)).model_dump())]
        assert len(first) == 12
        assert second == []


class TestResponseClassification:
    @pytest.mark.parametrize("status,body,ctype,expected", [
        (200, b'{"items":[]}', "application/json", "ok"),
        (200, b"", "application/json", "retry"),
        (200, b"<!DOCTYPE html>", "application/json", "auth_required"),
        (301, b"", "text/html", "auth_required"),
        (302, b"", "text/html", "auth_required"),
        (401, b'{"message":"Server Error"}', "application/json", "auth_required"),
        (403, b"", "text/html", "blocked"),
        (404, b"", "text/html", "not_found"),
        (400, b'{"message":"..."}', "application/json", "not_found"),
        (429, b"", "text/html", "rate_limited"),
        (503, b"", "text/html", "retry"),
    ])
    def test_verdicts(self, status, body, ctype, expected):
        assert classify_response(status, body, ctype) == expected

    def test_challenge_marker_on_a_200_is_blocked(self):
        assert classify_response(200, b'{"checkpoint_required":true}', "application/json") == "blocked"


class TestCircuitBreaker:
    """process_province: a transient (network-timeout) account failure must not
    be checkpointed as done, and enough of them in a row must stop the run
    instead of retrying a pattern that, per recon/README.md §7, never self-clears
    mid-run."""

    def _accounts(self, n: int) -> list[Account]:
        return [
            Account(username=f"acc{i}", province="Jawa Barat", user_id=str(i),
                    full_name=f"Acc {i}", followers=1000, origin="seed")
            for i in range(n)
        ]

    def _wire(self, pipeline, monkeypatch, accounts, threshold):
        """Common setup, with the breaker threshold stated EXPLICITLY.

        These tests used to inherit the threshold from config/settings.yaml,
        which meant changing that default (2 -> 1, on 2026-08-17) broke them for
        no behavioural reason. The threshold under test now lives in the test.
        """
        pipeline.cfg.scraper["consecutive_transient_failures_before_stop"] = threshold
        # The probe's verdict decides whether the breaker may be overruled, so
        # these tests state it: "test-probe" reads as "the homepage did NOT
        # answer", i.e. the old unconditional stop. See the reprieve tests.
        pipeline.cfg.scraper.setdefault("transport_block_reprieves", 2)
        monkeypatch.setattr(pipeline.discovery, "discover", lambda province, **kw: accounts)
        monkeypatch.setattr(pipeline, "_diagnose_transport_block", lambda: "test-probe")
        monkeypatch.setattr("src.pipeline.time.sleep", lambda s: None)

    def test_transient_failures_skip_checkpoint_and_trip_the_breaker(self, pipeline, monkeypatch):
        accounts = self._accounts(4)
        self._wire(pipeline, monkeypatch, accounts, threshold=2)

        calls: list[str] = []

        def fake_process_account(account, province):
            calls.append(account.username)
            return [], True  # every account fails transiently

        monkeypatch.setattr(pipeline, "process_account", fake_process_account)

        records = pipeline.process_province("Jawa Barat")

        assert records == []
        # threshold 2 -> stops after acc0, acc1 fail; acc2/acc3 never attempted.
        assert calls == ["acc0", "acc1"]
        for account in accounts:
            assert not pipeline.checkpoint.is_done("Jawa Barat", account.username)

    def test_threshold_of_one_stops_after_a_single_transient_failure(self, pipeline, monkeypatch):
        """The shipped default since 2026-08-17.

        Measured that day: when Instagram throttles this IP it blackholes every
        subsequent request (172/172 timeouts burned the full ceiling, none ever
        answered late), so the second account only buys another wasted timeout.
        """
        accounts = self._accounts(4)
        self._wire(pipeline, monkeypatch, accounts, threshold=1)

        calls: list[str] = []
        monkeypatch.setattr(pipeline, "process_account",
                             lambda account, province: (calls.append(account.username), ([], True))[1])

        pipeline.process_province("Jawa Barat")

        assert calls == ["acc0"]
        assert pipeline._transport_blocked

    def test_a_success_resets_the_breaker_and_is_checkpointed(self, pipeline, monkeypatch):
        accounts = self._accounts(3)
        self._wire(pipeline, monkeypatch, accounts, threshold=2)

        outcomes = {"acc0": ([], True), "acc1": ([], False), "acc2": ([], True)}
        monkeypatch.setattr(pipeline, "process_account",
                             lambda account, province: outcomes[account.username])

        pipeline.process_province("Jawa Barat")

        assert not pipeline.checkpoint.is_done("Jawa Barat", "acc0")
        assert pipeline.checkpoint.is_done("Jawa Barat", "acc1")
        # acc2 is a single transient failure after the counter reset — one
        # alone must not trip a threshold of 2.
        assert not pipeline.checkpoint.is_done("Jawa Barat", "acc2")

    def test_a_tripped_breaker_is_reported_on_the_result(self, pipeline, monkeypatch):
        """PipelineResult.transport_blocked is what src/main.py turns into exit
        code 4, which is in turn what scripts/scrape_all.sh keys on to defer the
        province. If this stops being set, a partial scrape silently reports
        success — the exact failure that cut a 38-province batch short on
        2026-08-17 with nothing on the command line to show for it.
        """
        accounts = self._accounts(2)
        self._wire(pipeline, monkeypatch, accounts, threshold=1)
        monkeypatch.setattr(pipeline, "process_account", lambda account, province: ([], True))
        monkeypatch.setattr(pipeline, "check_compliance", lambda: None)
        monkeypatch.setattr(pipeline.fetcher, "warm_up", lambda: None)

        result = pipeline.run()

        assert result.transport_blocked is True

    def test_a_clean_run_is_not_reported_as_blocked(self, pipeline, monkeypatch):
        accounts = self._accounts(2)
        self._wire(pipeline, monkeypatch, accounts, threshold=1)
        monkeypatch.setattr(pipeline, "process_account", lambda account, province: ([], False))
        monkeypatch.setattr(pipeline, "check_compliance", lambda: None)
        monkeypatch.setattr(pipeline.fetcher, "warm_up", lambda: None)

        result = pipeline.run()

        assert result.transport_blocked is False


class TestRetryPolicy:
    def test_transient_errors_are_retried(self):
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise TransientError("boom")
            return "ok"

        assert retry_call(flaky, max_retries=3, sleep=lambda _: None) == "ok"
        assert calls["n"] == 3

    def test_retries_are_bounded(self):
        calls = {"n": 0}

        def always_fails():
            calls["n"] += 1
            raise TransientError("boom")

        with pytest.raises(TransientError):
            retry_call(always_fails, max_retries=2, sleep=lambda _: None)
        assert calls["n"] == 3  # initial + 2 retries

    @pytest.mark.parametrize("exc", [AuthRequiredError, NotFoundError])
    def test_terminal_errors_are_not_retried(self, exc):
        """We never retry our way past a login wall or a missing entity."""
        calls = {"n": 0}

        def fails():
            calls["n"] += 1
            raise exc("terminal")

        with pytest.raises(exc):
            retry_call(fails, max_retries=3, sleep=lambda _: None)
        assert calls["n"] == 1

    def test_rate_limit_is_retried(self):
        calls = {"n": 0}

        def limited():
            calls["n"] += 1
            if calls["n"] < 2:
                raise RateLimited("429")
            return "ok"

        assert retry_call(limited, max_retries=3,
                          retry_on=(TransientError, RateLimited),
                          sleep=lambda _: None) == "ok"


class TestEarlyCrossRunDedup:
    """A post already stored by an earlier run must be dropped before OCR.

    Cross-run dedup always worked, but it ran after process_post(), so a repeat
    of yesterday's vacancy still paid for its image downloads and OCR before
    being discarded. These lock in that the skip now happens off the feed
    payload alone.
    """

    def _raw(self, pk: str, code: str):
        from src.models.job_post import RawPost

        return RawPost(pk=pk, code=code, caption_text="Dibutuhkan Kasir", username="acc")

    def test_known_post_is_skipped_without_reaching_process_post(self, cfg, monkeypatch):
        from src.pipeline import Pipeline
        from src.scraper.discovery import Account
        from src.scraper.pagination import AccountCrawlResult

        pipeline = Pipeline(cfg)
        try:
            seen, fresh = self._raw("111", "AAA"), self._raw("222", "BBB")
            # As if an earlier run had already stored the first post.
            pipeline.dedup._seen.add("id:111")

            crawl = AccountCrawlResult(username="acc", user_id="1",
                                        posts=[seen, fresh], pages_fetched=1,
                                        stop_reason="date_cutoff")
            monkeypatch.setattr("src.pipeline.crawl_account_feed",
                                 lambda *a, **k: crawl)

            processed: list[str] = []

            def fake_process_post(raw, account, *, ocr_result=None):
                processed.append(raw.pk)
                return None  # not a job post; keeps the rest of the loop simple

            ocr_batched: list[list[str]] = []

            def fake_process_many(batch):
                ocr_batched.append([post_id for post_id, _urls, _job in batch])
                return {}

            monkeypatch.setattr(pipeline.ocr, "process_many", fake_process_many)

            monkeypatch.setattr(pipeline, "process_post", fake_process_post)
            monkeypatch.setattr("src.pipeline.time.sleep", lambda s: None)

            pipeline.process_account(Account("acc", "Bali", user_id="1"), "Bali")

            assert processed == ["222"], (
                "the already-seen post must be skipped before process_post, "
                "which is where image download and OCR happen"
            )
            assert pipeline.stats.duplicates_skipped_before_ocr == 1
            assert ocr_batched == [["222"]], (
                "the OCR batch must be built from the deduped survivors only — "
                "batching before the dedup filter would pay the whole image "
                "download and OCR cost for posts that are then discarded"
            )
        finally:
            pipeline.close()

    def test_dedup_key_is_available_from_the_feed_payload_alone(self, cfg):
        """The early check only works because post_id/post_url need no OCR."""
        from src.pipeline import Pipeline

        pipeline = Pipeline(cfg)
        try:
            key = pipeline.dedup.key_for(
                {"post_id": "999", "post_url": "https://www.instagram.com/p/XYZ/"}
            )
            assert key == "id:999"
            assert not key.startswith("hash:")
        finally:
            pipeline.close()


class TestBreakerReprieve:
    """2026-09-08: one blackholed account abandoned a whole province while the
    homepage answered fine on the same session and the next two provinces
    completed normally. The probe's verdict now decides."""

    def _accounts(self, n):
        return TestCircuitBreaker()._accounts(n)

    def _wire(self, pipeline, monkeypatch, accounts, threshold, probe):
        pipeline.cfg.scraper["consecutive_transient_failures_before_stop"] = threshold
        monkeypatch.setattr(pipeline.discovery, "discover", lambda province, **kw: accounts)
        monkeypatch.setattr(pipeline, "_diagnose_transport_block", lambda: probe)
        monkeypatch.setattr("src.pipeline.time.sleep", lambda s: None)

    def test_a_live_homepage_keeps_the_province_going(self, pipeline, monkeypatch):
        accounts = self._accounts(5)
        pipeline.cfg.scraper["transport_block_reprieves"] = 2
        self._wire(pipeline, monkeypatch, accounts, threshold=1,
                   probe="homepage answered fine on this same session — the failing surface is rationed")

        calls: list[str] = []

        def process(account, province):
            calls.append(account.username)
            return [], account.username in ("acc0", "acc2")   # two isolated failures

        monkeypatch.setattr(pipeline, "process_account", process)
        pipeline.process_province("Jawa Barat")

        assert calls == ["acc0", "acc1", "acc2", "acc3", "acc4"], "every account was still tried"
        assert not pipeline._transport_blocked
        assert pipeline.stats.transport_reprieves == 2

    def test_reprieves_run_out_and_the_province_still_stops(self, pipeline, monkeypatch):
        accounts = self._accounts(6)
        pipeline.cfg.scraper["transport_block_reprieves"] = 1
        self._wire(pipeline, monkeypatch, accounts, threshold=1, probe="homepage answered fine on this same session")

        calls: list[str] = []
        monkeypatch.setattr(pipeline, "process_account",
                            lambda account, province: (calls.append(account.username), ([], True))[1])
        pipeline.process_province("Jawa Barat")

        # acc0 fails -> reprieve; acc1 fails -> no reprieve left -> stop.
        assert calls == ["acc0", "acc1"]
        assert pipeline._transport_blocked and pipeline.stats.transport_reprieves == 1

    def test_a_dead_homepage_stops_immediately_as_before(self, pipeline, monkeypatch):
        accounts = self._accounts(4)
        pipeline.cfg.scraper["transport_block_reprieves"] = 2
        self._wire(pipeline, monkeypatch, accounts, threshold=1,
                   probe="homepage ALSO failed (TransientError) — looks like a session/IP-wide block")

        calls: list[str] = []
        monkeypatch.setattr(pipeline, "process_account",
                            lambda account, province: (calls.append(account.username), ([], True))[1])
        pipeline.process_province("Jawa Barat")

        assert calls == ["acc0"] and pipeline._transport_blocked
        assert pipeline.stats.transport_reprieves == 0


def test_checkpointed_accounts_are_not_re_verified(pipeline, monkeypatch):
    """A deferred pass re-runs the whole province; verifying an account it
    already crawled costs a full ~800KB profile page for nothing."""
    seen: list[str] = []

    def fake_verify(username, province, origin="seed"):
        seen.append(username)
        return None

    monkeypatch.setattr(pipeline.discovery, "verify", fake_verify)
    monkeypatch.setattr(pipeline.discovery, "_seed_usernames", lambda province: ["a", "b", "c"])
    pipeline.checkpoint.mark_done("Jawa Barat", "b")
    pipeline.discovery.discover("Jawa Barat", is_done=lambda u: pipeline.checkpoint.is_done("Jawa Barat", u))
    assert seen == ["a", "c"], "the checkpointed account was not fetched again"
