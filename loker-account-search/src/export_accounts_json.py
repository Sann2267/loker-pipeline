"""PHASE 21 -- safe downstream integration.

Writes this tool's verified usernames into the sibling ``loker-search``
project's ``config/accounts.json`` under ``seeds[province]``. Only a plain
JSON read-merge-write on that one file -- no code from that project is
imported or modified, and existing entries are never removed (same
"additive only" convention that project's own discover-accounts command
already follows).

Which accounts get exported
---------------------------
``VERIFIED_HIGH`` and ``VERIFIED`` go out unconditionally: their evidence
bar is already the strict one.

``POSSIBLE`` is the interesting tier and it is NOT "probably fake". Scoring
tops out around 55-70 whenever the feed fetch came back empty, because the
two post-level signals (multiple_regional_job_posts = 25,
recent_relevant_job_post = 20) can then never land. That is a collection
gap, not evidence against the account, and leaving the whole tier out
stranded 84 of 128 accounts -- including @infolokerboyolali (85,737
followers) and @karircilegon (58,064).

Measured on the current dataset, confidence score does not separate good
from bad inside that tier at all: every POSSIBLE account sits at 55-70, and
the score-55 bucket holds both @lokerlampungterkini (21,493 followers, real
and useful) and @lokerlampungterbaru (1 follower, dead). **Reach does
separate them**, and the scorer already computes a ``low_reach`` flag for
exactly this. So POSSIBLE is gated on followers, with the score kept only
as a floor.

Anything held back is returned separately so the caller can write it to a
candidates file for a human, rather than dropping it silently.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

#: Sibling project, resolved relative to this file so the pair can be moved
#: or checked out anywhere. Override with LOKER_SEARCH_ACCOUNTS_JSON.
DEFAULT_SCRAPER_ACCOUNTS_JSON = (
    Path(__file__).resolve().parents[2] / "loker-search" / "config" / "accounts.json"
)

#: A POSSIBLE account needs at least this many followers to be auto-exported.
#: Matches config/settings.json discovery.min_followers, which is what the
#: scorer's low_reach flag already uses.
DEFAULT_POSSIBLE_MIN_FOLLOWERS = 300
DEFAULT_POSSIBLE_MIN_CONFIDENCE = 55.0


def scraper_accounts_json() -> Path:
    override = os.environ.get("LOKER_SEARCH_ACCOUNTS_JSON")
    return Path(override) if override else DEFAULT_SCRAPER_ACCOUNTS_JSON


#: Kept for callers that imported the old constant name.
SCRAPER_ACCOUNTS_JSON = DEFAULT_SCRAPER_ACCOUNTS_JSON


def verified_usernames(
    conn: sqlite3.Connection,
    province: str,
    *,
    possible_min_followers: int = DEFAULT_POSSIBLE_MIN_FOLLOWERS,
    possible_min_confidence: float = DEFAULT_POSSIBLE_MIN_CONFIDENCE,
) -> tuple[list[str], list[dict]]:
    """``(export_now, held_back)`` for one province, best first.

    ``held_back`` entries carry the reason, so the candidates file says why
    a human is being asked to look rather than just listing names.
    """
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT username, verification_level, confidence_score, followers, is_private "
        "FROM instagram_accounts WHERE province=? "
        "AND verification_level IN ('VERIFIED_HIGH','VERIFIED','POSSIBLE') "
        "ORDER BY confidence_score DESC, followers DESC",
        (province,),
    ).fetchall()

    export_now: list[str] = []
    held_back: list[dict] = []
    for row in rows:
        username = row["username"]
        level = row["verification_level"]
        score = float(row["confidence_score"] or 0.0)
        followers = int(row["followers"] or 0)

        if level in ("VERIFIED_HIGH", "VERIFIED"):
            export_now.append(username)
            continue

        if row["is_private"]:
            reason = "private account"
        elif score < possible_min_confidence:
            reason = f"confidence {score:g} < {possible_min_confidence:g}"
        elif followers < possible_min_followers:
            reason = f"only {followers} followers (< {possible_min_followers})"
        else:
            export_now.append(username)
            continue

        held_back.append({
            "username": username,
            "verification_level": level,
            "confidence_score": score,
            "followers": followers,
            "reason": reason,
        })
    return export_now, held_back


def merge_into_scraper_config(
    province: str, usernames: list[str], path: Path | None = None,
) -> list[str]:
    """Merge into ``seeds[province]``. Returns the usernames that were new.

    Dedup is case-insensitive on both sides. Doing it case-sensitively (the
    previous behaviour) let ``LokerJambi`` and ``lokerjambi`` both land in
    the file while the report still reported "0 new".
    """
    if not usernames:
        return []
    path = path or scraper_accounts_json()
    data = json.loads(path.read_text(encoding="utf-8"))
    seeds = data.setdefault("seeds", {})
    existing = seeds.get(province)
    if existing is not None and not isinstance(existing, list):
        # Never silently discard what was there -- the docstring promises
        # existing entries are never removed, so refuse instead of obeying.
        raise TypeError(
            f"seeds[{province!r}] is {type(existing).__name__}, expected list; "
            "refusing to overwrite it"
        )
    existing = existing or []

    seen = {u.lower() for u in existing}
    merged = list(existing)
    new_ones: list[str] = []
    for name in usernames:
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        merged.append(name)
        new_ones.append(name)

    seeds[province] = merged
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return new_ones
