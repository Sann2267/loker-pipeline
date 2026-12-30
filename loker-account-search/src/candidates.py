"""PHASE 2 -- search-strategy / candidate-username generation.

Instagram has no anonymous keyword or hashtag search (confirmed live against
this exact API in the sibling project's RECON.md: /web/search/topsearch,
/explore/tags/*, /api/v1/tags/* all return 401/302-login/404 for a signed-out
session). So "search strategy" here means: generate plausible usernames from
place names + common Indonesian loker-account naming patterns, then verify
each one for real existence via web_profile_info (candidates.py never claims
an account exists -- discovery.py does that, against the live API).
"""
from __future__ import annotations

from typing import Iterable

from .config import Config
from .models import Candidate
from .text import slugify


def _slugs_for_region(name: str, aliases: list[str]) -> list[str]:
    """Official name first, then short (<=12 char) aliases -- long descriptive
    aliases like 'Kabupaten Lampung Barat' just duplicate the canonical slug.
    """
    seen: set[str] = set()
    out: list[str] = []
    for alias in [name, *sorted({a for a in aliases if len(a) <= 12}, key=lambda a: (len(a), a))]:
        slug = slugify(alias)
        if slug and slug not in seen:
            seen.add(slug)
            out.append(slug)
    return out


def generate_candidates(cfg: Config, province_name: str) -> list[Candidate]:
    """Every template-generated candidate for a province: province-wide slugs
    first, then each regency/city's slugs. Order matters for reporting but not
    for correctness -- every candidate is verified independently.
    """
    entry = cfg.province(province_name)
    if entry is None:
        raise KeyError(f"unknown province {province_name!r}")

    out: list[Candidate] = []
    seen_usernames: set[str] = set()

    def emit(slugs: list[str], region_label: str) -> None:
        for slug in slugs:
            for pattern in cfg.patterns:
                username = pattern.format(slug=slug)
                if username in seen_usernames:
                    continue
                seen_usernames.add(username)
                out.append(
                    Candidate(
                        username=username,
                        origin="template",
                        matched_province=province_name,
                        matched_region=region_label,
                        source_query=f"pattern={pattern!r} slug={slug!r}",
                    )
                )

    emit(_slugs_for_region(entry["name"], entry.get("aliases", [])), "province-wide")
    for regency in entry.get("regencies", []):
        emit(_slugs_for_region(regency["name"], regency.get("aliases", [])), regency["name"])

    return out


def snowball_candidates(
    related_profiles: Iterable[dict], province_name: str, source_username: str, already_seen: set[str]
) -> list[Candidate]:
    """PHASE 3.2 -- Instagram's own ``edge_related_profiles`` (first-party,
    anonymous, ~9 topically-related accounts per profile). Not a third-party
    source: it is the same API response the candidate account itself came
    from.
    """
    out: list[Candidate] = []
    for node in related_profiles:
        username = (node.get("username") or "").strip()
        if not username or username.lower() in already_seen:
            continue
        already_seen.add(username.lower())
        out.append(
            Candidate(
                username=username,
                origin="snowball",
                matched_province=province_name,
                matched_region="unknown",  # resolved once verified, from profile content
                source_query=f"edge_related_profiles of @{source_username}",
            )
        )
    return out
