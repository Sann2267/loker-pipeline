#!/usr/bin/env python3
"""
loker-account-search -- ACCOUNT DISCOVERY + VERIFICATION for Indonesian
Instagram job/loker accounts (province -> regency/city -> account).

This is the research/discovery layer only (see README.md). It does not scrape
post content at scale; it verifies which public Instagram accounts genuinely
post job vacancies for a given region, with first-party evidence for every
claim, and exports the verified subset for downstream tools to consume.

    python research.py discover --province Lampung
    python research.py coverage --province Lampung
    python research.py export-accounts --province Lampung
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from src.config import load_config
from src.coverage import build_report, render_markdown
from src.discovery import DiscoveryEngine, ThrottleStop
from src.export_accounts_json import merge_into_scraper_config, verified_usernames
from src.fetcher import Fetcher, Stats
from src.storage import already_seen_usernames, connect, export_all, save_results

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "database" / "research.db"
EXPORT_DIR = ROOT / "data" / "exports"


def setup_logging(level: str = "INFO") -> logging.Logger:
    logging.basicConfig(
        level=getattr(logging, level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    return logging.getLogger("research")


def cmd_discover(args: argparse.Namespace, log: logging.Logger) -> int:
    cfg = load_config()
    if cfg.settings["compliance"]["robots_txt"] == "enforce":
        log.warning("compliance.robots_txt=enforce -- honouring it, making zero requests.")
        return 0
    log.info(
        "instagram.com/robots.txt disallows automated collection for all user-agents "
        "(Disallow: /). This tool only reads content Instagram serves publicly to a "
        "signed-out browser and never bypasses login/CAPTCHA/access-control. Running it "
        "is likely a breach of Instagram's Terms of Use -- operator's call. See README.md."
    )

    conn = connect(DB_PATH)
    try:
        preseed = already_seen_usernames(conn)
    finally:
        conn.close()
    if preseed:
        log.info("resuming: %d username(s) already resolved in a prior run -- skipped, not re-fetched", len(preseed))

    stats = Stats()
    with Fetcher(
        impersonate=cfg.settings["http"]["impersonate"],
        timeout=cfg.settings["http"]["timeout_seconds"],
        max_retries=cfg.settings["http"]["max_retries"],
        delay=cfg.settings["http"]["delay_between_requests_seconds"],
        stats=stats,
    ) as fetcher:
        fetcher.warm_up()
        engine = DiscoveryEngine(cfg, fetcher, preseed_tried=preseed)

        # A ThrottleStop is a clean, expected outcome, not a crash: keep every
        # profile already resolved, score it, and save. The run is simply
        # shorter than requested -- honest partial coverage beats losing an
        # hour of verified work to an exception.
        throttled = False
        try:
            log.info("=" * 72)
            log.info("PHASE 3-5: template-candidate generation + live verification -- %s", args.province)
            log.info("=" * 72)
            engine.run_template_phase(args.province, total_budget=args.template_budget)

            log.info("=" * 72)
            log.info("PHASE 3.2: snowball via edge_related_profiles")
            log.info("=" * 72)
            engine.run_snowball_phase(
                args.province,
                max_depth=cfg.settings["discovery"]["snowball_max_depth"],
                per_seed=cfg.settings["discovery"]["snowball_max_candidates_per_seed"],
                budget=args.snowball_budget,
            )
        except ThrottleStop as stop:
            throttled = True
            log.warning("=" * 72)
            log.warning("STOPPED EARLY: %s", stop)
            log.warning(
                "This is Instagram's request-volume throttle, not a block and not a network "
                "fault. It clears on its own after roughly 10 idle minutes. Wait, then re-run "
                "the same command -- already-resolved usernames are skipped, so the next run "
                "picks up where this one stopped. Do NOT lower the delay or add retries."
            )
            log.warning("=" * 72)

        log.info("=" * 72)
        log.info("PHASE 6-12: scoring, classification, verification level")
        log.info("=" * 72)
        accounts, evidence, rejections = engine.finalize(args.province)

    for a in sorted(accounts, key=lambda a: -a.confidence_score):
        log.info(
            "  %-10s @%-28s score=%-3d region=%-18s category=%s followers=%s%s",
            a.verification_level, a.username, a.confidence_score, a.primary_region, a.category,
            f"{a.followers:,}" if a.followers else "?",
            "  [low-reach]" if a.low_reach else "",
        )

    log.info("-" * 72)
    log.info(
        "RESULT: requests=%d retried=%d failed=%d | verified=%d possible=%d rejected=%d",
        stats.sent, stats.retried, stats.failed,
        sum(1 for a in accounts if a.verification_level in ("VERIFIED_HIGH", "VERIFIED")),
        sum(1 for a in accounts if a.verification_level == "POSSIBLE"),
        len(rejections),
    )
    if engine.skipped_transient:
        # Reported explicitly: these are NOT rejections. They were never
        # answered, so their status is unknown and a later run will retry them.
        log.warning(
            "%d candidate(s) unresolved due to transport failures -- status UNKNOWN, not rejected, "
            "will be retried on the next run: %s",
            len(engine.skipped_transient),
            ", ".join("@" + u for u in engine.skipped_transient[:10])
            + (" ..." if len(engine.skipped_transient) > 10 else ""),
        )

    conn = connect(DB_PATH)
    try:
        save_results(conn, accounts, evidence, rejections)
    finally:
        conn.close()
    log.info("saved to %s", DB_PATH)

    # Everything above is already saved, so a throttled run is a partial
    # success, not a failure. It still needs a distinct exit code: the batch
    # runner defers this province to the end of the queue, which is the only
    # thing that actually clears an IP-level throttle. Same code 4 the sibling
    # loker-search project uses for RUN INCOMPLETE.
    if throttled:
        log.warning("RUN INCOMPLETE for %s -- throttled, exit 4", args.province)
        return 4
    return 0


def cmd_coverage(args: argparse.Namespace, log: logging.Logger) -> int:
    cfg = load_config()
    conn = connect(DB_PATH)
    try:
        report = build_report(conn, cfg, args.province)
    finally:
        conn.close()
    md = render_markdown(report)
    print(md)
    out_path = EXPORT_DIR / f"coverage_{args.province.replace(' ', '_')}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md, encoding="utf-8")
    log.info("written to %s", out_path)
    return 0


def cmd_export(args: argparse.Namespace, log: logging.Logger) -> int:
    conn = connect(DB_PATH)
    try:
        paths = export_all(conn, EXPORT_DIR)
        for label, p in paths.items():
            log.info("  %-20s %s", label, p)

        if args.province:
            usernames, held_back = verified_usernames(
                conn, args.province,
                possible_min_followers=args.possible_min_followers,
                possible_min_confidence=args.possible_min_confidence,
            )
            new_ones = merge_into_scraper_config(args.province, usernames)
            log.info(
                "loker-search config: %d exportable username(s) for %s, %d newly added",
                len(usernames), args.province, len(new_ones),
            )
            for u in new_ones:
                log.info("  + @%s", u)

            # Below the cutoff is "not enough evidence yet", not "rejected" --
            # write it out so a human can look rather than dropping it.
            if held_back:
                EXPORT_DIR.mkdir(parents=True, exist_ok=True)
                path = EXPORT_DIR / f"candidates_{args.province.replace(' ', '_')}.json"
                path.write_text(
                    json.dumps(
                        held_back,
                        ensure_ascii=False, indent=2,
                    ) + "\n",
                    encoding="utf-8",
                )
                log.info("  %d held back for review -> %s", len(held_back), path)
                for item in held_back:
                    log.info("    ? @%s (%s)", item["username"], item["reason"])
    finally:
        conn.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="research.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    d = sub.add_parser("discover", help="run PHASE 3-12 for one province")
    d.add_argument("--province", required=True)
    d.add_argument("--template-budget", type=int, default=250, help="max template-candidate requests")
    d.add_argument("--snowball-budget", type=int, default=150, help="max snowball requests")

    c = sub.add_parser("coverage", help="PHASE 13 coverage report")
    c.add_argument("--province", required=True)

    e = sub.add_parser("export-accounts", help="PHASE 17/21 export + write verified usernames into sibling scraper config")
    e.add_argument("--possible-min-followers", type=int, default=300,
                   help="POSSIBLE accounts need at least this many followers to be "
                        "auto-exported. Confidence score does not separate good from "
                        "bad inside that tier (all sit at 55-70); reach does. "
                        "Default: 300")
    e.add_argument("--possible-min-confidence", type=float, default=55.0,
                   help="POSSIBLE accounts at or above this score are exported too "
                        "(they cap at 55-65 whenever the feed fetch returned nothing, "
                        "which is a collection gap rather than evidence against them). "
                        "Default: 55.0")
    e.add_argument("--province", help="also merge into loker-search/config/accounts.json")

    return p


def main() -> int:
    args = build_parser().parse_args()
    log = setup_logging()
    if args.command == "discover":
        return cmd_discover(args, log)
    if args.command == "coverage":
        return cmd_coverage(args, log)
    if args.command == "export-accounts":
        return cmd_export(args, log)
    return 2


if __name__ == "__main__":
    sys.exit(main())
