"""Typed records for every stage of the pipeline (PHASE 4, 11, 16). Plain
dataclasses, no ORM -- storage.py maps these onto the SQLite schema and the
JSON/CSV exports.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class InlinePost:
    pk: str
    code: str | None
    taken_at: int | None  # unix seconds
    caption: str | None
    hashtags: list[str] = field(default_factory=list)


@dataclass
class ProfileFacts:
    """Raw, first-party facts from one ``web_profile_info`` call. Nothing here
    is inferred -- every field is either present in the response or ``None``.
    """

    user_id: str
    username: str
    full_name: str | None
    biography: str | None
    is_private: bool
    is_verified: bool
    followers: int | None
    posts_total: int | None
    ig_category: str | None  # Instagram's own category_name, e.g. "Employment agency"
    external_url: str | None
    related_profiles: list[dict] = field(default_factory=list)
    inline_posts: list[InlinePost] = field(default_factory=list)


@dataclass
class Candidate:
    """A username worth checking, before we know if it exists (PHASE 4)."""

    username: str
    origin: str  # "template" | "snowball"
    matched_province: str
    matched_region: str  # regency/city name the candidate was generated for, or "province-wide"
    source_query: str  # the pattern used, or "related_profiles of @<seed>"
    discovered_at: str = field(default_factory=now_iso)


@dataclass
class EvidenceRecord:
    account_username: str
    evidence_type: str  # profile_bio | profile_category | inline_post | hashtag | corroboration
    source_type: str  # instagram_profile | instagram_post
    evidence_text: str
    region: str | None
    points: int
    collected_at: str = field(default_factory=now_iso)


@dataclass
class AccountRecord:
    """One row of the final, auditable dataset (PHASE 17 master dataset)."""

    username: str
    display_name: str | None
    profile_url: str
    province: str
    primary_region: str  # single best-scope regency/city, or "province-wide"
    observed_regions: list[str]
    category: str  # A..G
    verification_level: str  # VERIFIED_HIGH | VERIFIED | POSSIBLE | REJECTED
    confidence_score: int
    activity_status: str  # ACTIVE | POSSIBLY_ACTIVE | INACTIVE | UNKNOWN
    followers: int | None
    posts_total: int | None
    is_private: bool
    ig_category: str | None
    low_reach: bool
    origin: str
    discovered_at: str
    last_verified_at: str
    evidence_count: int
    collection_eligibility: str  # SUPPORTED | REQUIRES_OFFICIAL_API | EXTERNAL_SOURCE_ONLY | UNKNOWN


@dataclass
class RejectedCandidate:
    username: str
    candidate_province: str
    candidate_region: str
    rejection_reason: str
    evidence: str
    reviewed_at: str = field(default_factory=now_iso)
