#!/usr/bin/env python3
"""
loker-search — collect PUBLIC Indonesian job-vacancy posts from Instagram.

This is the whole-pipeline entrypoint. ``python -m src <command>`` and the
``scraper.py`` shim at the project root both land here.

    python -m src                                             # config/settings.yaml as-is
    python -m src --province "Jawa Barat"
    python -m src --province "Jawa Barat" --start-date 2026-08-07
    .venv/bin/python -m src --province "Lampung" --start-date 2026-08-07
    python -m src --province all --start-date 2026-08-07
    python -m src --show-queries --province "Jawa Barat"       # inspect the query strategy
    python -m src discover-accounts --province "Bali" --write  # grow config/accounts.json
    python -m src stats                                        # what is in the database
    python -m src clean --date 2026-08-14                      # processed JSON → entry-ready TXT

Each stage also runs on its own, which is the faster way to debug one of them:

    python -m src.scraper.main     --account infolokerbandung --max-pages 2
    python -m src.extraction.main  --text "LOWONGAN KERJA ..."
    python -m src.ocr.main         --image data/ocr/images/<hash>.jpg
    python -m src.cleaning.main    --date 2026-08-14
    python -m src.storage.main     stats

Public, signed-out content only. No login, no credentials, no CAPTCHA or
access-control circumvention. See README.md → "Legal & compliance" and recon/README.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import cli
from .pipeline import ComplianceStop, Pipeline
from .scraper.browser_profiles import resolve as resolve_browser_profile
from .scraper.discovery import AccountDiscovery, merge_into_accounts_config
from .scraper.fetcher import Fetcher
from .utils.logging import RunStats
from .utils.retry import SessionRevoked, UnexpectedShape

VERSION = "1.0.0"


# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m src",
        description="Collect public Indonesian job-vacancy posts from Instagram, by province.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("command", nargs="?", default="scrape",
                   choices=["scrape", "discover-accounts", "stats", "verify-config", "clean"],
                   help="what to run (default: scrape)")

    scope = p.add_argument_group("scope")
    scope.add_argument("--province", "-p", action="append", metavar="NAME",
                       help='province name, or "all". Repeatable.')
    scope.add_argument("--city", "-c", action="append", metavar="NAME",
                       help="narrow to specific cities inside the selected province(s). Repeatable.")
    scope.add_argument("--account", "-a", action="append", metavar="USERNAME",
                       help="crawl only these accounts, skipping discovery. Repeatable.")

    dates = p.add_argument_group("date range (ABSOLUTE dates, never 'N days ago')")
    dates.add_argument("--start-date", "-s", metavar="YYYY-MM-DD",
                       help="collect posts published from this date 00:00:00 onwards")
    dates.add_argument("--end-date", "-e", metavar="YYYY-MM-DD|now",
                       help="collect up to the end of this day (default: now)")
    dates.add_argument("--timezone", "-tz", metavar="ZONE",
                       help="zone the dates are interpreted in (default: Asia/Jakarta)")

    limits = p.add_argument_group("limits")
    limits.add_argument("--max-posts", type=int, metavar="N", help="max posts per account")
    limits.add_argument("--max-accounts", type=int, metavar="N", help="max accounts per province")
    limits.add_argument("--max-pages", type=int, metavar="N", help="max feed pages per account")

    features = p.add_argument_group("features")
    features.add_argument("--ocr", dest="ocr", action="store_true", help="force OCR on")
    features.add_argument("--no-ocr", dest="ocr", action="store_false", help="force OCR off")
    features.set_defaults(ocr=None)
    features.add_argument("--auth", choices=["public", "cookie"], default=None,
                          help="override auth.mode: signed-out (public) or the operator's own cookie session")
    features.add_argument("--ocr-engine", choices=["rapidocr", "tesseract", "none"])
    features.add_argument("--min-confidence", type=float, metavar="0.0-1.0",
                          help="job classification threshold")
    features.add_argument("--no-snowball", action="store_true",
                          help="disable related-profile account discovery")
    features.add_argument("--templates", action="store_true",
                          help="also probe generated usernames (slow)")

    output = p.add_argument_group("output & control")
    output.add_argument("--config", default="config/settings.yaml", metavar="PATH")
    output.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    output.add_argument("--json-logs", action="store_true", help="machine-readable log lines")
    output.add_argument("--show-queries", action="store_true",
                        help="print the per-province job-search keyword set and exit")
    output.add_argument("--fresh", action="store_true", help="ignore any existing checkpoint")
    output.add_argument("--write", action="store_true",
                        help="discover-accounts: write results back to config/accounts.json")
    output.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return p


def overrides_from_args(args: argparse.Namespace) -> dict:
    """Turn CLI flags into a config overlay (highest precedence)."""
    out: dict = {}

    def put(section: str, key: str, value) -> None:
        if value is not None:
            out.setdefault(section, {})[key] = value

    if args.province:
        put("scraper", "provinces", args.province)
    if args.city:
        put("scraper", "cities", args.city)
    put("scraper", "start_date", args.start_date)
    put("scraper", "end_date", args.end_date)
    put("scraper", "timezone", args.timezone)
    put("scraper", "max_posts_per_account", args.max_posts)
    put("scraper", "max_accounts_per_province", args.max_accounts)
    put("scraper", "max_pages_per_account", args.max_pages)
    put("ocr", "enabled", args.ocr)
    put("ocr", "engine", args.ocr_engine)
    put("classification", "minimum_confidence", args.min_confidence)
    put("logging", "level", args.log_level)
    put("auth", "mode", args.auth)
    if args.json_logs:
        put("logging", "json_lines", True)
    if args.no_snowball:
        put("discovery", "use_snowball", False)
    if args.templates:
        put("discovery", "use_templates", True)
    return out


# --------------------------------------------------------------------------
def cmd_show_queries(cfg) -> int:
    for province in cfg.provinces:
        queries = cfg.build_queries(province)
        print(f"\n{province}  ({len(queries)} keyword combinations)")
        print("-" * 72)
        for q in queries:
            print(f"  {q}")
    print(
        "\nNote: Instagram exposes no anonymous keyword or hashtag search "
        "(see recon/README.md §1),\nso these steer account discovery and classification "
        "— they are not sent to a search endpoint.\n"
    )
    return 0


def cmd_verify_config(cfg) -> int:
    print(f"config           : OK")
    print(f"provinces        : {len(cfg.provinces)} selected of {len(cfg.all_province_names())}")
    print(f"date window      : {cfg.window.describe()}")
    print(f"                   UTC {cfg.window.start.isoformat()} → {cfg.window.end.isoformat()}")
    print(f"timezone         : {cfg.timezone}")
    print(f"classification   : threshold={cfg.classification.get('minimum_confidence')}")
    print(f"ocr              : enabled={cfg.ocr.get('enabled')} engine={cfg.ocr.get('engine')}")
    print(f"dedup            : {cfg.dedup.get('strategy')} cross_run={cfg.dedup.get('cross_run')}")
    print(f"robots.txt mode  : {cfg.compliance.get('robots_txt')}")
    seeds = cfg.accounts.get("seeds", {})
    seeded = {k: len(v) for k, v in seeds.items() if not k.startswith("_") and isinstance(v, list)}
    print(f"seed accounts    : {sum(seeded.values())} across {len(seeded)} province(s)")
    for province in cfg.provinces:
        n = len(seeds.get(province, []) if isinstance(seeds.get(province), list) else [])
        flag = "" if n else "   ← no seeds; discovery will need --templates or a manual seed"
        print(f"    {province:<28} {n} seed(s){flag}")

    total_cities = sum(len(p.get("cities", [])) for p in cfg.locations["provinces"])
    print(f"locations.json   : {len(cfg.locations['provinces'])} provinces, {total_cities} cities/regencies")
    print(f"keywords.json    : "
          f"{sum(len(t.get('terms', [])) for t in cfg.keywords.get('signals', {}).values() if isinstance(t, dict))} "
          f"positive terms, {len(cfg.keywords.get('negative', {}).get('terms', []))} negative")
    return 0


def cmd_discover(cfg, args, log) -> int:
    stats = RunStats()
    written: dict[str, list[str]] = {}
    profile = resolve_browser_profile(cfg.scraper.get("impersonate"))
    log.info("Impersonation: %s (curl_cffi profile=%s)", profile.label, profile.impersonate)
    with Fetcher(
        impersonate=profile.impersonate,
        user_agent=profile.user_agent,
        timeout=int(cfg.scraper.get("request_timeout", 30)),
        max_retries=int(cfg.scraper.get("max_retries", 3)),
        delay_between_requests=float(cfg.scraper.get("delay_between_requests", 2.5)),
        media_delay=float(cfg.scraper.get("media_delay", 0.0)),
        adaptive=bool(cfg.scraper.get("adaptive_pacing", True)),
        max_delay=float(cfg.scraper.get("max_delay_seconds", 8.0)),
        proxy=cfg.scraper.get("proxy") or None,
        stats=stats,
    ) as fetcher:
        fetcher.warm_up()
        discovery = AccountDiscovery(cfg, fetcher, stats)
        for province in cfg.provinces:
            log.info("=" * 72)
            log.info("DISCOVERING ACCOUNTS: %s", province)
            log.info("=" * 72)
            accounts = discovery.discover(province)
            for a in accounts:
                log.info("  @%-26s %-34s %8s followers  score=%.1f  [%s]",
                         a.username, (a.full_name or "")[:34],
                         f"{a.followers:,}" if a.followers else "?", a.score, a.origin)
            if accounts:
                written[province] = [a.username for a in accounts]

    if args.write and written:
        # Anchored to whichever settings.yaml was actually loaded, so this works
        # from any working directory — not just the project root.
        settings = cli.resolve_config_path(args.config) or (
            cli.PROJECT_ROOT / "config" / "settings.yaml"
        )
        path = settings.parent / "accounts.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for province, usernames in written.items():
            merge_into_accounts_config(data, province, usernames)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log.info("wrote %d province(s) back to %s", len(written), path)
    elif written:
        log.info("(dry run — pass --write to save these into config/accounts.json)")

    stats.log_summary(log)
    return 0


# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    # `clean` is a separate tool with its own flag set (--input, --output-dir,
    # --all). Hand the rest of the command line straight to it instead of
    # mirroring those flags here, where they would only apply to one command.
    if argv and argv[0] == "clean":
        from .cleaning.main import main as clean_main

        return clean_main(argv[1:])

    args = build_parser().parse_args(argv)

    cfg = cli.load(args, overrides_from_args(args))
    log = cli.start_logging(cfg)

    if args.show_queries:
        return cmd_show_queries(cfg)
    if args.command == "verify-config":
        return cmd_verify_config(cfg)
    if args.command == "stats":
        # Implementation lives with the storage layer it reads.
        from .storage.main import cmd_stats

        return cmd_stats(cfg)

    log.info("=" * 72)
    log.info("loker-search %s", VERSION)
    log.info("=" * 72)
    log.info("Command      : %s", args.command)
    log.info("Provinces    : %s", ", ".join(cfg.provinces) if len(cfg.provinces) <= 6
             else f"{len(cfg.provinces)} provinces (all)")
    log.info("Date range   : %s", cfg.window.describe())
    log.info("Classifier   : threshold=%.2f  OCR=%s(%s)",
             cfg.classification.get("minimum_confidence", 0.6),
             cfg.ocr.get("enabled"), cfg.ocr.get("engine"))
    log.info("Storage      : jsonl=%s csv=%s sqlite=%s raw=%s",
             cfg.storage.get("jsonl"), cfg.storage.get("csv"),
             cfg.storage.get("sqlite"), cfg.storage.get("raw"))
    auth_mode = str((cfg.raw.get("auth") or {}).get("mode", "public")).lower()
    log.info("Auth         : %s", "cookie session (auth.mode=cookie)" if auth_mode == "cookie" else "public, signed-out")

    if args.command == "discover-accounts":
        return cmd_discover(cfg, args, log)

    # ---- scrape ----------------------------------------------------------
    pipeline = Pipeline(cfg)
    if args.fresh:
        pipeline.checkpoint.clear()
    if args.account:
        _pin_accounts(pipeline, cfg, args.account, log)

    try:
        result = pipeline.run()
    except ComplianceStop as exc:
        log.warning("Stopped by compliance setting: %s", exc)
        return 0
    except SessionRevoked as exc:
        # auth.mode=cookie and the session is no longer accepted. Exit 2 is the
        # batch runner's "config problem": it aborts the whole batch, because
        # every further request would hit the same wall with the same account.
        log.error("=" * 72)
        log.error("SESSION REVOKED — Instagram no longer accepts the cookie session.")
        log.error("Nothing was retried or bypassed. Log in to the account in a browser,")
        log.error("clear any checkpoint it shows, export the cookies again, replace")
        log.error("auth.cookie_file, and re-run. Details: %s", exc)
        log.error("=" * 72)
        return 2
    except UnexpectedShape as exc:
        # Category 3: Instagram's payload shape changed. Loud, non-zero exit.
        log.error("=" * 72)
        log.error("UNEXPECTED UPSTREAM SHAPE — the parser needs updating before the")
        log.error("next run. Nothing was silently dropped. Details: %s", exc)
        log.error("=" * 72)
        return 3
    except KeyboardInterrupt:
        log.warning("Interrupted — checkpoint saved; re-run the same command to resume.")
        pipeline.stats.log_summary(log)
        return 130
    finally:
        pipeline.close()

    result.stats.log_summary(log)
    _print_outputs(cfg, log)

    if result.transport_blocked:
        # The run stopped early: accounts were left uncrawled and deliberately
        # left off the checkpoint. Exiting 0 here would report a partial scrape
        # as a success, which is exactly how a 38-province batch silently turned
        # into a handful (2026-08-17). Exit 4 lets `make scrape-all` re-queue
        # this province for a later pass instead.
        log.error("=" * 72)
        log.error("RUN INCOMPLETE — stopped early by the transport circuit breaker.")
        log.error("Instagram is throttling this IP/session. Measured behaviour: it")
        log.error("accepts the connection and returns nothing, and recovery comes from")
        log.error("waiting, not from retrying. The uncrawled accounts were left off the")
        log.error("checkpoint, so re-running later resumes them.")
        log.error("=" * 72)
        return 4

    return 0


def _pin_accounts(pipeline: Pipeline, cfg, usernames: list[str], log) -> None:
    """``--account`` bypasses discovery: verify the names and crawl only those."""
    province = cfg.provinces[0]
    log.info("--account given: skipping discovery, crawling %d account(s) as %s",
             len(usernames), province)
    pinned = []
    for username in usernames:
        account = pipeline.discovery.verify(username.lstrip("@"), province, origin="cli")
        if account:
            pinned.append(account)
        else:
            log.warning("  @%s could not be verified — skipped", username)
    pipeline.discovery.discover = lambda prov, limit=None: (  # type: ignore[method-assign]
        pinned if prov == province else []
    )


def _print_outputs(cfg, log) -> None:
    base = cfg.path(cfg.storage.get("base_dir", "data"))
    log.info("Output files:")
    for label, path in [
        ("JSONL ", base / "exports" / "jobs.jsonl"),
        ("CSV   ", base / "exports" / "jobs.csv"),
        ("SQLite", cfg.path(cfg.storage.get("sqlite_path", "data/database/instagram_jobs.db"))),
        ("raw   ", base / "raw"),
        ("proc. ", base / "processed"),
    ]:
        if path.exists():
            size = path.stat().st_size if path.is_file() else sum(
                f.stat().st_size for f in path.rglob("*") if f.is_file()
            )
            log.info("  %s %s (%s)", label, path, _human(size))


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}"
        n /= 1024  # type: ignore[assignment]
    return f"{n:.1f}TB"


if __name__ == "__main__":
    sys.exit(main())
