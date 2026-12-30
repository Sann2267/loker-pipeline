"""Account discovery — the replacement for Instagram's login-walled search.

Instagram exposes no anonymous keyword or hashtag search (recon/README.md §1), so we
cannot ask "which posts mention loker Bandung?". What we *can* do anonymously is
resolve a public profile and read its ``edge_related_profiles``, which returns
~9 topically-related public accounts.

Three sources, all configurable in ``config/accounts.json``:

1. **seeds** — curated, verified usernames per province.
2. **snowball** — BFS over ``edge_related_profiles``, keeping candidates whose
   username / display name / bio score high enough against the province's geo
   aliases and the job lexicon.
3. **templates** — generated usernames (``loker{city}``, ``infoloker{city}``…)
   probed for existence. Off by default: it is noisy and slow.

Nothing is assumed to exist — every candidate is verified against
``web_profile_info`` before it is crawled or written back to config.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from ..config import Config
from ..utils.logging import RunStats
from ..utils.retry import (
    AuthRequiredError,
    BlockedError,
    EndpointLoginWalled,
    NotFoundError,
    ScraperError,
)
from ..utils.text import alpha_only, normalize
from . import endpoints
from .fetcher import Fetcher
from .parser import parse_profile_html

log = logging.getLogger(__name__)


@dataclass
class Account:
    """A verified public account, tagged with the province it was found for."""

    username: str
    province: str
    user_id: Optional[str] = None
    full_name: Optional[str] = None
    biography: Optional[str] = None
    followers: Optional[int] = None
    posts_total: Optional[int] = None
    is_private: bool = False
    is_verified: bool = False
    origin: str = "seed"          # seed | snowball | template
    score: float = 0.0
    related: list[dict] = field(default_factory=list)
    #: The 12 newest posts embedded in the profile page that verified this
    #: account -- the list the profile surface crawls when feed/user is
    #: login-walled. Already paid for; never re-fetched.
    inline_posts: list = field(default_factory=list)

    @property
    def profile_url(self) -> str:
        return endpoints.profile_url(self.username)


class AccountDiscovery:
    """Builds the crawl list for a province."""

    def __init__(self, cfg: Config, fetcher: Fetcher, stats: RunStats | None = None):
        self.cfg = cfg
        self.fetcher = fetcher
        self.stats = stats or RunStats()
        self._profile_cache: dict[str, Optional[dict]] = {}
        acc = cfg.accounts
        self.blocklist = {
            u.lower() for u in (acc.get("blocklist", {}) or {}).get("usernames", [])
        }
        self.snowball_cfg = acc.get("snowball", {}) or {}
        self.templates = (acc.get("username_templates", {}) or {}).get("patterns", [])
        disc = cfg.discovery
        self.discovery_cfg = disc
        self.min_followers = int(disc.get("min_followers", 0) or 0)
        self.skip_private = bool(disc.get("skip_private", True))

    # -- profile lookup ------------------------------------------------------
    def fetch_profile(self, username: str) -> Optional[dict]:
        """Resolve a username. ``None`` means it does not exist or is walled.

        Cached per run so a snowball that reaches the same account twice costs
        one request, not two.
        """
        key = username.lower()
        if key in self._profile_cache:
            return self._profile_cache[key]

        try:
            page = self.fetcher.get_html(
                endpoints.profile_url(username),
                referer=endpoints.BASE + "/",
                label=f"profile-page[{username}]",
            )
            profile = parse_profile_html(page, username)
        except NotFoundError:
            log.debug("@%s does not exist", username)
            profile = None
        except EndpointLoginWalled:
            # MUST precede the AuthRequiredError branch — it is a subclass, and
            # swallowing it here would repeat the 2026-08-12 failure where all 16
            # Lampung seeds were logged as "not available anonymously" and the run
            # produced zero records. An endpoint-wide wall is not a per-account
            # verdict, so it stops the province instead of silently emptying it.
            raise
        except (AuthRequiredError, BlockedError) as exc:
            # Recorded, not retried and not worked around.
            log.warning("@%s profile is not available anonymously: %s", username, exc)
            self.stats.bump_error(type(exc).__name__)
            profile = None
        except ScraperError as exc:
            log.warning("@%s profile lookup failed: %s", username, exc)
            self.stats.bump_error(type(exc).__name__)
            profile = None

        self._profile_cache[key] = profile
        return profile

    # -- scoring -------------------------------------------------------------
    def score_candidate(
        self,
        province: str,
        username: str,
        full_name: str | None = None,
        biography: str | None = None,
    ) -> float:
        """How likely is this account to post vacancies for this province?

        Two independent requirements — a job signal AND a geographic signal.
        An account scoring on only one of them cannot clear the default
        threshold of 2.0, which keeps generic national job boards out of a
        province's crawl list and keeps local non-job accounts out too.
        """
        haystack = " ".join(
            filter(None, [alpha_only(username.replace(".", " ").replace("_", " ")),
                          alpha_only(full_name), alpha_only(biography)])
        )
        if not haystack:
            return 0.0

        job_terms = self.cfg.keywords.get("query_templates", {}).get("job_terms", [])
        strong = self.cfg.keywords.get("signals", {}).get("strong", {}).get("terms", [])
        job_lexicon = {t.lower() for t in list(job_terms) + list(strong)}

        job_score = 0.0
        for term in job_lexicon:
            if term in haystack:
                job_score = max(job_score, 1.5 if " " in term else 1.0)

        geo_score = 0.0
        entry = self.cfg.province_entry(province)
        if entry:
            for alias in entry.get("aliases", []):
                if alias.lower() in haystack:
                    geo_score = max(geo_score, 1.5)
            for city in entry.get("cities", []):
                for alias in city.get("aliases", []) + [city["name"]]:
                    a = alias.lower()
                    # 4+ chars: "bdg"/"smg" style abbreviations collide too easily
                    # inside usernames to be trusted on their own.
                    if len(a) >= 4 and a in haystack:
                        geo_score = max(geo_score, 1.0)

        return round(job_score + geo_score, 3)

    # -- verification --------------------------------------------------------
    def verify(self, username: str, province: str, origin: str = "seed") -> Optional[Account]:
        profile = self.fetch_profile(username)
        if profile is None:
            return None

        if profile["is_private"] and self.skip_private:
            self.stats.bump("accounts_skipped_private")
            log.info("  @%s is private — skipped", username)
            return None

        followers = profile.get("followers") or 0
        if self.min_followers and followers < self.min_followers:
            log.info("  @%s has %s followers (< %d) — skipped",
                     username, followers, self.min_followers)
            return None

        return Account(
            username=profile.get("username") or username,
            province=province,
            user_id=profile["user_id"],
            full_name=profile.get("full_name"),
            biography=profile.get("biography"),
            followers=followers,
            posts_total=profile.get("posts_total"),
            is_private=profile["is_private"],
            is_verified=profile["is_verified"],
            origin=origin,
            score=self.score_candidate(
                province, username, profile.get("full_name"), profile.get("biography")
            ),
            related=profile.get("related_profiles", []),
            inline_posts=profile.get("inline_posts", []),
        )

    # -- the public entry point ---------------------------------------------
    def discover(self, province: str, limit: int | None = None,
                 is_done: Callable[[str], bool] | None = None) -> list[Account]:
        """Build the crawl list for one province.

        ``is_done`` reports whether this run's checkpoint already covers an
        account. Verifying one costs a full ~800KB profile page, and on a
        deferred pass (the batch runner re-runs a province that stopped early)
        every account crawled in the first pass would otherwise be fetched
        again only to be skipped. Those are dropped before the request.
        """
        limit = limit or int(self.cfg.scraper.get("max_accounts_per_province", 12))
        disc = self.cfg.discovery
        found: dict[str, Account] = {}

        seeds = self._seed_usernames(province)
        if disc.get("use_seeds", True) and seeds:
            already = [u for u in seeds if is_done and is_done(u)]
            if already:
                log.info("[%s] %d seed account(s) already done in this run's checkpoint — "
                         "not re-verified: %s", province, len(already), ", ".join("@" + u for u in already[:8]))
                limit = max(0, limit - len(already))
            log.info("[%s] verifying %d seed account(s)", province, len(seeds) - len(already))
            for username in seeds:
                if username.lower() in self.blocklist or len(found) >= limit:
                    continue
                if is_done and is_done(username):
                    continue
                account = self.verify(username, province, origin="seed")
                if account:
                    found[account.username.lower()] = account
                    self.stats.bump("accounts_seeded")
                    log.info("  ✓ @%-24s %8s followers  score=%.1f",
                             account.username, f"{account.followers:,}" if account.followers else "?",
                             account.score)

        if disc.get("use_snowball", True) and self.snowball_cfg.get("enabled", True):
            self._snowball(province, found, limit)

        if disc.get("use_templates", False) and len(found) < limit:
            self._templates(province, found, limit)

        accounts = sorted(found.values(), key=lambda a: (-a.score, -(a.followers or 0)))[:limit]
        if not accounts:
            log.warning(
                "[%s] no crawlable accounts. Add seeds under config/accounts.json → seeds[%r], "
                "or run: python scraper.py discover-accounts --province %r --write",
                province, province, province,
            )
        return accounts

    # -- sources -------------------------------------------------------------
    def _seed_usernames(self, province: str) -> list[str]:
        seeds = self.cfg.accounts.get("seeds", {}) or {}
        for key, value in seeds.items():
            if key.startswith("_"):
                continue
            if key.lower() == province.lower() and isinstance(value, list):
                return list(value)
        return []

    def _snowball(self, province: str, found: dict[str, Account], limit: int) -> None:
        """BFS over ``edge_related_profiles`` from the accounts found so far.

        Dormant since 2026-08-12: related profiles came from ``web_profile_info``
        and the SSR page that replaced it embeds none. The traversal is kept
        (it costs nothing on empty referral lists and revives the moment a
        surface carrying them is found), but discovery currently runs on seeds
        and templates alone — a real loss of reach, logged rather than hidden.
        """
        if not any(a.related for a in found.values()):
            log.info(
                "[%s] snowball skipped: no related-profile data on the surfaces Instagram "
                "still serves anonymously. Using seeds + templates only.", province,
            )
            return

        max_depth = int(self.snowball_cfg.get("max_depth", 2))
        per_seed = int(self.snowball_cfg.get("max_candidates_per_seed", 9))
        min_score = float(self.snowball_cfg.get("min_score", 2.0))

        frontier = list(found.values())
        visited = set(found.keys())
        depth = 0

        while frontier and depth < max_depth and len(found) < limit:
            depth += 1
            next_frontier: list[Account] = []
            for account in frontier:
                for candidate in account.related[:per_seed]:
                    username = (candidate.get("username") or "").strip()
                    key = username.lower()
                    if not username or key in visited or key in self.blocklist:
                        continue
                    visited.add(key)

                    # Score from the cheap metadata first; only spend a request
                    # on candidates that already look right.
                    prescore = self.score_candidate(
                        province, username, candidate.get("full_name")
                    )
                    if prescore < min_score:
                        log.debug("  · @%s snowball score %.1f < %.1f — not fetched",
                                  username, prescore, min_score)
                        continue
                    if candidate.get("is_private") and self.skip_private:
                        self.stats.bump("accounts_skipped_private")
                        continue
                    if len(found) >= limit:
                        break

                    verified = self.verify(username, province, origin="snowball")
                    if verified and verified.score >= min_score:
                        found[key] = verified
                        next_frontier.append(verified)
                        self.stats.bump("accounts_discovered")
                        log.info("  + @%-24s (snowball d%d) %8s followers  score=%.1f",
                                 verified.username, depth,
                                 f"{verified.followers:,}" if verified.followers else "?",
                                 verified.score)
            frontier = next_frontier

    def _templates(self, province: str, found: dict[str, Account], limit: int) -> None:
        """Probe generated usernames. Opt-in — one request per guess.

        Candidates are mostly misses (a guessed username usually doesn't exist),
        and each miss still costs a full round trip. Without a ceiling, a
        low-hit-rate province (few real "loker<city>"-style accounts) would scan
        every place x pattern combination — hundreds of requests — before giving
        up. ``max_candidates_tried`` bounds that cost; a province that runs out
        of budget below its target simply reports fewer seeds, which is honest,
        not a failure.
        """
        min_score = float(self.snowball_cfg.get("min_score", 2.0))
        max_tried = int(self.discovery_cfg.get("max_candidates_tried", 80) or 0)
        tried = 0
        for username in self.candidate_usernames(province):
            if len(found) >= limit:
                return
            if max_tried and tried >= max_tried:
                log.info("  · template budget (%d candidates) exhausted for %s — stopping",
                         max_tried, province)
                return
            key = username.lower()
            if key in found or key in self.blocklist:
                continue
            tried += 1
            account = self.verify(username, province, origin="template")
            if account and account.score >= min_score:
                found[key] = account
                self.stats.bump("accounts_discovered")
                log.info("  + @%-24s (template) score=%.1f", account.username, account.score)

    def _slugs_for_province(self, province: str) -> list[str]:
        """Every name worth trying as a username slug: official names first,
        then each place's short colloquial aliases.

        Real accounts overwhelmingly use the name people actually type, not the
        administrative one — ``lokerjogja`` exists, ``lokerdiyogyakarta``
        doesn't. Official-name-only generation was verified live to under-serve
        provinces with a well-known nickname (DI Yogyakarta -> only "jogja"-style
        accounts exist, not "di-yogyakarta"-style). Long descriptive aliases
        ("kota bandung") are skipped — they duplicate the canonical-name slug
        and don't add new candidates, just requests.
        """
        entry = self.cfg.province_entry(province)
        if not entry:
            return [normalize(province, keep_newlines=False).replace(" ", "")]

        slugs: list[str] = []
        seen: set[str] = set()

        def add(name: str) -> None:
            slug = normalize(name, keep_newlines=False).replace(" ", "").replace(".", "")
            if slug and slug not in seen:
                seen.add(slug)
                slugs.append(slug)

        def short_aliases(name: str, aliases: list[str], limit: int = 3) -> list[str]:
            name_norm = normalize(name, keep_newlines=False)
            candidates = sorted(
                {a.lower() for a in aliases if a.lower() != name_norm and len(a) <= 12},
                key=lambda a: (len(a), a),  # deterministic: length, then alphabetical
            )
            return candidates[:limit]

        add(entry["name"])
        for alias in short_aliases(entry["name"], entry.get("aliases", [])):
            add(alias)

        wanted = {c.lower() for c in self.cfg.cities} if self.cfg.cities else None
        for city in entry.get("cities", []):
            if wanted is not None and city["name"].lower() not in wanted:
                continue
            add(city["name"])
            for alias in short_aliases(city["name"], city.get("aliases", [])):
                add(alias)

        return slugs

    def candidate_usernames(self, province: str) -> list[str]:
        """Template-generated candidates for a province, official names first."""
        out: list[str] = []
        seen: set[str] = set()
        for slug in self._slugs_for_province(province):
            for pattern in self.templates:
                candidate = pattern.format(slug=slug)
                if candidate not in seen:
                    seen.add(candidate)
                    out.append(candidate)
        return out


def merge_into_accounts_config(
    accounts_cfg: dict, province: str, usernames: Iterable[str]
) -> dict:
    """Add verified usernames under ``seeds[province]`` without losing existing ones."""
    seeds = accounts_cfg.setdefault("seeds", {})
    existing = seeds.get(province)
    if not isinstance(existing, list):
        existing = []
    merged = list(dict.fromkeys([*existing, *usernames]))
    seeds[province] = merged
    return accounts_cfg
