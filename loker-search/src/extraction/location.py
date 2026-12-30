"""Province and city detection.

Five independent evidence sources vote, each weighted in
``settings.yaml → location_detection.weights``:

    caption text          the job's own words ("Penempatan: Cimahi Selatan")
    hashtags              #LokerCimahi — split before matching
    OCR text              the flyer, which often names the location the caption omits
    Instagram geotag      location.name — the POSTER's tag, not the job site
    account province      which province's crawl list this account came from

Two failure modes this guards against:

* **Ambiguous aliases.** "Batu" is a city in Jawa Timur and the Indonesian word
  for stone; "Kuningan" is a regency in Jawa Barat and a business district in
  Jakarta. Aliases listed in ``locations.json → ambiguous_aliases`` score at
  ``ambiguous_penalty`` (0.35×) unless a geo prefix precedes them ("kota Batu")
  or they appear inside a hashtag, where a bare word is unlikely to be
  incidental.

* **Guessing.** Below ``min_province_score`` the province stays ``None``. A null
  province is a usable signal; a wrong one silently corrupts every downstream
  count.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Optional

from ..utils.text import alpha_only, hashtags_as_text, repair_ocr_spacing

log = logging.getLogger(__name__)


@dataclass
class Alias:
    text: str
    province: str
    city: Optional[str]
    is_province_alias: bool
    ambiguous: bool
    pattern: re.Pattern[str] = field(repr=False, default=None)  # type: ignore[assignment]


@dataclass
class LocationResult:
    province: Optional[str] = None
    city: Optional[str] = None
    confidence: float = 0.0
    evidence: list[str] = field(default_factory=list)
    province_scores: dict[str, float] = field(default_factory=dict)


class LocationDetector:
    """Alias index over ``config/locations.json`` + weighted multi-source voting."""

    def __init__(self, locations: dict, detection_cfg: dict | None = None):
        cfg = detection_cfg or {}
        w = cfg.get("weights", {}) or {}
        self.w_caption_prov = float(w.get("caption_province", 3.0))
        self.w_caption_city = float(w.get("caption_city", 2.5))
        self.w_tag_prov = float(w.get("hashtag_province", 2.5))
        self.w_tag_city = float(w.get("hashtag_city", 2.0))
        self.w_ocr_prov = float(w.get("ocr_province", 2.0))
        self.w_ocr_city = float(w.get("ocr_city", 1.75))
        self.w_geotag = float(w.get("ig_geotag", 1.5))
        self.w_account = float(w.get("account_province", 1.0))
        self.ambiguous_penalty = float(cfg.get("ambiguous_penalty", 0.35))
        self.min_score = float(cfg.get("min_province_score", 1.0))

        self.ambiguous = {a.lower() for a in locations.get("ambiguous_aliases", [])}
        prefixes = locations.get("geo_prefixes", [])
        self._prefix_re = (
            re.compile(r"(?:" + "|".join(re.escape(p.lower()) for p in prefixes) + r")\s+$")
            if prefixes else None
        )

        self.aliases: list[Alias] = []
        for prov in locations.get("provinces", []):
            name = prov["name"]
            for alias in {*(prov.get("aliases") or []), name}:
                self._add(alias, name, None, True)
            for city in prov.get("cities", []):
                for alias in {*(city.get("aliases") or []), city["name"]}:
                    self._add(alias, name, city["name"], False)

        # Longest alias first: "bandung barat" must win over "bandung".
        self.aliases.sort(key=lambda a: -len(a.text))

    def _add(self, alias: str, province: str, city: Optional[str], is_province: bool) -> None:
        text = alias.strip().lower()
        if len(text) < 2:
            return
        self.aliases.append(
            Alias(
                text=text,
                province=province,
                city=city,
                is_province_alias=is_province,
                ambiguous=text in self.ambiguous,
                pattern=re.compile(rf"(?<!\w){re.escape(text)}(?!\w)"),
            )
        )

    # -- matching ------------------------------------------------------------
    def _match_source(
        self,
        text: str | None,
        province_weight: float,
        city_weight: float,
        source: str,
        scores: dict[str, float],
        city_scores: dict[tuple[str, str], float],
        evidence: list[str],
        *,
        treat_ambiguous_as_certain: bool = False,
    ) -> None:
        haystack = alpha_only(text)
        if not haystack:
            return

        consumed: list[tuple[int, int]] = []
        for alias in self.aliases:
            for m in alias.pattern.finditer(haystack):
                start, end = m.span()
                # A longer alias already claimed this span ("bandung barat"
                # must not also score "bandung").
                if any(s <= start and end <= e for s, e in consumed):
                    continue
                consumed.append((start, end))

                weight = province_weight if alias.is_province_alias else city_weight
                if alias.ambiguous and not treat_ambiguous_as_certain:
                    prefixed = bool(self._prefix_re and self._prefix_re.search(haystack[:start]))
                    if not prefixed:
                        weight *= self.ambiguous_penalty

                scores[alias.province] = scores.get(alias.province, 0.0) + weight
                if alias.city:
                    key = (alias.province, alias.city)
                    city_scores[key] = city_scores.get(key, 0.0) + weight
                evidence.append(f"{source}:{alias.text}→{alias.city or alias.province}({weight:.2f})")
                break  # one hit per alias per source; repetition is not evidence

    def detect(
        self,
        caption: str | None = None,
        hashtags: list[str] | None = None,
        ocr_text: str | None = None,
        ig_location_name: str | None = None,
        account_province: str | None = None,
    ) -> LocationResult:
        scores: dict[str, float] = {}
        city_scores: dict[tuple[str, str], float] = {}
        evidence: list[str] = []

        self._match_source(caption, self.w_caption_prov, self.w_caption_city,
                           "caption", scores, city_scores, evidence)
        # Inside a hashtag a bare "batu"/"solo" is almost never the common word.
        self._match_source(hashtags_as_text(hashtags or []), self.w_tag_prov, self.w_tag_city,
                           "hashtag", scores, city_scores, evidence,
                           treat_ambiguous_as_certain=True)
        self._match_source(repair_ocr_spacing(ocr_text), self.w_ocr_prov, self.w_ocr_city,
                           "ocr", scores, city_scores, evidence)
        # The geotag string is already a place name, so ambiguity does not apply.
        self._match_source(ig_location_name, self.w_geotag, self.w_geotag,
                           "geotag", scores, city_scores, evidence,
                           treat_ambiguous_as_certain=True)

        if account_province:
            scores[account_province] = scores.get(account_province, 0.0) + self.w_account
            evidence.append(f"account:{account_province}({self.w_account:.2f})")

        if not scores:
            return LocationResult()

        province, top = max(scores.items(), key=lambda kv: kv[1])
        if top < self.min_score:
            return LocationResult(province_scores=scores, evidence=evidence)

        city = None
        candidates = {k: v for k, v in city_scores.items() if k[0] == province}
        if candidates:
            city = max(candidates.items(), key=lambda kv: kv[1])[0][1]

        # Confidence = share of total evidence held by the winner. A post that
        # names three provinces yields a low number even though one wins.
        total = sum(scores.values()) or 1.0
        confidence = min(1.0, top / total)

        return LocationResult(
            province=province,
            city=city,
            confidence=round(confidence, 4),
            evidence=evidence[:30],
            province_scores={k: round(v, 3) for k, v in scores.items()},
        )
