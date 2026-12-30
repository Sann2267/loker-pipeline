"""PHASE 3-6 orchestration: generate candidates -> verify each one live
against Instagram's public, anonymous ``web_profile_info`` -> snowball via
first-party ``edge_related_profiles`` -> score/classify once every profile in
this run is resolved (so cross-referral corroboration, PHASE 12 signal 5, is
known before scoring, not just "found first, scored blind").

Three passes, deliberately kept separate:
  A. resolve()   -- fetch + cache every candidate's profile once, bucket into
                    resolved / rejected-at-fetch (not_found, private, blocked).
  B. snowball()  -- BFS over resolved profiles' related_profiles, feeding new
                    candidates back through resolve().
  C. finalize()  -- score every resolved profile now that referrer sets (who
                    pointed at this account, and via how many independent
                    channels) are complete.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from .candidates import generate_candidates, snowball_candidates
from .config import Config
from .fetcher import (
    AuthRequiredError,
    BlockedError,
    EndpointLoginWalled,
    Fetcher,
    FetchError,
    NotFoundError,
    ThrottleSuspected,
)
from .models import AccountRecord, Candidate, ProfileFacts, RejectedCandidate, now_iso
from .profile import UnexpectedShape, parse_feed_items, parse_profile_html
from .scoring import score_profile
from . import endpoints

log = logging.getLogger(__name__)


class ThrottleStop(Exception):
    """Circuit breaker tripped: stop making requests, keep what we have.

    Raised after N consecutive transport failures. Without this, a throttle
    event turns into a ~40-minute grind that resolves nothing, keeps hammering
    a rate-limited endpoint, and (measured live) loses real accounts to
    timeouts -- @lokerlampungterkini, a genuine account, was skipped as a
    "transient failure" and only found later by re-probing by hand.
    """

    def __init__(self, consecutive: int, last_error: str):
        super().__init__(
            f"stopped after {consecutive} consecutive transport failures; last: {last_error}"
        )
        self.consecutive = consecutive
        self.last_error = last_error


@dataclass
class Resolved:
    profile: ProfileFacts
    referrers: set[str] = field(default_factory=set)  # "template" and/or seed usernames that led here
    matched_region_guess: str = "unknown"


class DiscoveryEngine:
    def __init__(self, cfg: Config, fetcher: Fetcher, preseed_tried: set[str] | None = None):
        self.cfg = cfg
        self.fetcher = fetcher
        self.resolved: dict[str, Resolved] = {}  # username.lower() -> Resolved
        self.rejected: list[RejectedCandidate] = []
        # Usernames already resolved in a PRIOR run (see storage.already_seen_usernames)
        # -- skipped outright so repeated `discover` calls make forward progress
        # into fresh candidates instead of re-spending requests on known facts.
        self._tried: set[str] = set(preseed_tried or ())
        self._preseeded_count = len(self._tried)
        # Circuit breaker state (see ThrottleStop).
        self._consecutive_transient = 0
        self._breaker_limit = int(
            cfg.settings["discovery"].get("throttle_breaker_consecutive_failures", 3)
        )
        self.throttled = False  # set True once the breaker trips, for honest reporting
        self.skipped_transient: list[str] = []

    # -- profile resolution ----------------------------------------------------
    def _resolve_profile(self, username: str) -> ProfileFacts:
        """Resolve one username from the surfaces Instagram still serves anonymously.

        Two requests, and the second is skipped when it cannot pay for itself:

          1. ``GET /{username}/``            -- id, name, bio, followers, privacy
          2. ``GET /api/v1/feed/user/{id}/`` -- the recent posts scoring needs

        This replaced ``web_profile_info``, which returned all of it in one call
        until Instagram login-walled it on 2026-08-12 (see EndpointLoginWalled).
        A private account's feed is fetched but returns zero items, so we skip
        it: the account is rejected for privacy either way.
        """
        page = self.fetcher.get_html(
            endpoints.profile_url(username),
            referer=endpoints.BASE + "/",
            label=f"profile-page[{username}]",
        )
        profile = parse_profile_html(page, username)
        if profile.is_private:
            return profile

        self._check_request_cap()
        try:
            feed = self.fetcher.get_json(
                endpoints.user_feed(profile.user_id),
                username=username,
                label=f"feed[{username}]",
            )
            profile.inline_posts = parse_feed_items(feed)
        except (NotFoundError, AuthRequiredError, BlockedError, UnexpectedShape) as exc:
            # The account is already proven to exist by step 1. Losing its posts
            # weakens the evidence but is not grounds to reject it, so keep the
            # profile and let scoring judge it on the bio alone.
            log.warning("@%s resolved but its feed was unavailable (%s): %s",
                        username, type(exc).__name__, exc)
        return profile

    # -- Phase A: fetch + cache ------------------------------------------------
    def _fetch_and_cache(self, candidate: Candidate) -> Resolved | None:
        key = candidate.username.lower()
        if key in self.resolved:
            self.resolved[key].referrers.add(candidate.origin if candidate.origin == "template" else candidate.source_query)
            return self.resolved[key]
        if key in self._tried:
            return None  # already tried and failed once this run
        self._tried.add(key)

        try:
            profile = self._resolve_profile(candidate.username)
            self._consecutive_transient = 0  # a real response proves the path is healthy
        except NotFoundError:
            # A clean not-found is a real answer from Instagram, so it also
            # proves connectivity -- reset the breaker.
            self._consecutive_transient = 0
            self.rejected.append(
                RejectedCandidate(
                    username=candidate.username,
                    candidate_province=candidate.matched_province,
                    candidate_region=candidate.matched_region,
                    rejection_reason="does_not_exist",
                    evidence=f"web_profile_info returned not-found for @{candidate.username} "
                    f"(source: {candidate.source_query})",
                )
            )
            return None
        except EndpointLoginWalled as exc:
            # MUST precede the AuthRequiredError branch below -- it is a subclass,
            # and falling through would write a rejection row per candidate for
            # what is actually one endpoint-wide change. That is precisely how
            # 228 real accounts were blacklisted in the previous incident.
            # Nothing routinely calls a walled endpoint any more, so reaching
            # here means a surface we DO depend on has just been walled: stop
            # the run and keep every candidate retryable.
            self._tried.discard(key)
            self.throttled = True
            raise ThrottleStop(
                self._consecutive_transient,
                f"Instagram login-walled a required endpoint ({exc}). This is not "
                f"per-account and not a rate limit -- waiting will not clear it. "
                f"Re-run recon: the replacement surface has to change.",
            ) from exc
        except (AuthRequiredError, BlockedError) as exc:
            self.rejected.append(
                RejectedCandidate(
                    username=candidate.username,
                    candidate_province=candidate.matched_province,
                    candidate_region=candidate.matched_region,
                    rejection_reason="not_verifiable_anonymously",
                    evidence=f"{type(exc).__name__}: {exc}",
                )
            )
            return None
        except FetchError as exc:
            # Transient (timeout/throttle/5xx) exhausted its retries. This is
            # NOT a verdict about the account -- do NOT record it as a
            # rejection (that would permanently blacklist the username via
            # storage.already_seen_usernames; verified live that a real
            # account, @lokerlampungterkini, landed here during a throttle
            # event). Drop it from _tried so a later run retries it.
            self._tried.discard(key)
            self.skipped_transient.append(candidate.username)
            self._consecutive_transient += 1
            throttle = isinstance(exc, ThrottleSuspected)
            log.warning(
                "%s for @%s (%d consecutive), skipping this run: %s",
                "THROTTLE SUSPECTED" if throttle else "transient fetch failure",
                candidate.username, self._consecutive_transient, exc,
            )
            if self._consecutive_transient >= self._breaker_limit:
                self.throttled = True
                raise ThrottleStop(self._consecutive_transient, str(exc)) from exc
            return None
        except UnexpectedShape as exc:
            log.warning("unexpected shape for @%s: %s", candidate.username, exc)
            self.rejected.append(
                RejectedCandidate(
                    username=candidate.username,
                    candidate_province=candidate.matched_province,
                    candidate_region=candidate.matched_region,
                    rejection_reason="unexpected_api_shape",
                    evidence=str(exc),
                )
            )
            return None

        if profile.is_private:
            self.rejected.append(
                RejectedCandidate(
                    username=candidate.username,
                    candidate_province=candidate.matched_province,
                    candidate_region=candidate.matched_region,
                    rejection_reason="private_account",
                    evidence="account exists but is private -- no publicly accessible content to verify "
                    "job/geo signal against (compliance: never bypass a private account)",
                )
            )
            return None

        entry = Resolved(profile=profile, matched_region_guess=candidate.matched_region)
        entry.referrers.add(candidate.origin if candidate.origin == "template" else candidate.source_query)
        self.resolved[key] = entry
        return entry

    def _check_request_cap(self) -> None:
        """Stop before provoking the throttle, rather than after."""
        cap = int(self.cfg.settings["discovery"].get("max_requests_per_run", 0) or 0)
        if cap and self.fetcher.stats.sent >= cap:
            raise ThrottleStop(0, f"max_requests_per_run cap of {cap} reached (preventive stop)")

    # -- Phase A driver: template candidates, budgeted round-robin -----------
    def run_template_phase(self, province: str, total_budget: int) -> int:
        all_candidates = generate_candidates(self.cfg, province)
        by_region: dict[str, list[Candidate]] = {}
        for c in all_candidates:
            by_region.setdefault(c.matched_region, []).append(c)

        tried_count = 0
        regions = list(by_region.keys())
        idx = {r: 0 for r in regions}
        active = set(regions)
        while active and tried_count < total_budget:
            for region in list(active):
                lst = by_region[region]
                i = idx[region]
                if i >= len(lst):
                    active.discard(region)
                    continue
                idx[region] += 1
                if tried_count >= total_budget:
                    break
                c = lst[i]
                if c.username.lower() in self._tried:
                    continue
                self._check_request_cap()
                self._fetch_and_cache(c)
                tried_count += 1
        log.info("[%s] template phase: tried %d/%d candidates, %d resolved so far",
                  province, tried_count, len(all_candidates), len(self.resolved))
        return tried_count

    # -- Phase B: snowball -----------------------------------------------------
    def run_snowball_phase(self, province: str, max_depth: int, per_seed: int, budget: int) -> int:
        """BFS over related profiles.

        Currently a no-op: ``edge_related_profiles`` came from
        ``web_profile_info``, and the SSR page that replaced it embeds no
        related accounts at all. The loop is left intact (rather than deleted)
        because it costs nothing when the referral lists are empty and it starts
        working again the moment a surface carrying them is found. Discovery
        therefore runs on templates + seeds alone until then, which is a real
        reduction in reach -- stated here rather than hidden.
        """
        if not any(r.profile.related_profiles for _k, r in self.resolved.items()):
            log.info(
                "[%s] snowball skipped: no related-profile data on the surfaces Instagram "
                "still serves anonymously (web_profile_info is login-walled). Discovery is "
                "running on template candidates only.",
                province,
            )
            return 0

        frontier = list(self.resolved.items())
        depth = 0
        tried = 0
        while frontier and depth < max_depth and tried < budget:
            depth += 1
            next_frontier: list[tuple[str, Resolved]] = []
            for _key, resolved in frontier:
                candidates = snowball_candidates(
                    resolved.profile.related_profiles[:per_seed],
                    province,
                    resolved.profile.username,
                    already_seen=set(self._tried) | set(self.resolved.keys()),
                )
                for c in candidates:
                    if tried >= budget:
                        break
                    self._check_request_cap()
                    tried += 1
                    r = self._fetch_and_cache(c)
                    if r is not None:
                        next_frontier.append((c.username.lower(), r))
            frontier = next_frontier
        log.info("[%s] snowball phase: tried %d requests across depth %d, %d resolved total",
                  province, tried, depth, len(self.resolved))
        return tried

    # -- Phase C: score everything once cross-referral info is complete ------
    def finalize(self, province: str) -> tuple[list[AccountRecord], list, list[RejectedCandidate]]:
        accounts: list[AccountRecord] = []
        evidence_all: list = []
        for key, resolved in self.resolved.items():
            corroborated = len(resolved.referrers) >= 2
            result = score_profile(self.cfg, resolved.profile, province, corroborated=corroborated)
            if not result.province_confirmed:
                self.rejected.append(
                    RejectedCandidate(
                        username=resolved.profile.username,
                        candidate_province=province,
                        candidate_region=resolved.matched_region_guess,
                        rejection_reason="geography_not_confirmed",
                        evidence=result.reject_reason or "",
                    )
                )
                continue

            thresholds = self.cfg.settings["scoring"]["thresholds"]
            score = result.confidence_score
            if score >= thresholds["verified_high"]:
                level = "VERIFIED_HIGH"
            elif score >= thresholds["verified"]:
                level = "VERIFIED"
            elif score >= thresholds["possible"]:
                level = "POSSIBLE"
            else:
                level = None  # falls through to rejection below

            if level is None or result.category in ("F", "G"):
                self.rejected.append(
                    RejectedCandidate(
                        username=resolved.profile.username,
                        candidate_province=province,
                        candidate_region=result.primary_region,
                        rejection_reason=(
                            "below_confidence_threshold" if level is None else f"category_{result.category}"
                        ),
                        evidence=f"score={score} category={result.category} "
                        f"evidence_points={[(e.evidence_type, e.points) for e in result.evidence]}",
                    )
                )
                continue

            low_reach = (resolved.profile.followers or 0) < self.cfg.settings["discovery"]["min_followers"]
            accounts.append(
                AccountRecord(
                    username=resolved.profile.username,
                    display_name=resolved.profile.full_name,
                    profile_url=endpoints.profile_url(resolved.profile.username),
                    province=province,
                    primary_region=result.primary_region,
                    observed_regions=result.observed_regions,
                    category=result.category,
                    verification_level=level,
                    confidence_score=score,
                    activity_status=result.activity_status,
                    followers=resolved.profile.followers,
                    posts_total=resolved.profile.posts_total,
                    is_private=resolved.profile.is_private,
                    ig_category=resolved.profile.ig_category,
                    low_reach=low_reach,
                    origin="template" if "template" in resolved.referrers else "snowball",
                    discovered_at=now_iso(),
                    last_verified_at=now_iso(),
                    evidence_count=len(result.evidence),
                    collection_eligibility="SUPPORTED",  # public REST feed endpoint proven live, see sibling RECON.md
                )
            )
            evidence_all.extend(result.evidence)

        return accounts, evidence_all, self.rejected
