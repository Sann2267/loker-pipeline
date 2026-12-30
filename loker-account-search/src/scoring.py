"""PHASE 6/7/9/12 -- geographic + job-relevance evidence extraction,
category classification, and the transparent confidence-score formula.

Everything here reads ONLY first-party data already sitting in a single
``web_profile_info`` response (bio, full_name, IG's own ``category_name``,
and the up-to-12 inline posts with real captions/hashtags/timestamps) --
no WebSearch, no third-party site, no second network call. This is exactly
the "post-level evidence analysis" PHASE 6 asks for, since IG's profile
endpoint already inlines the account's most recent posts.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from .config import Config
from .models import EvidenceRecord, ProfileFacts

RECENT_DAYS_DEFAULT = 30

# Aliases short/generic enough to collide with unrelated topics if trusted
# alone (proven live: @lokermetro's bio was "INFO BERITA LOKER JABODETABEK"
# -- a Jakarta-area account, matched only because "metro" is also a generic
# transit word). These still count as regency evidence, but never as the
# ONLY evidence that assigns an account to the province -- the literal
# province name (or a long, unambiguous regency alias) must also appear.
AMBIGUOUS_ALIASES = {"metro", "liwa"}


@dataclass
class GeoMatch:
    region_name: str
    alias_matched: str
    ambiguous: bool


def _find_geo_matches(text: str, province_entry: dict) -> list[GeoMatch]:
    hay = text.lower()
    matches: list[GeoMatch] = []
    for alias in province_entry.get("aliases", []):
        if alias.lower() in hay:
            matches.append(GeoMatch(province_entry["name"], alias, ambiguous=False))
            break
    for regency in province_entry.get("regencies", []):
        for alias in [regency["name"], *regency.get("aliases", [])]:
            a = alias.lower()
            if len(a) >= 4 and a in hay:
                matches.append(GeoMatch(regency["name"], alias, ambiguous=a in AMBIGUOUS_ALIASES))
                break
    return matches


def _job_term_hits(text: str, cfg: Config) -> tuple[int, list[str]]:
    hay = text.lower()
    hits = []
    score = 0
    for term in cfg.keywords["job_terms_strong"]:
        if term in hay:
            hits.append(term)
            score = max(score, 2)
    for term in cfg.keywords["job_terms_medium"]:
        if term in hay:
            hits.append(term)
            score = max(score, 1)
    return score, hits


def _career_advice_hits(text: str, cfg: Config) -> list[str]:
    hay = text.lower()
    return [t for t in cfg.keywords["career_advice_terms"] if t in hay]


@dataclass
class ScoringResult:
    province_confirmed: bool
    primary_region: str
    observed_regions: list[str]
    category: str
    confidence_score: int
    activity_status: str
    evidence: list[EvidenceRecord]
    reject_reason: str | None = None


def score_profile(
    cfg: Config,
    profile: ProfileFacts,
    target_province: str,
    corroborated: bool = False,
) -> ScoringResult:
    entry = cfg.province(target_province)
    if entry is None:
        raise KeyError(target_province)

    weights = cfg.settings["scoring"]["weights"]
    recent_days = cfg.settings["scoring"].get("recent_days", RECENT_DAYS_DEFAULT)
    evidence: list[EvidenceRecord] = []
    username = profile.username

    bio_name_text = " ".join(filter(None, [profile.full_name, profile.biography]))
    bio_matches = _find_geo_matches(bio_name_text, entry)
    # PHASE 9/10 geographic gate: the literal province name (or a long,
    # unambiguous regency name) must appear in the profile itself -- a short
    # ambiguous alias alone (e.g. "metro") is not sufficient proof.
    strong_bio_match = any(
        m.region_name == entry["name"] or not m.ambiguous for m in bio_matches
    )

    all_post_text = "\n".join(p.caption or "" for p in profile.inline_posts)
    post_matches = _find_geo_matches(all_post_text, entry)
    province_confirmed = strong_bio_match or any(
        m.region_name == entry["name"] or not m.ambiguous for m in post_matches
    )

    if not province_confirmed:
        reason = (
            f"no unambiguous evidence of {entry['name']} in bio/full_name/recent captions "
            f"(bio_matches={[m.alias_matched for m in bio_matches]}, "
            f"post_matches={[m.alias_matched for m in post_matches]})"
        )
        return ScoringResult(
            province_confirmed=False,
            primary_region="unknown",
            observed_regions=[],
            category="G",
            confidence_score=0,
            activity_status="UNKNOWN",
            evidence=[],
            reject_reason=reason,
        )

    score = 0

    # --- signal 1: profile identifies region (bio/name) ---------------------
    if bio_matches:
        pts = weights["profile_identifies_region"]
        score += pts
        evidence.append(
            EvidenceRecord(
                account_username=username,
                evidence_type="profile_bio",
                source_type="instagram_profile",
                evidence_text=f"bio/full_name mentions: {[m.alias_matched for m in bio_matches]!r} "
                f"| bio={profile.biography!r} full_name={profile.full_name!r}",
                region=bio_matches[0].region_name,
                points=pts,
            )
        )

    # --- regions observed anywhere (bio + posts) -----------------------------
    all_matches = bio_matches + post_matches
    observed_regions = sorted({m.region_name for m in all_matches if m.region_name != entry["name"]})
    regency_hits = [m for m in all_matches if m.region_name != entry["name"]]
    if regency_hits:
        from collections import Counter

        primary_region = Counter(m.region_name for m in regency_hits).most_common(1)[0][0]
    else:
        primary_region = "province-wide"

    # --- signal 2/3: job posts + recency -------------------------------------
    now = time.time()
    job_posts = []
    for post in profile.inline_posts:
        job_score, hits = _job_term_hits(post.caption or "", cfg)
        if job_score > 0:
            job_posts.append((post, hits))

    if len(job_posts) >= 2:
        pts = weights["multiple_regional_job_posts"]
        score += pts
        evidence.append(
            EvidenceRecord(
                account_username=username,
                evidence_type="inline_post",
                source_type="instagram_post",
                evidence_text=f"{len(job_posts)} of {len(profile.inline_posts)} recent posts contain job-vacancy "
                f"language, e.g. post {job_posts[0][0].code!r}: {(job_posts[0][0].caption or '')[:160]!r}",
                region=primary_region,
                points=pts,
            )
        )

    recent_job_posts = [
        p for p, _ in job_posts if p.taken_at and (now - p.taken_at) <= recent_days * 86400
    ]
    if recent_job_posts:
        pts = weights["recent_relevant_job_post"]
        score += pts
        newest = max(recent_job_posts, key=lambda p: p.taken_at or 0)
        evidence.append(
            EvidenceRecord(
                account_username=username,
                evidence_type="inline_post",
                source_type="instagram_post",
                evidence_text=f"post {newest.code!r} published within {recent_days}d: {(newest.caption or '')[:160]!r}",
                region=primary_region,
                points=pts,
            )
        )

    # --- signal 4: consistent regional hashtags -------------------------------
    hashtag_geo_posts = 0
    seen_hashtags: set[str] = set()
    for post in profile.inline_posts:
        for h in post.hashtags:
            matched = _find_geo_matches("#" + h, entry)
            if matched:
                hashtag_geo_posts += 1
                seen_hashtags.update(m.alias_matched for m in matched)
                break
    if hashtag_geo_posts >= 2:
        pts = weights["consistent_regional_hashtags"]
        score += pts
        evidence.append(
            EvidenceRecord(
                account_username=username,
                evidence_type="hashtag",
                source_type="instagram_post",
                evidence_text=f"{hashtag_geo_posts} posts carry a {entry['name']}-region hashtag "
                f"(e.g. {sorted(seen_hashtags)[:5]!r})",
                region=primary_region,
                points=pts,
            )
        )

    # --- signal 5: independent corroboration ----------------------------------
    if corroborated:
        pts = weights["independent_corroboration"]
        score += pts
        evidence.append(
            EvidenceRecord(
                account_username=username,
                evidence_type="corroboration",
                source_type="instagram_profile",
                evidence_text="discovered independently via more than one discovery channel "
                "(template generation AND snowball, or referenced by multiple verified accounts)",
                region=primary_region,
                points=pts,
            )
        )

    # --- signal 6: active account ----------------------------------------------
    newest_post = max(
        (p for p in profile.inline_posts if p.taken_at), key=lambda p: p.taken_at, default=None
    )
    if newest_post and (now - newest_post.taken_at) <= 14 * 86400:
        activity_status = "ACTIVE"
        pts = weights["active_account"]
        score += pts
        evidence.append(
            EvidenceRecord(
                account_username=username,
                evidence_type="inline_post",
                source_type="instagram_post",
                evidence_text=f"most recent post {newest_post.code!r} within 14 days",
                region=primary_region,
                points=pts,
            )
        )
    elif newest_post and (now - newest_post.taken_at) <= recent_days * 86400:
        activity_status = "POSSIBLY_ACTIVE"
    elif newest_post:
        activity_status = "INACTIVE"
    else:
        activity_status = "UNKNOWN"

    # --- category classification (PHASE 7) --------------------------------
    category = _classify_category(profile, cfg, job_posts, entry, observed_regions)

    return ScoringResult(
        province_confirmed=True,
        primary_region=primary_region,
        observed_regions=observed_regions,
        category=category,
        confidence_score=min(100, score),
        activity_status=activity_status,
        evidence=evidence,
    )


_AGENCY_IG_CATEGORIES = {"employment agency", "recruiter", "staffing agency", "consulting agency"}
_COMPANY_IG_CATEGORIES = {
    "local business", "product/service", "shopping & retail", "restaurant",
    "grocery store", "clothing (brand)", "food & beverage company", "hotel",
}


def _classify_category(
    profile: ProfileFacts, cfg: Config, job_posts: list, entry: dict, observed_regions: list[str]
) -> str:
    ig_cat = (profile.ig_category or "").strip().lower()
    bio_name_text = " ".join(filter(None, [profile.full_name, profile.biography])).lower()

    if ig_cat in _AGENCY_IG_CATEGORIES or "penyalur kerja" in bio_name_text or "pjtki" in bio_name_text:
        return "E"  # recruitment agency
    if ig_cat in _COMPANY_IG_CATEGORIES:
        return "D"  # company recruitment account

    career_hits = _career_advice_hits(bio_name_text, cfg)
    if career_hits and len(job_posts) < 2:
        return "F"  # education / career information, not a vacancy source

    if len(observed_regions) > 1:
        return "B"  # multi-regional aggregator (spans several regencies)
    return "A"  # regional aggregator (province/regency scoped)
