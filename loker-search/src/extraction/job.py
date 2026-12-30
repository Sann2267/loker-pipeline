"""Job-vacancy classification.

Scoring is additive over **distinct** terms found — a caption that says "loker"
eight times scores once, so spammy repetition cannot manufacture confidence.
Four positive tiers and one negative tier, all weighted in
``config/keywords.json``:

    strong      3.0   "lowongan kerja", "loker", "dibutuhkan", "open recruitment"
    medium      1.5   "hiring", "kualifikasi", "kirim cv", "gaji"
    occupation  1.0   "admin", "kasir", "teknisi", "programmer"
    structure   0.75  "usia maks", "jam kerja", "bersedia ditempatkan"
    negative   -3.5   "giveaway", "investasi", "jasa pembuatan cv", "kena phk"

The raw sum is squashed to 0..1 by a logistic curve so the threshold in
``settings.yaml`` behaves like a probability:

    confidence = 1 / (1 + exp(-(raw - midpoint) / steepness))

With the shipped midpoint 3.0 / steepness 1.6, one strong term alone lands at
0.50, a strong term plus any medium term clears 0.60, and an occupation term on
its own stays at 0.22. That is the intended shape: "loker" alone is suggestive,
"loker" + "kualifikasi" is a vacancy, "admin" alone is not.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from typing import Any

from ..utils.text import alpha_only, hashtags_as_text, repair_ocr_spacing

log = logging.getLogger(__name__)


@dataclass
class Classification:
    is_job_post: bool
    confidence: float
    raw_score: float
    signals: list[str] = field(default_factory=list)
    negatives: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "is_job_post": self.is_job_post,
            "job_confidence": round(self.confidence, 4),
            "job_signals": self.signals,
        }


def _compile_terms(terms: list[str]) -> list[tuple[str, re.Pattern[str]]]:
    """Word-boundary patterns so "cs" does not match "cscsc" and "pt" not "opt"."""
    compiled = []
    for term in terms:
        escaped = re.escape(term.lower())
        compiled.append((term.lower(), re.compile(rf"(?<!\w){escaped}(?!\w)")))
    return compiled


class JobClassifier:
    """Keyword-and-weight classifier driven entirely by ``config/keywords.json``."""

    def __init__(self, keywords: dict, classification_cfg: dict | None = None):
        cfg = classification_cfg or {}
        self.threshold = float(cfg.get("minimum_confidence", 0.60))
        self.midpoint = float(cfg.get("score_midpoint", 3.0))
        self.steepness = max(0.01, float(cfg.get("score_steepness", 1.6)))
        self.include_ocr = bool(cfg.get("include_ocr_text", True))

        signals = keywords.get("signals", {})
        self.tiers: list[tuple[str, float, list[tuple[str, re.Pattern[str]]]]] = []
        for tier_name in ("strong", "medium", "occupation", "structure"):
            tier = signals.get(tier_name) or {}
            weight = float(tier.get("_weight", 1.0))
            terms = [t for t in tier.get("terms", []) if t]
            if terms:
                self.tiers.append((tier_name, weight, _compile_terms(terms)))

        neg = keywords.get("negative", {}) or {}
        self.negative_weight = float(neg.get("_weight", -3.5))
        self.negative_terms = _compile_terms([t for t in neg.get("terms", []) if t])

    # -- scoring -------------------------------------------------------------
    def build_haystack(
        self,
        caption: str | None,
        hashtags: list[str] | None = None,
        ocr_text: str | None = None,
        account_name: str | None = None,
    ) -> str:
        """Everything publicly available about the post, normalised for matching.

        Hashtags are split (``#LokerCimahi`` → ``loker cimahi``) because the raw
        tag never matches a multi-word term. OCR text is re-spaced first, since
        the engine drops word breaks inside dense flyers.
        """
        parts = [alpha_only(caption)]
        if hashtags:
            parts.append(alpha_only(hashtags_as_text(hashtags)))
        if ocr_text and self.include_ocr:
            parts.append(alpha_only(repair_ocr_spacing(ocr_text)))
        if account_name:
            parts.append(alpha_only(account_name))
        return " ".join(p for p in parts if p)

    def score(self, haystack: str) -> tuple[float, list[str], list[str]]:
        raw = 0.0
        hits: list[str] = []
        negatives: list[str] = []

        for tier_name, weight, patterns in self.tiers:
            for term, pattern in patterns:
                if pattern.search(haystack):
                    raw += weight
                    hits.append(f"{tier_name}:{term}")

        for term, pattern in self.negative_terms:
            if pattern.search(haystack):
                raw += self.negative_weight
                negatives.append(term)

        return raw, hits, negatives

    def confidence(self, raw_score: float) -> float:
        try:
            return 1.0 / (1.0 + math.exp(-(raw_score - self.midpoint) / self.steepness))
        except OverflowError:
            return 0.0 if raw_score < self.midpoint else 1.0

    def classify(
        self,
        caption: str | None,
        hashtags: list[str] | None = None,
        ocr_text: str | None = None,
        account_name: str | None = None,
    ) -> Classification:
        haystack = self.build_haystack(caption, hashtags, ocr_text, account_name)
        if not haystack:
            return Classification(False, 0.0, 0.0, [], [])

        raw, hits, negatives = self.score(haystack)
        conf = self.confidence(raw)
        return Classification(
            is_job_post=conf >= self.threshold,
            confidence=conf,
            raw_score=round(raw, 3),
            signals=hits[:40],
            negatives=negatives,
        )
