"""Category / subcategory selection against the site's official taxonomy.

``config/categories.json`` is the taxonomy itself (22 categories, 170
subcategories) and ``config/category_keywords.json`` is the synonym dictionary
that maps how a vacancy actually phrases a role ("admin gudang", "spg") onto
one of those subcategories. Neither is hardcoded here on purpose — growing
coverage should mean editing JSON, not this file.

Matching is staged, cheapest and most confident first, and stops at the first
stage that produces a hit:

1. **exact** — the (normalised) job title equals a subcategory name outright.
2. **keyword** — a synonym-dictionary phrase appears in the title. The longest
   matching phrase wins, so "sales promotor" beats a bare "sales".
3. **fuzzy** — ``difflib`` similarity against every subcategory name, gated by
   ``min_fuzzy_score`` from the keyword file. Below the gate we do not guess.
4. **hint** — when the caller already knows the category (the LLM extractor
   names one of the 22), the fuzzy search is repeated inside that category
   with a lower bar, and failing that the category is kept with an empty
   subcategory: a right category with no subcategory beats Lainnya/Lainnya.
5. **fallback** — ``Lainnya`` / ``Lainnya``.

Every result carries its ``match_method`` and score so the debug JSON can be
audited and the keyword dictionary improved from real misses — that is the
whole point of recording it.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import Optional

from ..utils.text import alpha_only


@dataclass
class CategoryMatch:
    category: str
    subcategory: str
    method: str  # "exact" | "keyword" | "fuzzy" | "fallback"
    score: float

    def as_dict(self) -> dict:
        return {
            "category": self.category,
            "subcategory": self.subcategory,
            "match_method": self.method,
            "match_score": round(self.score, 4),
        }


class TaxonomyMatcher:
    def __init__(self, categories: dict, category_keywords: dict):
        self.fallback_category = categories.get("fallback", {}).get("category", "Lainnya")
        self.fallback_subcategory = categories.get("fallback", {}).get("subcategory", "Lainnya")
        self.min_fuzzy_score = float(category_keywords.get("min_fuzzy_score", 0.86))

        self.parent_of: dict[str, str] = {}
        self.subcategories: list[str] = []
        for cat in categories.get("categories", []):
            name = cat["name"]
            for sub in cat.get("subcategories", []):
                if sub in self.parent_of and self.parent_of[sub] != name:
                    raise ValueError(
                        f"subcategory {sub!r} listed under both "
                        f"{self.parent_of[sub]!r} and {name!r} in categories.json"
                    )
                self.parent_of[sub] = name
                self.subcategories.append(sub)

        self._exact_index = {alpha_only(sub): sub for sub in self.subcategories}

        # Longest keyword phrase first, so "sales promotor" is tried before "sales".
        pairs: list[tuple[str, str]] = []
        for sub, terms in (category_keywords.get("subcategories") or {}).items():
            if sub not in self.parent_of:
                raise ValueError(
                    f"config/category_keywords.json maps to subcategory {sub!r}, "
                    f"which does not exist in config/categories.json"
                )
            for term in terms:
                norm = alpha_only(term)
                if norm:
                    pairs.append((norm, sub))
        self._keyword_pairs = sorted(pairs, key=lambda p: -len(p[0]))
        self._keyword_patterns = [
            (re.compile(rf"(?<!\w){re.escape(term)}(?!\w)"), sub) for term, sub in self._keyword_pairs
        ]

    def all_terms(self) -> list[str]:
        """Every subcategory name and synonym, as a flat list of phrases.

        This is the widest inventory of real job-title wording the project
        has (161 subcategories + 647 synonyms). ``fields.TitleGate`` uses it as
        the positive signal that a candidate names a role, which is why adding
        a category to config/ also teaches the title filter — one list, not two.
        """
        terms = {alpha_only(sub) for sub in self.subcategories}
        terms.update(term for term, _sub in self._keyword_pairs)
        return sorted(t for t in terms if t)

    def parent(self, subcategory: str) -> str:
        return self.parent_of.get(subcategory, self.fallback_category)

    def is_category(self, name: str | None) -> bool:
        return bool(name) and name in self.categories

    @property
    def categories(self) -> list[str]:
        seen: list[str] = []
        for parent in self.parent_of.values():
            if parent not in seen:
                seen.append(parent)
        return seen

    def match(self, job_title: str | None, category_hint: str | None = None) -> CategoryMatch:
        norm = alpha_only(job_title)
        if not norm:
            if self.is_category(category_hint):
                return CategoryMatch(category_hint, "", "hint", 0.0)
            return CategoryMatch(self.fallback_category, self.fallback_subcategory, "fallback", 0.0)

        exact = self._exact_index.get(norm)
        if exact:
            return CategoryMatch(self.parent(exact), exact, "exact", 1.0)

        for pattern, sub in self._keyword_patterns:
            if pattern.search(norm):
                return CategoryMatch(self.parent(sub), sub, "keyword", 1.0)

        best_sub: Optional[str] = None
        best_score = 0.0
        for sub in self.subcategories:
            score = difflib.SequenceMatcher(None, norm, alpha_only(sub)).ratio()
            if score > best_score:
                best_score, best_sub = score, sub
        if best_sub and best_score >= self.min_fuzzy_score:
            return CategoryMatch(self.parent(best_sub), best_sub, "fuzzy", best_score)

        if self.is_category(category_hint) and category_hint != self.fallback_category:
            # Inside the hinted category a looser fuzzy match is safe: the
            # category is already right, only the subcategory is being guessed.
            hinted_best, hinted_score = None, 0.0
            for sub, parent in self.parent_of.items():
                if parent != category_hint:
                    continue
                score = difflib.SequenceMatcher(None, norm, alpha_only(sub)).ratio()
                if score > hinted_score:
                    hinted_score, hinted_best = score, sub
            if hinted_best and hinted_score >= max(0.6, self.min_fuzzy_score - 0.2):
                return CategoryMatch(category_hint, hinted_best, "hint-fuzzy", hinted_score)
            return CategoryMatch(category_hint, "", "hint", best_score)

        return CategoryMatch(self.fallback_category, self.fallback_subcategory, "fallback", best_score)
