"""Cursor pagination with an early date cutoff.

Recon proved the feed endpoint is strictly reverse-chronological with zero
overlap between pages (recon/README.md §3.3: 8 pages, 96 posts, 0 duplicates). That
one property is what lets the date filter run *during* pagination rather than
after it: as soon as a page's newest post is older than ``start_date``, every
remaining page is older too, so we stop requesting them.

For a 4-day window against an account with 17,688 posts, that is 3 requests
instead of 1,474.
"""

from __future__ import annotations

import datetime as _dt
from pathlib import Path
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Iterator, Optional

from ..models.job_post import RawPost
from ..utils.dates import DateWindow
from ..utils.logging import RunStats
from ..utils.retry import (
    AuthRequiredError,
    BlockedError,
    EndpointLoginWalled,
    NotFoundError,
    TransientError,
    UnexpectedShape,
)
from . import endpoints
from .fetcher import Fetcher
from .parser import parse_feed_page, parse_post_page_html

log = logging.getLogger(__name__)


@dataclass
class AccountCrawlResult:
    username: str
    user_id: str
    posts: list[RawPost] = field(default_factory=list)
    pages_fetched: int = 0
    stop_reason: str = "unknown"
    error: Optional[str] = None
    raw_pages: list[dict] = field(default_factory=list)
    #: True only for stop_reason="fetch_failed" caused by TransientError/RateLimited
    #: (timeout, connection reset, 5xx) — recoverable in principle, unlike
    #: access_denied/not_found which will look identical on a retry. Lets the
    #: caller decide whether this account should count as "done" for checkpoint
    #: purposes and whether to trip a circuit breaker. See src/pipeline.py.
    transient_failure: bool = False


def crawl_account_feed(
    fetcher: Fetcher,
    username: str,
    user_id: str,
    window: DateWindow,
    *,
    page_size: int = 12,
    max_pages: int = 40,
    max_posts: int = 300,
    stats: RunStats | None = None,
    keep_raw: bool = True,
    on_page: Callable[[int, dict], None] | None = None,
) -> AccountCrawlResult:
    """Page through one account's timeline, keeping only in-window posts.

    Stop conditions, in the order they are checked:

    * page older than the window       → ``date_cutoff``   (the common case)
    * ``more_available`` is false       → ``feed_exhausted``
    * no cursor returned                → ``no_cursor``
    * ``max_pages`` / ``max_posts`` hit → ``max_pages`` / ``max_posts``
    * empty page                        → ``empty_page``
    """
    st = stats or RunStats()
    result = AccountCrawlResult(username=username, user_id=user_id)
    cursor: Optional[str] = None

    for page_no in range(1, max_pages + 1):
        url = endpoints.user_feed(user_id, count=page_size, max_id=cursor)
        try:
            payload = fetcher.get_json(url, username=username, label=f"feed[{username}#{page_no}]")
        except EndpointLoginWalled as exc:
            # Distinct from the (AuthRequiredError, BlockedError) branch below,
            # and MUST be caught first — it is a subclass of AuthRequiredError.
            #
            # The "endpoint-wide, never recovers" assumption that used to make
            # this terminal was calibrated 2026-08-12 against web_profile_info,
            # which this scraper no longer calls (see endpoints.py — deprecated,
            # "nothing calls it"). Live occurrences today come from THIS
            # endpoint, feed/user, and were proven empirically (2026-08-19: 4/4
            # accounts that failed this way in a real run all succeeded again,
            # cold and isolated, minutes later; 6/6 untouched accounts across
            # five other provinces and follower counts 6k-540k never failed at
            # all) to be a temporary, session-scoped soft-block — not the
            # permanent, endpoint-wide wall the terminal treatment assumed.
            #
            # So this is handled exactly like a transport-level timeout:
            # transient_failure=True means the checkpoint does NOT mark this
            # account done (a later re-run retries it) and it counts toward
            # process_province's circuit breaker, which defers the whole
            # province to the end of the batch (scripts/scrape_all.sh) instead
            # of quietly finishing with zero records.
            result.stop_reason = "login_walled_transient"
            result.error = f"{type(exc).__name__}: {exc}"
            result.transient_failure = True
            st.bump_error(type(exc).__name__)
            log.warning(
                "@%s page %d login-walled (feed endpoint soft-blocked — treated as "
                "temporary, see pagination.py): %s",
                username, page_no, exc,
            )
            break
        except (AuthRequiredError, BlockedError) as exc:
            # Every OTHER access-control response is still terminal by policy:
            # record and move on. This is the plain "auth_required" verdict
            # (no require_login marker — see classify_response), a private
            # account, or a genuine 403/CAPTCHA — none of those are known to
            # clear with time the way EndpointLoginWalled just was.
            result.stop_reason = "access_denied"
            result.error = f"{type(exc).__name__}: {exc}"
            st.bump_error(type(exc).__name__)
            log.warning("@%s page %d denied by Instagram — stopping this account: %s",
                        username, page_no, exc)
            break
        except NotFoundError as exc:
            result.stop_reason = "not_found"
            result.error = str(exc)
            st.bump_error("NotFoundError")
            log.warning("@%s page %d not found: %s", username, page_no, exc)
            break
        except TransientError as exc:
            # Retries are already exhausted by the time this reaches us (the
            # fetcher's retry_call raised) — a repeat of the exact same request
            # would fail the exact same way. Flag it so the caller can skip
            # marking this account "done" and can circuit-break the run instead
            # of burning the same doomed retry budget on every remaining account.
            result.stop_reason = "fetch_failed"
            result.error = f"{type(exc).__name__}: {exc}"
            result.transient_failure = True
            st.bump_error(type(exc).__name__)
            log.error("@%s page %d failed after retries: %s", username, page_no, exc)
            break
        except Exception as exc:
            result.stop_reason = "fetch_failed"
            result.error = f"{type(exc).__name__}: {exc}"
            st.bump_error(type(exc).__name__)
            log.error("@%s page %d failed after retries: %s", username, page_no, exc)
            break

        try:
            posts, next_cursor, more = parse_feed_page(payload)
        except UnexpectedShape:
            # Category 3 — the payload shape changed. Do not paper over it.
            st.bump("parse_failures")
            raise

        result.pages_fetched = page_no
        st.bump("pages_fetched")
        if keep_raw:
            result.raw_pages.append(payload)
        if on_page:
            on_page(page_no, payload)

        if not posts:
            result.stop_reason = "empty_page"
            log.debug("@%s page %d returned no posts", username, page_no)
            break

        st.bump("posts_discovered", len(posts))
        newest = max((p.published_at for p in posts if p.published_at), default=None)
        oldest = min((p.published_at for p in posts if p.published_at), default=None)

        kept = 0
        for post in posts:
            if post.published_at is None:
                st.bump("parse_failures")
                log.debug("@%s post %s has no usable timestamp — skipped", username, post.pk)
                continue
            if window.is_after_end(post.published_at):
                st.bump("posts_out_of_range_future")
                continue
            if window.is_before_start(post.published_at):
                st.bump("posts_out_of_range_old")
                continue
            result.posts.append(post)
            st.bump("posts_in_date_range")
            kept += 1

        log.info(
            "  page %-2d  posts=%-2d in-range=%-2d  span=%s → %s",
            page_no, len(posts), kept,
            oldest.astimezone(window.start.tzinfo).strftime("%Y-%m-%d %H:%M") if oldest else "?",
            newest.astimezone(window.start.tzinfo).strftime("%Y-%m-%d %H:%M") if newest else "?",
        )

        # --- early cutoff: the whole page predates the window -----------------
        if newest is not None and window.is_before_start(newest):
            result.stop_reason = "date_cutoff"
            log.info("  ↳ page %d is entirely older than %s — stopping pagination",
                     page_no, window.start.date())
            break

        if len(result.posts) >= max_posts:
            result.stop_reason = "max_posts"
            result.posts = result.posts[:max_posts]
            log.info("  ↳ max_posts_per_account=%d reached", max_posts)
            break

        if not more:
            result.stop_reason = "feed_exhausted"
            break
        if not next_cursor:
            result.stop_reason = "no_cursor"
            log.debug("@%s: more_available=True but no next_max_id — stopping", username)
            break

        cursor = next_cursor
    else:
        result.stop_reason = "max_pages"

    return result


def _keep_page_for_diagnosis(page: str, username: str, code: str) -> str:
    """Write an unparseable post page under data/raw/shape/ and return its path ('' on failure)."""
    try:
        out_dir = Path(__file__).resolve().parents[2] / "data" / "raw" / "shape"
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        target = out_dir / f"{stamp}-{username}-{code}.html"
        target.write_text(page, encoding="utf-8")
        return str(target)
    except OSError:
        return ""


def crawl_account_profile(
    fetcher: Fetcher,
    username: str,
    user_id: str,
    window: DateWindow,
    *,
    inline_posts: list[RawPost],
    posts_total: Optional[int] = None,
    is_private: bool = False,
    is_known: Callable[[RawPost], bool] | None = None,
    max_posts: int = 300,
    max_timeouts: int = 4,
    stats: RunStats | None = None,
) -> AccountCrawlResult:
    """The fallback for a login-walled ``feed/user``: read the account through
    its signed-out pages instead.

    ``inline_posts`` are the 12 newest posts embedded in the profile page that
    verified the account (see ``parser.parse_profile_posts_html``) -- already
    fetched, so the list is free. Each one carries only a cover image and a
    day-precision date, so a post that survives two cheap gates is then read
    in full from its own signed-out ``/p/<code>/`` page:

    1. **Date gate.** The accessibility caption names the calendar day. With a
       day of tolerance either side (the zone it was rendered in is unknown),
       a post clearly outside the window is dropped without a request.
    2. **Known gate.** ``is_known`` says whether the corpus already holds this
       post. Daily runs re-see most of an account's 12 newest posts, and each
       one skipped here is an 850 KB page not downloaded.

    No pagination exists on this surface for a signed-out session (the
    GraphQL continuation answers ``field_exception``), so 12 per account per
    run is the ceiling. ``stop_reason`` records that explicitly.
    """
    st = stats or RunStats()
    result = AccountCrawlResult(username=username, user_id=user_id)

    # How many post pages in a row may be blackholed before the ACCOUNT counts
    # as a transient failure. On feed/user one hang predicted every following
    # hang (measured, Aug 2026). On the post pages that is not what was seen:
    # 2026-09-05 two provinces each hit exactly one 8 s / 0-byte timeout after
    # ~40 good requests, and 2026-09-08 @loker_makassar hit two and still
    # returned 10 good posts while @lokerparepare was given up after one
    # record. A hung post is skipped -- it is not in the corpus, so the next
    # run tries it again -- and only a run of them stops the account.
    # Configured by scraper.post_page_timeouts_before_stop.
    max_consecutive_timeouts = max(1, int(max_timeouts))
    consecutive_timeouts = 0
    # A post page without the media preload. 2026-09-07 (job 30, Lampung):
    # one page out of hundreds came back 651 KB without it, the same URL
    # fetched minutes later carried it, and the whole 38-province batch had
    # been aborted on that one page (exit 3). A single page is a variant
    # Instagram served once -- skipped, not in the corpus, retried next run.
    # Only a run of them in one account is the SSR shape moving, and that
    # still surfaces loudly. The page is kept for diagnosis either way.
    max_consecutive_shape = 3
    consecutive_shape = 0

    if not inline_posts:
        if posts_total and not is_private:
            # The profile says it has posts and embeds none: that is the SSR
            # shape moving, not an empty account, and it must surface loudly
            # rather than empty every account in the run.
            raise UnexpectedShape(
                f"@{username}: profile page reports {posts_total} post(s) but embeds "
                "no timeline preload -- the signed-out profile SSR shape may have changed"
            )
        result.stop_reason = "empty_profile"
        return result

    st.bump("posts_discovered", len(inline_posts))
    tolerance = _dt.timedelta(days=1)
    fetched = 0

    for hint in inline_posts:
        if not hint.code:
            st.bump("parse_failures")
            continue

        # 1) date gate -- generous on purpose, the precise check comes later
        if hint.published_at is not None:
            if window.is_before_start(hint.published_at + tolerance):
                st.bump("posts_out_of_range_old")
                continue
            if window.is_after_end(hint.published_at - tolerance):
                st.bump("posts_out_of_range_future")
                continue

        # 2) known gate -- do not pay for a page the corpus already has
        if is_known is not None and is_known(hint):
            st.bump("post_pages_skipped_known")
            st.bump("duplicates")
            st.bump("duplicates_skipped_before_ocr")
            continue

        # 3) the full node, from the post page
        try:
            page = fetcher.get_html(
                endpoints.post_url(hint.code),
                referer=endpoints.profile_url(username),
                label=f"post-page[{username}/{hint.code}]",
            )
            post = parse_post_page_html(page, hint.code)
        except EndpointLoginWalled as exc:
            # Both surfaces walled. Same treatment as the feed's wall: not
            # this account's fault, do not checkpoint it, let the breaker see it.
            result.stop_reason = "login_walled_transient"
            result.error = f"{type(exc).__name__}: {exc}"
            result.transient_failure = True
            st.bump_error(type(exc).__name__)
            log.warning("@%s post %s login-walled on the profile surface too: %s",
                        username, hint.code, exc)
            break
        except (AuthRequiredError, BlockedError) as exc:
            # This one post is gated; the account is not.
            st.bump_error(type(exc).__name__)
            log.warning("@%s post %s not readable anonymously — skipped: %s", username, hint.code, exc)
            continue
        except NotFoundError as exc:
            st.bump_error("NotFoundError")
            log.debug("@%s post %s is gone: %s", username, hint.code, exc)
            continue
        except TransientError as exc:
            consecutive_timeouts += 1
            st.bump_error(type(exc).__name__)
            if consecutive_timeouts >= max_consecutive_timeouts:
                result.stop_reason = "fetch_failed"
                result.error = f"{type(exc).__name__}: {exc}"
                result.transient_failure = True
                log.error("@%s post %s failed after retries (%d in a row) — stopping this account: %s",
                          username, hint.code, consecutive_timeouts, exc)
                break
            log.warning("@%s post %s failed after retries — skipped, the next run retries it: %s",
                        username, hint.code, exc)
            continue
        except UnexpectedShape as exc:
            st.bump("parse_failures")
            st.bump_error("UnexpectedShape")
            consecutive_shape += 1
            saved = _keep_page_for_diagnosis(page if isinstance(page, str) else "", username, hint.code)
            if consecutive_shape >= max_consecutive_shape:
                log.error("@%s post %s: %d post page(s) in a row without the media preload -- "
                          "this looks like the SSR shape changed, not one odd page (saved: %s)",
                          username, hint.code, consecutive_shape, saved)
                raise
            log.warning("@%s post %s came without the media preload -- skipped, the next run "
                        "retries it (saved: %s): %s", username, hint.code, saved, exc)
            continue

        consecutive_timeouts = 0
        consecutive_shape = 0
        fetched += 1
        st.bump("post_pages_fetched")
        st.bump("pages_fetched")

        if post.published_at is None:
            st.bump("parse_failures")
            log.debug("@%s post %s has no usable timestamp — skipped", username, hint.code)
            continue
        if window.is_after_end(post.published_at):
            st.bump("posts_out_of_range_future")
            continue
        if window.is_before_start(post.published_at):
            st.bump("posts_out_of_range_old")
            continue

        result.posts.append(post)
        st.bump("posts_in_date_range")
        if len(result.posts) >= max_posts:
            result.stop_reason = "max_posts"
            break
    else:
        if result.stop_reason == "unknown":
            result.stop_reason = "profile_surface_exhausted"

    result.pages_fetched = fetched
    log.info(
        "  profile surface: %d embedded, %d post page(s) read, %d in range — stop=%s",
        len(inline_posts), fetched, len(result.posts), result.stop_reason,
    )
    return result


def iter_pages(
    fetcher: Fetcher,
    user_id: str,
    username: str,
    *,
    page_size: int = 12,
    max_pages: int = 40,
    delay: float = 0.0,
) -> Iterator[dict]:
    """Raw page iterator with no filtering — used by recon/debug tooling."""
    cursor: Optional[str] = None
    for _ in range(max_pages):
        payload = fetcher.get_json(
            endpoints.user_feed(user_id, count=page_size, max_id=cursor),
            username=username,
            label=f"feed[{username}]",
        )
        yield payload
        if not payload.get("more_available") or not payload.get("next_max_id"):
            return
        cursor = payload["next_max_id"]
        if delay:
            time.sleep(delay)
