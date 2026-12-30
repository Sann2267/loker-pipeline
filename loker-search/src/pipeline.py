"""Pipeline orchestrator.

Wires the independent stages together in one place:

    DISCOVERY → FETCH → PARSE → DATE FILTER → CLASSIFY → OCR
              → NORMALIZE → LOCATE → DEDUPE → STORE

Each stage lives in its own module and is swappable; this file owns only the
ordering, the counters, and the per-input error boundary. Per
``.ai/conventions/error-handling.md``: recoverable failures are recorded and the
loop continues, while ``UnexpectedShape`` (upstream schema drift) propagates and
fails the run loudly.
"""

from __future__ import annotations

import datetime as _dt
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from .config import Config
from .extraction.caption import CaptionExtractor
from .extraction.contact import ContactExtractor
from .extraction.job import JobClassifier
from .extraction.location import LocationDetector
from .extraction import hashtags as hashtag_utils
from .extraction import timestamp as ts_utils
from .models.job_post import JobPost, RawPost
from .ocr.parser import OCRTextParser, merge_caption_and_ocr
from .ocr.processor import OCRProcessor
from .scraper import endpoints
from .scraper.browser_profiles import resolve as resolve_browser_profile
from .scraper.discovery import Account, AccountDiscovery
from .scraper.fetcher import Fetcher
from .scraper.pagination import AccountCrawlResult, crawl_account_feed, crawl_account_profile
from .scraper.parser import media_type_name, parse_profile_html
from .config import ConfigError
from .storage.checkpoint import Checkpoint
from .scraper.session_cookies import CookieFileError, describe as describe_cookies, load_cookie_file
from .storage.csv_writer import CSVWriter
from .storage.json_writer import JSONLWriter, ProcessedJSONWriter, RawWriter
from .storage.sqlite import SQLiteStore
from .utils.dedup import Deduplicator, canonical_post_url
from .utils.dates import utc_now_iso
from .utils.logging import RunStats
from .utils.retry import RequestBudgetExhausted, SessionRevoked, UnexpectedShape
from .utils.text import clean_field

log = logging.getLogger(__name__)


class ComplianceStop(RuntimeError):
    """``compliance.robots_txt: enforce`` — the run is a deliberate no-op."""


@dataclass
class PipelineResult:
    run_id: str
    stats: RunStats
    records: list[JobPost] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
    #: True when the transport circuit breaker tripped, i.e. the run stopped
    #: early and some accounts/provinces were never attempted. Callers MUST NOT
    #: treat such a run as complete: src/main.py maps this to exit code 4 so
    #: batch runners can re-queue the province instead of silently recording a
    #: partial scrape as a success.
    transport_blocked: bool = False


class Pipeline:
    def __init__(self, cfg: Config, stats: RunStats | None = None):
        self.cfg = cfg
        self.stats = stats or RunStats()
        self.run_id = uuid.uuid4().hex[:12]

        #: Set once a run of consecutive transport-timeout account failures trips
        #: the circuit breaker in process_province — every remaining province is
        #: skipped too, since the block is IP/session-wide, not per-province.
        self._transport_blocked = False
        #: Set the first time feed/user answers with the require_login wall in
        #: this run. From then on every account goes straight to the profile
        #: surface instead of paying for a 401 first. Per run, not persisted:
        #: the wall is a staged rollout that may lift.
        self._feed_walled = False

        self.classifier = JobClassifier(cfg.keywords, cfg.classification)
        self.locator = LocationDetector(cfg.locations, cfg.location_detection)
        self.caption_extractor = CaptionExtractor(cfg.keywords)
        self.contact_extractor = ContactExtractor(cfg.keywords)
        self.ocr_parser = OCRTextParser(cfg.keywords)

        scraper_cfg = cfg.scraper
        profile = resolve_browser_profile(scraper_cfg.get("impersonate"))
        log.info("Impersonation: %s (curl_cffi profile=%s)", profile.label, profile.impersonate)

        # auth.mode: public (default) or cookie. Cookie mode attaches the
        # operator's own browser session and turns the brakes on: a logged-in
        # account is limited per account and a checkpoint costs the session.
        auth_cfg = cfg.raw.get("auth") or {}
        self.auth_mode = str(auth_cfg.get("mode", "public") or "public").lower()
        if self.auth_mode not in ("public", "cookie"):
            raise ConfigError(f"auth.mode must be 'public' or 'cookie', got {self.auth_mode!r}")
        cookies: dict[str, str] | None = None
        request_budget = 0
        delay = float(scraper_cfg.get("delay_between_requests", 2.5))
        user_agent = profile.user_agent
        if self.auth_mode == "cookie":
            cookie_path = cfg.path(auth_cfg.get("cookie_file") or "config/session.cookies.json")
            try:
                cookies = load_cookie_file(cookie_path)
            except CookieFileError as exc:
                raise ConfigError(str(exc)) from exc
            request_budget = int(auth_cfg.get("max_requests_per_run", 0) or 0)
            delay = max(delay, float(auth_cfg.get("min_delay_seconds", 0) or 0))
            if auth_cfg.get("user_agent"):
                user_agent = str(auth_cfg["user_agent"])
            log.info("Auth: cookie session attached — %s; pacing >= %.1fs; budget %s request(s)/run",
                     describe_cookies(cookies), delay, request_budget or "unlimited")
        #: Set when auth.max_requests_per_run stops the run early.
        self._budget_exhausted = False

        self.fetcher = Fetcher(
            impersonate=profile.impersonate,
            user_agent=user_agent,
            timeout=int(scraper_cfg.get("request_timeout", 30)),
            max_retries=int(scraper_cfg.get("max_retries", 3)),
            backoff_base=float(scraper_cfg.get("backoff_base_seconds", 2.0)),
            backoff_max=float(scraper_cfg.get("backoff_max_seconds", 60.0)),
            delay_between_requests=delay,
            cookies=cookies,
            request_budget=request_budget,
            media_delay=float(scraper_cfg.get("media_delay", 0.0)),
            adaptive=bool(scraper_cfg.get("adaptive_pacing", True)),
            max_delay=float(scraper_cfg.get("max_delay_seconds", 8.0)),
            proxy=scraper_cfg.get("proxy") or None,
            stats=self.stats,
        )
        self.discovery = AccountDiscovery(cfg, self.fetcher, self.stats)
        self.ocr = OCRProcessor(
            cfg.ocr, fetcher=self.fetcher, cache_dir=cfg.path("data", "ocr", "images")
        )

        storage = cfg.storage
        base = cfg.path(storage.get("base_dir", "data"))
        self.raw_writer = RawWriter(base / "raw", enabled=bool(storage.get("raw", True)))
        self.jsonl_writer = JSONLWriter(base / "exports" / "jobs.jsonl",
                                        enabled=bool(storage.get("jsonl", True)))
        self.csv_writer = CSVWriter(base / "exports" / "jobs.csv",
                                    enabled=bool(storage.get("csv", True)))
        self.processed_writer = ProcessedJSONWriter(base / "processed",
                                                    enabled=bool(storage.get("json", True)))
        self.sqlite: Optional[SQLiteStore] = (
            SQLiteStore(cfg.path(storage.get("sqlite_path", "data/database/instagram_jobs.db")))
            if storage.get("sqlite", True) else None
        )
        self.store_non_job = bool(storage.get("store_non_job_posts", True))

        dedup_cfg = cfg.dedup
        self.dedup = Deduplicator(
            strategy=dedup_cfg.get("strategy", ["post_id", "post_url", "content_hash"]),
            seen_store=self.sqlite if dedup_cfg.get("cross_run", True) else None,
        )

        self.checkpoint = Checkpoint(
            cfg.path(storage.get("checkpoint_path", "data/checkpoints/state.json")),
            enabled=bool(storage.get("checkpoint", True)),
        )

    # -- compliance ----------------------------------------------------------
    def check_compliance(self) -> None:
        mode = str(self.cfg.compliance.get("robots_txt", "warn")).lower()
        note = self.cfg.compliance.get("operator_note", "")
        if mode == "enforce":
            log.warning("compliance.robots_txt = 'enforce'")
            log.warning("%s", endpoints.ROBOTS_NOTICE)
            log.warning("Honouring robots.txt means fetching nothing. Run ends here.")
            raise ComplianceStop("robots.txt enforced — no requests made")
        if mode == "warn":
            log.warning("─" * 72)
            log.warning("COMPLIANCE NOTICE — %s", endpoints.ROBOTS_NOTICE)
            log.warning("Running this scraper against Instagram is likely a breach of their")
            log.warning("Terms of Use. Proceeding because compliance.robots_txt = 'warn'.")
            if note:
                log.warning("Operator note: %s", note)
            if self.auth_mode == "cookie":
                log.warning("auth.mode = 'cookie': requests carry the session of an account the operator")
                log.warning("owns. A checkpoint or challenge ends the run (exit 2); none is solved or bypassed.")
            log.warning("─" * 72)

    # -- per-account OCR batch ------------------------------------------------
    def _ocr_for_account(
        self, survivors: list[tuple[RawPost, bool]], account: Account
    ) -> dict[str, Any]:
        """OCR every surviving post of one account together.

        The caption-only classification is done here rather than inside
        :meth:`process_post` so that ``ocr.only_job_posts`` still decides what
        gets read, without the batch having to guess.
        """
        if not survivors:
            return {}
        batch = []
        for raw, _ in survivors:
            tags, _ = hashtag_utils.parse(raw.caption_text)
            first_pass = self.classifier.classify(
                raw.caption_text, tags, ocr_text=None, account_name=account.full_name
            )
            batch.append((raw.pk, raw.image_urls, first_pass.is_job_post))
        return self.ocr.process_many(batch)

    # -- per-post ------------------------------------------------------------
    def process_post(self, raw: RawPost, account: Account,
                      *, ocr_result: Any = None) -> Optional[JobPost]:
        """One post: classify → OCR → extract → locate → assemble.

        ``ocr_result`` is supplied by :meth:`_ocr_for_account` when the caller
        batched the reads; passing None falls back to reading inline, which is
        what the standalone entrypoints and the tests do.
        """
        caption = raw.caption_text
        tags, mentions = hashtag_utils.parse(caption)

        # 1) classify on caption + hashtags first, so OCR only runs where it pays
        first_pass = self.classifier.classify(
            caption, tags, ocr_text=None, account_name=account.full_name
        )

        # 2) OCR — the flyer usually carries what the caption omits
        if ocr_result is None:
            ocr_result = self.ocr.process(raw.image_urls, is_job_post=first_pass.is_job_post)
        if ocr_result.status == "ok":
            self.stats.bump("ocr_attempted")
            self.stats.bump("ocr_succeeded")
            self.stats.bump("images_downloaded", ocr_result.images_processed)
        elif ocr_result.status == "failed":
            self.stats.bump("ocr_attempted")
            self.stats.bump("ocr_failed")
            self.stats.bump("images_failed", ocr_result.images_failed)
        else:
            self.stats.bump("ocr_skipped")

        # 3) re-classify with the OCR text folded in — a caption-less flyer post
        #    only becomes classifiable at this point
        classification = first_pass
        if ocr_result.ok and self.classifier.include_ocr:
            classification = self.classifier.classify(
                caption, tags, ocr_text=ocr_result.text, account_name=account.full_name
            )

        if classification.is_job_post:
            self.stats.bump("job_posts")
        else:
            self.stats.bump("non_job_posts")
            if not self.store_non_job:
                return None

        # 4) structured extraction: caption first, OCR fills the gaps
        caption_fields = self.caption_extractor.extract(caption)
        ocr_fields = self.ocr_parser.parse(ocr_result.text) if ocr_result.ok else type(caption_fields)()
        fields, extraction_source = merge_caption_and_ocr(caption_fields, ocr_fields)

        # 5) province / city from every available signal
        location = self.locator.detect(
            caption=caption,
            hashtags=tags,
            ocr_text=ocr_result.text,
            ig_location_name=raw.location_name,
            account_province=account.province,
        )

        contact = self.contact_extractor.extract(caption, ocr_result.text)
        times = ts_utils.render(raw.published_at, self.cfg.timezone)

        return JobPost(
            post_id=raw.pk,
            post_url=canonical_post_url(None, raw.code),
            account_username=raw.username or account.username,
            account_display_name=raw.full_name or account.full_name,
            published_at=times["published_at"],
            published_at_local=times["published_at_local"],
            scraped_at=utc_now_iso(),
            province=location.province,
            city=location.city,
            location_confidence=location.confidence,
            location_evidence=location.evidence,
            ig_location_name=raw.location_name,
            is_job_post=classification.is_job_post,
            job_confidence=classification.confidence,
            job_signals=classification.signals,
            job_title=fields.job_title,
            company_name=fields.company_name,
            employment_type=fields.employment_type,
            salary=fields.salary,
            description=fields.description,
            requirements=fields.requirements,
            application_method=fields.application_method,
            contact_information=contact,
            caption=clean_field(caption, max_len=6000),
            hashtags=tags,
            mentions=mentions,
            image_urls=raw.image_urls,
            image_ocr_text=ocr_result.text,      # RAW — never overwritten by parsing
            image_ocr_slides=list(ocr_result.per_image),
            ocr_status=ocr_result.status,
            source="instagram",
            source_url=account.profile_url,
            source_account_province=account.province,
            extraction_source=extraction_source,
            media_type=media_type_name(raw.media_type),
            like_count=raw.like_count,
            comment_count=raw.comment_count,
        )

    # -- per-account ---------------------------------------------------------
    def process_account(self, account: Account, province: str) -> tuple[list[JobPost], bool]:
        """Returns ``(records, transient_failure)``.

        ``transient_failure`` is True only when the crawl died to a
        TransientError/RateLimited (timeout, 5xx) rather than a terminal verdict
        (not_found, access_denied) — see AccountCrawlResult.transient_failure.
        process_province uses it to skip the checkpoint and to circuit-break.
        """
        log.info("─" * 72)
        log.info("Account: @%s (%s) — %s followers, origin=%s",
                 account.username, province,
                 f"{account.followers:,}" if account.followers else "?", account.origin)

        crawl = self._crawl_account(account)

        if crawl.error:
            self.stats.bump("accounts_failed")
            log.warning("  @%s stopped: %s (%s)", account.username, crawl.stop_reason, crawl.error)
        else:
            log.info("  @%s: %d post(s) in range across %d page(s) — stop=%s",
                     account.username, len(crawl.posts), crawl.pages_fetched, crawl.stop_reason)

        allow_cross = bool(self.cfg.location_detection.get("allow_cross_province", True))
        records: list[JobPost] = []

        # Cross-run dedup BEFORE any expensive work. post_id and post_url are
        # both known straight off the feed payload, so a post already stored
        # by an earlier run (yesterday's scrape, or a re-run of today's) can
        # be dropped here instead of after its images have been downloaded
        # and OCR'd. Measured on the 2026-08-17 run: 30-50% of in-range posts
        # on a busy account were cross-run duplicates that had already paid
        # the full OCR cost before being discarded.
        survivors: list[tuple[RawPost, bool]] = []
        for raw in crawl.posts:
            early = {"post_id": raw.pk, "post_url": raw.post_url}
            early_key = self.dedup.key_for(early)
            counted_early = False
            if early_key is not None and not early_key.startswith("hash:"):
                if self.dedup.is_duplicate(early):
                    self.stats.bump("duplicates")
                    self.stats.bump("duplicates_skipped_before_ocr")
                    continue
                # is_duplicate() registered the key, so the post-processing
                # check below would now see it as a duplicate of itself.
                counted_early = True
            survivors.append((raw, counted_early))

        # OCR the whole account in one batch. Reading an image is ~3s of
        # single-threaded CPU, so doing it inline post-by-post left 15 of 16
        # cores idle for what was the largest single cost in the run.
        ocr_batch = self._ocr_for_account(survivors, account)

        for raw, counted_early in survivors:
            try:
                record = self.process_post(raw, account, ocr_result=ocr_batch.get(raw.pk))
            except UnexpectedShape:
                raise  # schema drift — fail loud, do not swallow
            except Exception as exc:
                # Per-input boundary: one bad post must not lose the other 299.
                self.stats.bump("parse_failures")
                self.stats.bump_error(type(exc).__name__)
                log.warning("post %s failed to process: %s: %s", raw.pk, type(exc).__name__, exc)
                continue

            if record is None:
                continue

            if not allow_cross and record.province and record.province != province:
                log.debug("post %s resolved to %s, not %s — dropped (allow_cross_province=false)",
                          raw.pk, record.province, province)
                continue

            # Only records that could not be identified from the feed payload
            # alone (no post_id, no post_url) still need the content-hash check.
            if not counted_early and self.dedup.is_duplicate(record.model_dump()):
                self.stats.bump("duplicates")
                continue

            records.append(record)
            self.stats.bump_province(record.province)

        self.stats.bump("accounts_crawled")
        return records, crawl.transient_failure

    # -- diagnostics -----------------------------------------------------------
    def _probe_session_can_read_profiles(self) -> None:
        """Cookie mode: fail in seconds, not after walking every seed account.

        Measured 2026-09-06: a logged-in web session gets the app shell for
        ``/{username}/`` (no embedded profile data, no posts) and a 302 from
        feed/user, so discovery reads every seed as "0 followers" and the run
        crawls nothing for minutes. One profile fetch tells us which page
        Instagram is serving this session before any of that starts.
        """
        seeds = self.cfg.accounts.get("seeds", {})
        sample = "instagram"
        for province in self.cfg.provinces:
            names = seeds.get(province)
            if isinstance(names, list) and names:
                sample = names[0]["username"] if isinstance(names[0], dict) else str(names[0])
                break
        page = self.fetcher.get_html(endpoints.profile_url(sample), label="session-probe", max_retries=1)
        try:
            info = parse_profile_html(page, sample)
        except Exception as exc:  # noqa: BLE001 - any parse failure is the same verdict here
            info = {"error": f"{type(exc).__name__}: {exc}"}
        # The app shell still matches the user_id regex (it carries the
        # viewer's own id), so the test is the data a real profile page has:
        # a follower count and the embedded posts.
        if (info.get("followers") or 0) > 0 or info.get("inline_posts"):
            log.info("Auth: profile pages carry data for this session (@%s: %s followers, %d embedded posts)",
                     sample, info.get("followers"), len(info.get("inline_posts") or []))
            return
        raise SessionRevoked(
            f"the logged-in session is served Instagram's app shell for /{sample}/ (no profile data, no posts) "
            f"and feed/user redirects it: posts cannot be read with a web session today. "
            "Run with --auth public (or auth.mode: public)."
        )

    #: The probe's wording for "this IP is fine" — see _diagnose_transport_block.
    _PROBE_OK = "homepage answered fine"

    @classmethod
    def _homepage_answered(cls, verdict: str) -> bool:
        return cls._PROBE_OK in (verdict or "")

    def _diagnose_transport_block(self) -> str:
        """One-shot cross-surface probe, run only when the circuit breaker trips.

        Same method that told ``EndpointLoginWalled`` apart from a rate limit or
        an IP block (src/utils/retry.py): compare behaviour across surfaces on
        the same IP/session instead of guessing from one failing endpoint. A
        single short-budget request, not the full retry policy, since the run is
        already stopping either way.
        """
        try:
            self.fetcher.get_html(endpoints.BASE + "/", label="diagnostic-probe", max_retries=1)
        except Exception as exc:
            return (f"homepage ALSO failed ({type(exc).__name__}) — looks like a "
                    f"session/IP-wide block or a local network problem, not just feed/user")
        return (f"{self._PROBE_OK} on this same session — the failing surface specifically "
                "is being rationed")

    # -- post surface --------------------------------------------------------
    def _is_known_post(self, raw: RawPost) -> bool:
        """Does the corpus already hold this post? Read-only; registers nothing."""
        return self.dedup.has_seen({"post_id": raw.pk, "post_url": raw.post_url})

    def _crawl_account(self, account: Account) -> AccountCrawlResult:
        """Read one account's posts from whichever surface currently answers.

        ``scraper.post_surface`` picks the policy:

        * ``feed``     -- feed/user only, the pre-2026-09-04 behaviour.
        * ``profile``  -- the signed-out profile + post pages only.
        * ``auto``     -- feed/user first; the moment it answers with the
          require_login wall, this run switches to the profile surface for
          every account that follows. The wall is endpoint-wide, so trying the
          feed again for the next account would only add a 401 per account.
        """
        cfg = self.cfg.scraper
        surface = str(cfg.get("post_surface", "auto")).lower()
        if surface not in ("auto", "feed", "profile"):
            log.warning("unknown scraper.post_surface=%r; using 'auto'", surface)
            surface = "auto"

        if self.auth_mode == "cookie" and surface == "auto":
            # A session gets the paginated feed back; the profile surface's
            # 12-post ceiling is a signed-out limitation.
            surface = "feed"
        use_profile = surface == "profile" or (surface == "auto" and self._feed_walled)

        if not use_profile:
            crawl = crawl_account_feed(
                self.fetcher,
                account.username,
                account.user_id or "",
                self.cfg.window,
                page_size=int(cfg.get("page_size", 12)),
                max_pages=int(cfg.get("max_pages_per_account", 40)),
                max_posts=int(cfg.get("max_posts_per_account", 300)),
                stats=self.stats,
                keep_raw=self.raw_writer.enabled,
                on_page=lambda n, payload: self.raw_writer.write_page(account.username, n, payload),
            )
            if self.auth_mode == "cookie":
                # With a session attached a wall is not the endpoint rollout;
                # it means Instagram stopped accepting THIS session. Stop now.
                if crawl.stop_reason == "login_walled_transient":
                    raise SessionRevoked(f"feed/user answered require_login with the session attached: {crawl.error}")
                if crawl.stop_reason == "access_denied" and "BlockedError" in (crawl.error or ""):
                    raise SessionRevoked(f"checkpoint/challenge while reading @{account.username}: {crawl.error}")
                if crawl.stop_reason == "access_denied" and "HTTP 302" in (crawl.error or ""):
                    # Measured 2026-09-06: a logged-in web session is redirected
                    # to the homepage by feed/user (and its username and
                    # i.instagram variants), and the profile page it gets is
                    # the app shell without embedded posts. Instagram serves
                    # posts to logged-in browsers only through its private
                    # GraphQL calls, which this project does not emulate. So a
                    # session cannot read posts today; say so instead of
                    # finishing every account with zero records.
                    raise SessionRevoked(
                        f"feed/user redirected the logged-in session (HTTP 302) while reading @{account.username}: "
                        "Instagram does not serve this endpoint to logged-in web sessions, and the logged-in "
                        "profile page carries no posts. Run with --auth public (or auth.mode: public)."
                    )
            # 2026-10-30: feed/user stopped answering with the require_login
            # wall and started answering HTTP 404 (a 20 KB HTML page) for every
            # account -- accounts whose profile had just been read. A 404 here
            # is therefore the same wall in a new form, not a missing account;
            # without this every province finished "completed" with 0 records.
            # A truly gone account fails the profile surface too, at no cost.
            walled = crawl.stop_reason == "login_walled_transient" or (
                crawl.stop_reason == "not_found" and not crawl.posts)
            if not walled or surface == "feed":
                return crawl

            # feed/user is login-walled. Not a throttle: waiting, retrying and
            # deferring provinces do nothing against it (measured 2026-09-04/05,
            # 447 consecutive 401s across hosts, TLS profiles and user agents).
            if not self._feed_walled:
                log.warning(
                    "feed/user answered with the require_login wall — switching this run "
                    "to the PROFILE SURFACE: the 12 newest posts embedded in each account's "
                    "signed-out profile page, each read in full from its post page. There is "
                    "no pagination on that surface, so an account that posted more than 12 "
                    "times since the last run is only partly covered; run more often to close "
                    "the gap. Set scraper.post_surface=profile to skip the feed call entirely."
                )
            self._feed_walled = True
            self.stats.bump("surface_fallbacks")

        return crawl_account_profile(
            self.fetcher,
            account.username,
            account.user_id or "",
            self.cfg.window,
            inline_posts=list(account.inline_posts or []),
            max_timeouts=int(cfg.get("post_page_timeouts_before_stop", 4)),
            posts_total=account.posts_total,
            is_private=account.is_private,
            is_known=self._is_known_post,
            max_posts=int(cfg.get("max_posts_per_account", 300)),
            stats=self.stats,
        )

    # -- per-province --------------------------------------------------------
    def process_province(self, province: str) -> list[JobPost]:
        log.info("=" * 72)
        log.info("PROVINCE: %s", province)
        log.info("=" * 72)

        queries = self.cfg.build_queries(province)
        log.info("Local job-search keywords for this province (%d): %s%s",
                 len(queries), ", ".join(queries[:6]), " …" if len(queries) > 6 else "")

        accounts = self.discovery.discover(
            province, is_done=lambda username: self.checkpoint.is_done(province, username)
        )
        if not accounts:
            return []
        log.info("Crawling %d account(s): %s",
                 len(accounts), ", ".join("@" + a.username for a in accounts))

        delay = float(self.cfg.scraper.get("delay_between_accounts", 5.0))
        # After this many CONSECUTIVE accounts fail with a transport-level
        # timeout, stop rather than retry a pattern that, measured across three
        # independent runs (2026-08-11 x2, 2026-08-13), never once recovered
        # before the run ended: once it starts, every remaining account fails
        # identically. 0 disables the breaker.
        breaker_threshold = int(self.cfg.scraper.get("consecutive_transient_failures_before_stop", 2))
        # How many times the diagnostic probe may overrule the breaker in this
        # province — see settings.yaml scraper.transport_block_reprieves.
        reprieves_left = int(self.cfg.scraper.get("transport_block_reprieves", 2))
        consecutive_transient = 0
        records: list[JobPost] = []

        for i, account in enumerate(accounts):
            if self.checkpoint.is_done(province, account.username):
                log.info("  @%s already done in this run's checkpoint — skipping",
                         account.username)
                continue

            transient_failure = False
            try:
                account_records, transient_failure = self.process_account(account, province)
                records.extend(account_records)
            except (UnexpectedShape, SessionRevoked):
                raise
            except RequestBudgetExhausted as exc:
                # Clean stop: this account is not done, so it stays off the
                # checkpoint and the next run resumes here.
                transient_failure = True
                self._budget_exhausted = True
                log.warning("  @%s: %s", account.username, exc)
            except Exception as exc:
                self.stats.bump("accounts_failed")
                self.stats.bump_error(type(exc).__name__)
                log.error("account @%s failed: %s: %s", account.username, type(exc).__name__, exc)
            finally:
                # A transient (network-timeout) failure is NOT "done" — mark it
                # so a later re-run with the same date window retries it instead
                # of skipping it forever. Every other outcome (success, or a
                # terminal verdict like not_found/access_denied) is genuinely
                # final and still gets recorded.
                if not transient_failure:
                    self.checkpoint.mark_done(province, account.username)

            if self._budget_exhausted:
                log.warning("stopping %s: %d account(s) left for the next run", province, len(accounts) - i - 1)
                break
            if transient_failure:
                consecutive_transient += 1
                if breaker_threshold and consecutive_transient >= breaker_threshold:
                    remaining = len(accounts) - i - 1
                    verdict = self._diagnose_transport_block()
                    if self._homepage_answered(verdict) and reprieves_left > 0:
                        # The IP is not blocked: these accounts hit a wave of
                        # blackholed requests, which is what the profile
                        # surface's ~800KB pages draw. Abandoning the province
                        # here would leave the untried accounts to a deferred
                        # pass that re-fetches the whole province — more load
                        # on an IP that is already rationing us. Carry on with
                        # the next account instead, a bounded number of times.
                        reprieves_left -= 1
                        log.warning(
                            "%d consecutive account(s) in %s failed on transport, but the "
                            "homepage answered on this same session — treating it as a wave, "
                            "not a block, and continuing with the remaining %d account(s) "
                            "(%d reprieve(s) left). Probe: %s",
                            consecutive_transient, province, remaining, reprieves_left, verdict,
                        )
                        self.stats.bump("transport_reprieves")
                        consecutive_transient = 0
                        if i < len(accounts) - 1 and delay:
                            time.sleep(delay)
                        continue
                    # Two distinct causes set transient_failure=True: a
                    # transport-level timeout (connection made, 0 bytes back)
                    # and, since 2026-08-19, EndpointLoginWalled on feed/user
                    # (a fast, clean 401) — see pagination.py for why the
                    # latter is now treated the same way. The message stays
                    # generic about WHICH one happened; the diagnostic probe
                    # below already distinguishes them (compare its "homepage
                    # ALSO failed" vs "feed/user specifically is being
                    # blocked" wording).
                    log.error(
                        "%d consecutive account(s) in %s failed without recovering in "
                        "place. Stopping this province early instead of retrying the "
                        "remaining %d account(s) against a session that has not recovered "
                        "within a run in any prior occurrence — they were left off the "
                        "checkpoint so a later re-run retries them. Diagnostic probe: %s",
                        consecutive_transient, province, remaining, verdict,
                    )
                    self._transport_blocked = True
                    break
            else:
                consecutive_transient = 0

            if i < len(accounts) - 1 and delay:
                time.sleep(delay)

        return records

    # -- run -----------------------------------------------------------------
    def run(self) -> PipelineResult:
        started = utc_now_iso()
        t0 = time.time()
        self.check_compliance()

        log.info("Run %s — provinces=%d, %s",
                 self.run_id, len(self.cfg.provinces), self.cfg.window.describe())
        self.checkpoint.load(
            Checkpoint.signature(
                self.cfg.provinces,
                self.cfg.window.start.isoformat(),
                self.cfg.window.end.isoformat(),
            )
        )
        self.fetcher.warm_up()
        if self.auth_mode == "cookie":
            who = self.fetcher.verify_session()  # raises SessionRevoked
            log.info("Auth: session accepted by Instagram as @%s (id %s)", who["username"], who["user_id"])
            self._probe_session_can_read_profiles()

        all_records: list[JobPost] = []
        by_province: dict[Optional[str], list[JobPost]] = {}

        for province in self.cfg.provinces:
            records = self.process_province(province)
            all_records.extend(records)
            for record in records:
                by_province.setdefault(record.province, []).append(record)
            self._persist(records)
            if self._budget_exhausted:
                remaining = self.cfg.provinces[self.cfg.provinces.index(province) + 1:]
                if remaining:
                    log.warning("request budget reached — %d remaining province(s) skipped this run: %s",
                                len(remaining), ", ".join(remaining))
                break
            if self._transport_blocked:
                remaining = self.cfg.provinces[self.cfg.provinces.index(province) + 1:]
                if remaining:
                    log.error(
                        "skipping remaining province(s) this run — %s: the transport "
                        "block is IP/session-wide, not specific to %s.",
                        ", ".join(remaining), province,
                    )
                break

        for province, records in by_province.items():
            self.processed_writer.write_province(province, records)

        self.stats.duplicates_cross_run = self.dedup.cross_run_hits
        finished = utc_now_iso()

        if self.sqlite:
            self.sqlite.record_run(self.run_id, {
                "started_at": started,
                "finished_at": finished,
                "provinces": self.cfg.provinces,
                "start_date": self.cfg.window.start.isoformat(),
                "end_date": self.cfg.window.end.isoformat(),
                "stats": self.stats.as_dict(),
            })

        log.info("Run finished in %.1fs", time.time() - t0)
        return PipelineResult(
            run_id=self.run_id,
            stats=self.stats,
            records=all_records,
            started_at=started,
            finished_at=finished,
            transport_blocked=self._transport_blocked,
        )

    def _persist(self, records: list[JobPost]) -> None:
        if not records:
            return
        self.jsonl_writer.write_many(records)
        self.csv_writer.write_many(records)
        if self.sqlite:
            self.sqlite.upsert_many(records)
        self.stats.bump("records_written", len(records))

    def close(self) -> None:
        self.fetcher.close()
        self.ocr.shutdown()
        if self.sqlite:
            self.sqlite.close()

    def __enter__(self) -> "Pipeline":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
