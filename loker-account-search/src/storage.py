"""PHASE 16 data model (SQLite) + PHASE 17 output exports (JSON/CSV).

Kept as one module -- the schema is small enough that splitting "model" from
"repository" would just be indirection with no real payoff here.
"""
from __future__ import annotations

import csv
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path

from .models import AccountRecord, EvidenceRecord, RejectedCandidate

SCHEMA = """
CREATE TABLE IF NOT EXISTS instagram_accounts (
    username TEXT PRIMARY KEY,
    display_name TEXT,
    profile_url TEXT NOT NULL,
    province TEXT NOT NULL,
    primary_region TEXT,
    observed_regions_json TEXT,
    category TEXT,
    verification_level TEXT NOT NULL,
    confidence_score INTEGER NOT NULL,
    activity_status TEXT,
    followers INTEGER,
    posts_total INTEGER,
    is_private INTEGER,
    ig_category TEXT,
    low_reach INTEGER,
    origin TEXT,
    discovered_at TEXT,
    last_verified_at TEXT,
    evidence_count INTEGER,
    collection_eligibility TEXT
);

CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_username TEXT NOT NULL,
    evidence_type TEXT,
    source_type TEXT,
    evidence_text TEXT,
    region TEXT,
    points INTEGER,
    collected_at TEXT
);

CREATE TABLE IF NOT EXISTS rejections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL,
    candidate_province TEXT,
    candidate_region TEXT,
    rejection_reason TEXT,
    evidence TEXT,
    reviewed_at TEXT
);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA)
    return conn


def save_results(
    conn: sqlite3.Connection,
    accounts: list[AccountRecord],
    evidence: list[EvidenceRecord],
    rejections: list[RejectedCandidate],
) -> None:
    # PHASE 18 hard rule: a record cannot be VERIFIED with zero evidence.
    for a in accounts:
        if a.verification_level in ("VERIFIED_HIGH", "VERIFIED", "POSSIBLE") and a.evidence_count == 0:
            raise AssertionError(f"@{a.username} is {a.verification_level} with evidence_count=0 -- QC violation")

    cur = conn.cursor()
    for a in accounts:
        cur.execute(
            """INSERT INTO instagram_accounts VALUES
            (:username,:display_name,:profile_url,:province,:primary_region,:observed_regions_json,
             :category,:verification_level,:confidence_score,:activity_status,:followers,:posts_total,
             :is_private,:ig_category,:low_reach,:origin,:discovered_at,:last_verified_at,
             :evidence_count,:collection_eligibility)
            ON CONFLICT(username) DO UPDATE SET
                display_name=excluded.display_name, primary_region=excluded.primary_region,
                observed_regions_json=excluded.observed_regions_json, category=excluded.category,
                verification_level=excluded.verification_level, confidence_score=excluded.confidence_score,
                activity_status=excluded.activity_status, followers=excluded.followers,
                posts_total=excluded.posts_total, is_private=excluded.is_private,
                ig_category=excluded.ig_category, low_reach=excluded.low_reach,
                last_verified_at=excluded.last_verified_at, evidence_count=excluded.evidence_count,
                collection_eligibility=excluded.collection_eligibility
            """,
            {
                "username": a.username, "display_name": a.display_name, "profile_url": a.profile_url,
                "province": a.province, "primary_region": a.primary_region,
                "observed_regions_json": json.dumps(a.observed_regions, ensure_ascii=False),
                "category": a.category, "verification_level": a.verification_level,
                "confidence_score": a.confidence_score, "activity_status": a.activity_status,
                "followers": a.followers, "posts_total": a.posts_total, "is_private": int(a.is_private),
                "ig_category": a.ig_category, "low_reach": int(a.low_reach), "origin": a.origin,
                "discovered_at": a.discovered_at, "last_verified_at": a.last_verified_at,
                "evidence_count": a.evidence_count, "collection_eligibility": a.collection_eligibility,
            },
        )
    for e in evidence:
        cur.execute(
            "INSERT INTO evidence (account_username,evidence_type,source_type,evidence_text,region,points,collected_at) "
            "VALUES (:account_username,:evidence_type,:source_type,:evidence_text,:region,:points,:collected_at)",
            asdict(e),
        )
    for r in rejections:
        cur.execute(
            "INSERT INTO rejections (username,candidate_province,candidate_region,rejection_reason,evidence,reviewed_at) "
            "VALUES (:username,:candidate_province,:candidate_region,:rejection_reason,:evidence,:reviewed_at)",
            asdict(r),
        )
    conn.commit()


def already_seen_usernames(conn: sqlite3.Connection) -> set[str]:
    """Every username this project has already resolved (accepted or
    rejected), across all provinces/runs -- a username's existence on
    Instagram doesn't depend on which province generated the candidate, so a
    later ``discover`` run should never re-spend a request re-confirming a
    fact this database already has evidence for.
    """
    cur = conn.cursor()
    seen: set[str] = set()
    for (u,) in cur.execute("SELECT username FROM instagram_accounts"):
        seen.add(u.lower())
    for (u,) in cur.execute("SELECT username FROM rejections"):
        seen.add(u.lower())
    return seen


def export_all(conn: sqlite3.Connection, out_dir: Path) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    conn.row_factory = sqlite3.Row
    paths: dict[str, Path] = {}

    def dump(table: str, filename_base: str) -> None:
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM {table}").fetchall()]
        json_path = out_dir / f"{filename_base}.json"
        json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        paths[f"{filename_base}_json"] = json_path
        if rows:
            csv_path = out_dir / f"{filename_base}.csv"
            with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                writer.writeheader()
                writer.writerows(rows)
            paths[f"{filename_base}_csv"] = csv_path

    dump("instagram_accounts", "master_accounts")
    dump("evidence", "evidence")
    dump("rejections", "rejected_candidates")
    return paths
