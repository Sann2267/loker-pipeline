#!/usr/bin/env python3
"""
Entrypoint for the network stage: talk to Instagram, print what came back.

    python -m src.scraper.main --account infolokerbandung
    python -m src.scraper.main --account infolokerbandung --max-pages 3 --show-captions
    python -m src.scraper.main --verify infolokerjakarta --verify lokerindonesia
    python -m src.scraper.main --discover --province "Bali"

This is the stage that fails first when Instagram changes something, and it is
the one that is slowest to reach through a full pipeline run. Running it alone
answers the only question that matters at that point — *is the endpoint still
serving us posts?* — in one request instead of a whole scrape.

Nothing is written to ``data/``: this prints and exits. Classification, OCR and
storage are deliberately not invoked, so what you see is the raw reach of the
fetcher and parser only.

Public, signed-out content only — the same constraints as the full pipeline.
"""

from __future__ import annotations

import argparse
import sys

from .. import cli
from ..utils.logging import RunStats
from ..utils.retry import UnexpectedShape
from .browser_profiles import resolve as resolve_browser_profile
from .discovery import AccountDiscovery
from .fetcher import Fetcher
from .pagination import crawl_account_feed
from .parser import media_type_name

VERSION = "1.0.0"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m src.scraper.main",
        description="Fetch one account's public timeline and report what the parser saw.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    what = p.add_argument_group("what to do")
    what.add_argument("--account", "-a", metavar="USERNAME",
                      help="crawl this account's feed within the configured date window")
    what.add_argument("--verify", action="append", metavar="USERNAME",
                      help="only resolve the profile (followers, private?, user_id). Repeatable.")
    what.add_argument("--discover", action="store_true",
                      help="run account discovery for --province and list the candidates")

    scope = p.add_argument_group("scope")
    scope.add_argument("--province", "-p", metavar="NAME",
                       help="province to attribute results to (default: the first configured one)")
    scope.add_argument("--start-date", "-s", metavar="YYYY-MM-DD")
    scope.add_argument("--end-date", "-e", metavar="YYYY-MM-DD|now")
    scope.add_argument("--max-pages", type=int, default=2, metavar="N",
                       help="feed pages to pull (default: 2 — this is a probe, not a scrape)")
    scope.add_argument("--max-posts", type=int, default=60, metavar="N")

    out = p.add_argument_group("output")
    out.add_argument("--show-captions", action="store_true",
                     help="print the first 200 chars of every caption")
    out.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return cli.add_common_args(p)


def _overrides(args: argparse.Namespace) -> dict:
    out: dict = {}
    scraper: dict = {}
    if args.province:
        scraper["provinces"] = [args.province]
    if args.start_date:
        scraper["start_date"] = args.start_date
    if args.end_date:
        scraper["end_date"] = args.end_date
    if scraper:
        out["scraper"] = scraper
    # This entrypoint never runs OCR — it exists to test the network layer.
    out["ocr"] = {"enabled": False}
    return out


def _open_fetcher(cfg, stats: RunStats, log):
    profile = resolve_browser_profile(cfg.scraper.get("impersonate"))
    log.info("Impersonation: %s (curl_cffi profile=%s)", profile.label, profile.impersonate)
    return Fetcher(
        impersonate=profile.impersonate,
        user_agent=profile.user_agent,
        timeout=int(cfg.scraper.get("request_timeout", 30)),
        max_retries=int(cfg.scraper.get("max_retries", 3)),
        delay_between_requests=float(cfg.scraper.get("delay_between_requests", 2.5)),
        stats=stats,
    )


def cmd_verify(cfg, usernames: list[str], province: str, stats, log) -> int:
    with _open_fetcher(cfg, stats, log) as fetcher:
        fetcher.warm_up()
        discovery = AccountDiscovery(cfg, fetcher, stats)
        missing = 0
        for username in usernames:
            account = discovery.verify(username.lstrip("@"), province, origin="cli")
            if account is None:
                print(f"  @{username:<26} UNRESOLVED — private, missing, or blocked")
                missing += 1
                continue
            print(f"  @{account.username:<26} id={account.user_id or '?':<14} "
                  f"{f'{account.followers:,}' if account.followers else '?':>10} followers  "
                  f"score={account.score:.1f}  {(account.full_name or '')[:30]}")
    stats.log_summary(log)
    return 1 if missing == len(usernames) else 0


def cmd_discover(cfg, province: str, stats, log) -> int:
    with _open_fetcher(cfg, stats, log) as fetcher:
        fetcher.warm_up()
        accounts = AccountDiscovery(cfg, fetcher, stats).discover(province)
    if not accounts:
        print(f"No accounts discovered for {province}.")
        return 1
    print(f"\n{len(accounts)} account(s) for {province}:")
    for a in accounts:
        print(f"  @{a.username:<26} {f'{a.followers:,}' if a.followers else '?':>10} followers  "
              f"score={a.score:>5.1f}  [{a.origin}]")
    print("\nTo persist these: python -m src discover-accounts --province "
          f"{province!r} --write")
    stats.log_summary(log)
    return 0


def cmd_feed(cfg, username: str, province: str, args, stats, log) -> int:
    with _open_fetcher(cfg, stats, log) as fetcher:
        fetcher.warm_up()
        discovery = AccountDiscovery(cfg, fetcher, stats)
        account = discovery.verify(username.lstrip("@"), province, origin="cli")
        if account is None or not account.user_id:
            print(f"Could not resolve @{username} — private, missing, or blocked.")
            return 1

        print(f"@{account.username}  id={account.user_id}  "
              f"{f'{account.followers:,}' if account.followers else '?'} followers")
        print(f"window: {cfg.window.describe()}\n")

        try:
            result = crawl_account_feed(
                fetcher, account.username, account.user_id, cfg.window,
                max_pages=args.max_pages, max_posts=args.max_posts, stats=stats,
            )
        except UnexpectedShape as exc:
            print(f"\nUNEXPECTED UPSTREAM SHAPE — the parser needs updating: {exc}")
            return 3

    print(f"pages fetched : {result.pages_fetched}")
    print(f"posts in window: {len(result.posts)}")
    print(f"stop reason   : {result.stop_reason}")
    if result.error:
        print(f"error         : {result.error}")

    for post in result.posts:
        when = post.published_at.isoformat() if post.published_at else "?"
        print(f"  {when:<26} {media_type_name(post.media_type) or '?':<10} "
              f"{post.code or '?':<14} imgs={len(post.image_urls)}")
        if args.show_captions and post.caption_text:
            print(f"      {post.caption_text.replace(chr(10), ' ⏎ ')[:200]}")

    stats.log_summary(log)
    return 0 if result.posts else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not (args.account or args.verify or args.discover):
        build_parser().print_help()
        print("\n[ERROR] give one of --account, --verify or --discover", file=sys.stderr)
        return 2

    cfg = cli.load(args, _overrides(args))
    log = cli.start_logging(cfg)
    province = args.province or (cfg.provinces[0] if cfg.provinces else "Jawa Barat")
    stats = RunStats()

    if args.verify:
        return cmd_verify(cfg, args.verify, province, stats, log)
    if args.discover:
        return cmd_discover(cfg, province, stats, log)
    return cmd_feed(cfg, args.account, province, args, stats, log)


if __name__ == "__main__":
    sys.exit(main())
