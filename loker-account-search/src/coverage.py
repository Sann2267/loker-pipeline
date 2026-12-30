"""PHASE 13 -- province/regency coverage report."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .config import Config


def build_report(conn: sqlite3.Connection, cfg: Config, province: str) -> dict:
    conn.row_factory = sqlite3.Row
    entry = cfg.province(province)
    regency_names = [r["name"] for r in entry.get("regencies", [])] if entry else []

    verified = conn.execute(
        "SELECT * FROM instagram_accounts WHERE province=? AND verification_level IN "
        "('VERIFIED_HIGH','VERIFIED')",
        (province,),
    ).fetchall()
    possible = conn.execute(
        "SELECT * FROM instagram_accounts WHERE province=? AND verification_level='POSSIBLE'", (province,)
    ).fetchall()
    rejected = conn.execute(
        "SELECT * FROM rejections WHERE candidate_province=?", (province,)
    ).fetchall()

    # Two different questions, deliberately reported side by side:
    #
    #   primary  -- how many verified accounts have this region as their MAIN
    #               focus. The right number for "who owns this regency".
    #   observed -- how many verified accounts were seen posting vacancies for
    #               this region at all (PHASE 15 multi-region scope).
    #
    # Counting only `primary` undercounts real coverage: @loker_waykanan's bio
    # literally reads "loker way kanan, lampung utara, dan sekitarnya" and its
    # posts cover 8 regencies, but it can only have ONE primary region, so a
    # primary-only report called Way Kanan an untouched gap. A regency is only
    # a genuine gap when NO verified account covers it either way.
    by_region: dict[str, int] = {name: 0 for name in regency_names}
    by_region["province-wide"] = 0
    observed_by_region: dict[str, int] = {name: 0 for name in regency_names}
    for row in verified:
        region = row["primary_region"] or "province-wide"
        by_region[region] = by_region.get(region, 0) + 1
        for obs in json.loads(row["observed_regions_json"] or "[]"):
            if obs in observed_by_region:
                observed_by_region[obs] += 1

    # Possible-only coverage is tracked separately so a gap can be labelled
    # "nothing at all" vs "found something, evidence not strong enough yet".
    possible_by_region: dict[str, int] = {name: 0 for name in regency_names}
    for row in possible:
        region = row["primary_region"]
        if region in possible_by_region:
            possible_by_region[region] += 1

    gaps = [
        name
        for name in regency_names
        if by_region.get(name, 0) == 0 and observed_by_region.get(name, 0) == 0
    ]

    return {
        "province": province,
        "verified_accounts": len(verified),
        "possible_accounts": len(possible),
        "rejected_candidates": len(rejected),
        "coverage_by_region": by_region,
        "observed_by_region": observed_by_region,
        "possible_by_region": possible_by_region,
        "gaps": gaps,
        "verified_rows": [dict(r) for r in verified],
        "possible_rows": [dict(r) for r in possible],
    }


def render_markdown(report: dict) -> str:
    lines = [
        f"# Coverage report -- {report['province']}",
        "",
        f"- Verified accounts: **{report['verified_accounts']}**",
        f"- Possible accounts: **{report['possible_accounts']}**",
        f"- Rejected candidates: **{report['rejected_candidates']}**",
        "",
        "## Coverage by region",
        "",
        "`primary` = verified accounts focused on that region. `observed` = verified accounts",
        "seen posting vacancies for it (an account can serve several regencies -- PHASE 15).",
        "`possible` = candidates found but not yet strong enough to verify.",
        "",
        "| Region | Verified (primary) | Verified (observed) | Possible |",
        "| --- | --- | --- | --- |",
    ]
    observed = report.get("observed_by_region", {})
    possible_by = report.get("possible_by_region", {})
    for region, n in sorted(
        report["coverage_by_region"].items(),
        key=lambda kv: (-kv[1], -observed.get(kv[0], 0), kv[0]),
    ):
        lines.append(f"| {region} | {n} | {observed.get(region, 0)} | {possible_by.get(region, 0)} |")

    lines += ["", "## Gaps (no verified account, primary or observed)", ""]
    if report["gaps"]:
        for g in report["gaps"]:
            note = f" -- {possible_by.get(g, 0)} possible candidate(s) awaiting stronger evidence" if possible_by.get(g) else ""
            lines.append(f"- {g}{note}")
    else:
        lines.append("- none")
    return "\n".join(lines)
