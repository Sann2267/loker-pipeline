"""Output schema.

Two models:

* :class:`RawPost` — what the Instagram feed endpoint actually gives us, parsed
  but not interpreted. Field names mirror upstream so a shape change is visible.
* :class:`JobPost` — the normalised output record. Every interpreted field
  defaults to ``None``; nothing is ever inferred to fill a gap.

``JobPost`` uses ``extra="forbid"`` so a typo in an extractor raises instead of
silently adding a field nobody consumes.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

SCRAPER_VERSION = "1.0.0"


class RawPost(BaseModel):
    """Instagram feed item, parsed. Upstream field names preserved."""

    model_config = ConfigDict(extra="allow")

    pk: str
    code: Optional[str] = None
    taken_at: Optional[int] = None
    media_type: Optional[int] = None
    product_type: Optional[str] = None
    caption_text: Optional[str] = None
    username: Optional[str] = None
    full_name: Optional[str] = None
    user_pk: Optional[str] = None
    like_count: Optional[int] = None
    comment_count: Optional[int] = None
    location_name: Optional[str] = None
    location_lat: Optional[float] = None
    location_lng: Optional[float] = None
    image_urls: list[str] = Field(default_factory=list)
    published_at: Optional[_dt.datetime] = None
    #: Which surface this came from: "feed" (feed/user JSON), "profile" (the
    #: 12 posts embedded in the signed-out profile page) or "post_page" (the
    #: full node from a signed-out /p/<code>/ page).
    surface: Optional[str] = None
    #: True for a profile-surface post: it carries only a cover image and a
    #: day-precision date, and must be re-read from its post page before use.
    needs_detail: bool = False

    @property
    def post_url(self) -> Optional[str]:
        return f"https://www.instagram.com/p/{self.code}/" if self.code else None


class JobPost(BaseModel):
    """One normalised, deduplicated output record.

    Field order here is the field order in the CSV export and the SQLite table.
    """

    model_config = ConfigDict(extra="forbid")

    # -- identity ------------------------------------------------------------
    post_id: Optional[str] = None
    post_url: Optional[str] = None
    account_username: Optional[str] = None
    account_display_name: Optional[str] = None

    # -- time ----------------------------------------------------------------
    published_at: Optional[str] = None        # UTC ISO-8601, "…Z"
    published_at_local: Optional[str] = None  # same instant in scraper.timezone
    scraped_at: Optional[str] = None          # UTC ISO-8601, "…Z"

    # -- geography -----------------------------------------------------------
    province: Optional[str] = None
    city: Optional[str] = None
    location_confidence: float = 0.0
    location_evidence: list[str] = Field(default_factory=list)
    ig_location_name: Optional[str] = None

    # -- classification ------------------------------------------------------
    is_job_post: bool = False
    job_confidence: float = 0.0
    job_signals: list[str] = Field(default_factory=list)

    # -- the vacancy ---------------------------------------------------------
    job_title: Optional[str] = None
    company_name: Optional[str] = None
    employment_type: Optional[str] = None
    salary: Optional[str] = None

    description: Optional[str] = None
    requirements: Optional[str] = None
    application_method: Optional[str] = None
    contact_information: Optional[dict[str, Any]] = None

    # -- source content ------------------------------------------------------
    caption: Optional[str] = None
    hashtags: list[str] = Field(default_factory=list)
    mentions: list[str] = Field(default_factory=list)

    image_urls: list[str] = Field(default_factory=list)
    image_ocr_text: Optional[str] = None      # RAW OCR output, never overwritten
    image_ocr_slides: list[str] = Field(default_factory=list)  # one entry per OCR'd carousel image, in order
    ocr_status: Optional[str] = None          # ok | failed | skipped | disabled

    # -- provenance ----------------------------------------------------------
    source: str = "instagram"
    source_url: Optional[str] = None
    source_account_province: Optional[str] = None
    extraction_source: Optional[str] = None   # caption | ocr | caption+ocr | none
    scraper_version: str = SCRAPER_VERSION
    media_type: Optional[str] = None          # image | video | carousel
    like_count: Optional[int] = None
    comment_count: Optional[int] = None

    @field_validator("job_confidence", "location_confidence")
    @classmethod
    def _clamp(cls, v: float) -> float:
        return max(0.0, min(1.0, float(v)))

    @field_validator(
        "job_title", "company_name", "employment_type", "salary",
        "description", "requirements", "application_method", "caption",
        "image_ocr_text", "city", "province",
        mode="before",
    )
    @classmethod
    def _empty_to_none(cls, v: Any) -> Any:
        """An empty string is missing data — store ``null``, never ``""``."""
        if isinstance(v, str) and not v.strip():
            return None
        return v

    def to_row(self) -> dict[str, Any]:
        """Flat dict for CSV/SQLite: lists joined, dicts JSON-encoded."""
        import json as _json

        data = self.model_dump()
        for key in ("hashtags", "mentions", "image_urls", "image_ocr_slides", "job_signals", "location_evidence"):
            data[key] = " | ".join(data.get(key) or [])
        contact = data.get("contact_information")
        data["contact_information"] = _json.dumps(contact, ensure_ascii=False) if contact else None
        return data


#: Column order for CSV export and the SQLite schema. Single source of truth.
OUTPUT_FIELDS: list[str] = list(JobPost.model_fields.keys())
