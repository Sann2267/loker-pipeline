"""What may stand under "Lokasi / Penempatan", against the placement taxonomy.

``config/placement.json`` is the taxonomy: the markers that make a line an
address, the words that name a placement or a landmark, and the phrases that
can never be either. Nothing is hardcoded here on purpose — a wrong call
should be fixed by editing JSON, the way ``category_keywords.json`` grows for
:mod:`src.cleaning.taxonomy`.

Why a rule is needed at all: whatever sits under a flyer's location heading
is the least predictable text in the post. Every location line on the 497
live listings was pulled down and counted on 2026-09-15 — 471 occurrences,
327 distinct — and what the block actually held, as often as an address, was
the qualifications ("Usia maksimal 40 Tahun"), the anti-fraud notice ("Jangan
tergiur insentif yg tidak masuk akal"), the schedule ("BATCH 1: 10.00 WIB"),
slogans, product names and the artwork the OCR read back in.

Matching is staged, most decisive first, and stops at the first hit:

1. **never** — the line says something that cannot be a placement: a fraud
   warning, a form link, a date, a training session, an advert. This wins
   outright, because "Lokasi pendaftaran: bit.ly/…" says *lokasi* and means
   a form.
2. **alamat** — a street marker ("Jl.", "Kec.", "No. 12", a postcode). The
   OCR's "JI." for "Jl." is in the taxonomy too.
3. **tempat** — a known city, regency or province written anywhere in the
   line, from ``locations.json``. This is what keeps "Apotek Wayhalim, Kota
   Bandar Lampung", where the shop's name would otherwise sink the city.
4. **syarat** — a qualification or a duty ("Usia maksimal 40 Tahun",
   "Bertanggung jawab terhadap penanganan barang"), which flyers print under
   the location heading as often as anywhere else. Asked only here, because
   the requirement vocabulary holds words that street names and landmarks use
   too — "Jl. Pendidikan" and "seberang Bakso Pak Min" are already kept by
   stages 2 and 3 before this can reach them.
5. **penempatan** — a placement said in words ("Penempatan", "Cabang") or the
   landmark a flyer gives instead of a street ("sebelah", "seberang",
   "Patokan:").
6. **fallback** — not a placement, so it goes.

The cost of stage 5 is a village name no gazetteer holds ("Cinambo DC",
"Kuala Dua"): nine lines out of the 471, against some 150 occurrences of
junk. Those listings still carry their city in the city column, which is why
the trade is worth making.

Every verdict carries the stage that decided it and the entry that matched,
so a bad call can be traced to the taxonomy entry responsible.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / "config" / "placement.json"

#: Sections the taxonomy must carry. "never" is tried first and overrules
#: the rest; "syarat" is tried late, after a line has had its chance to be
#: recognised as an address or a place.
STAGES = ("never", "alamat", "syarat", "penempatan")
REQUIRED = ("never", "alamat", "penempatan")

#: Used only when the taxonomy file is missing, so a checkout without config
#: still cleans instead of crashing. Deliberately minimal.
FALLBACK_TAXONOMY = {
    "never": {"dasar": ["penipuan", "lowongan", "https?://", "scan", r"^image\s*\d+$"]},
    "alamat": {"dasar": [r"jl\.?", "jalan", r"kec\.?", "desa", r"no\.?\s*\d+"]},
    "penempatan": {"dasar": ["penempatan", "lokasi", "cabang", "area", "dekat", "sebelah"]},
}

#: Whether an entry is written as a regex rather than as a plain word.
_IS_PATTERN = re.compile(r"[\\^$*+?()\[\]{}|]")


def compile_entry(text: str) -> "re.Pattern[str]":
    """One taxonomy entry, as a pattern that only matches at a word start.

    Without the leading boundary "gg\\.?" -- the alley "Gg." -- matched the
    "gg" inside "bertanggung jawab", and a duty was published as a
    placement. An entry anchored with ^ already says where it starts and is
    left alone; a plain word gets a boundary at both ends so "area" does
    not match "areal".
    """
    is_pattern = bool(_IS_PATTERN.search(text))
    if text.startswith("^"):
        return re.compile(text, re.IGNORECASE)
    body = text if is_pattern else re.escape(text)
    tail = "" if is_pattern else r"\b"
    return re.compile(rf"\b(?:{body}){tail}", re.IGNORECASE)


@dataclass
class PlacementVerdict:
    """Why one line was kept or dropped."""

    keep: bool
    method: str            # "never" | "alamat" | "tempat" | "syarat" | "penempatan" | "fallback"
    matched: str = ""      # the taxonomy entry, or the place name, that decided

    def as_dict(self) -> dict:
        return {"keep": self.keep, "method": self.method, "matched": self.matched}


class PlacementMatcher:
    """The taxonomy, compiled once.

    ``places`` are the display location names (``locations.json`` through
    :class:`CleanerResources`); they are passed in rather than read here so
    that one gazetteer serves the whole cleaning stage.
    """

    def __init__(self, taxonomy: dict, places: Iterable[str] = ()):
        self.places = frozenset(p.lower() for p in places if p)
        self.groups: dict[str, list[tuple[str, re.Pattern[str]]]] = {}
        for stage in STAGES:
            section = taxonomy.get(stage)
            if section is None:
                if stage not in REQUIRED:
                    self.groups[stage] = []
                    continue
                raise ValueError(f"placement.json has no {stage!r} section")
            entries: list[tuple[str, re.Pattern[str]]] = []
            for group, items in section.items():
                if group.startswith("_"):
                    continue
                if not isinstance(items, list):
                    raise ValueError(f"placement.json {stage}.{group} is not a list")
                for item in items:
                    text = str(item)
                    try:
                        entries.append((text, compile_entry(text)))
                    except re.error as exc:
                        raise ValueError(f"placement.json {stage}.{group}: {text!r} is not a pattern ({exc})")
            self.groups[stage] = entries

    # -- loading ---------------------------------------------------------------
    @classmethod
    def load(cls, config: Path | str | None = None, places: Iterable[str] = ()) -> "PlacementMatcher":
        path = Path(config or DEFAULT_CONFIG)
        try:
            taxonomy = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("placement.json tidak terbaca (%s); memakai aturan bawaan", exc)
            taxonomy = FALLBACK_TAXONOMY
        return cls(taxonomy, places)

    # -- matching --------------------------------------------------------------
    def _first_hit(self, stage: str, text: str) -> Optional[str]:
        for entry, pattern in self.groups[stage]:
            if pattern.search(text):
                return entry
        return None

    def names_a_place(self, text: str) -> Optional[str]:
        """A known city, regency or province written anywhere in a short line.

        Whole words and adjacent pairs, so "Bandar Lampung" is found and the
        city "Solo" is not read out of "konsolidasi".
        """
        words = [w.lower() for w in re.findall(r"[A-Za-z]+", text)]
        if not words or len(words) > 14:
            return None
        for word in words:
            if word in self.places:
                return word
        for first, second in zip(words, words[1:]):
            pair = f"{first} {second}"
            if pair in self.places:
                return pair
        return None

    def verdict(self, text: str) -> PlacementVerdict:
        stripped = (text or "").strip()
        if not stripped:
            return PlacementVerdict(False, "fallback")
        hit = self._first_hit("never", stripped)
        if hit:
            return PlacementVerdict(False, "never", hit)
        hit = self._first_hit("alamat", stripped)
        if hit:
            return PlacementVerdict(True, "alamat", hit)
        place = self.names_a_place(stripped)
        if place:
            return PlacementVerdict(True, "tempat", place)
        hit = self._first_hit("syarat", stripped)
        if hit:
            return PlacementVerdict(False, "syarat", hit)
        hit = self._first_hit("penempatan", stripped)
        if hit:
            return PlacementVerdict(True, "penempatan", hit)
        return PlacementVerdict(False, "fallback")

    def keeps(self, text: str) -> bool:
        return self.verdict(text).keep
