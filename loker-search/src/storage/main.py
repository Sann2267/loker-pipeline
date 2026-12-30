#!/usr/bin/env python3
"""
Entrypoint for the storage stage: inspect what a run actually wrote.

    python -m src.storage.main stats                   # database summary
    python -m src.storage.main stats --province Bali   # one province
    python -m src.storage.main sample --limit 20       # most recent job posts
    python -m src.storage.main checkpoint              # what a resume would skip
    python -m src.storage.main checkpoint --clear      # forget it, next run is fresh
    python -m src.storage.main files                   # every output path + size

Read-only apart from ``checkpoint --clear``. Nothing here touches the network,
so it is safe to run against a database while a scrape is in progress.

``python -m src stats`` calls :func:`cmd_stats` below, so the two stay in step.
"""

from __future__ import annotations

import argparse
import sys

from .. import cli
from .sqlite import SQLiteStore

VERSION = "1.0.0"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m src.storage.main",
        description="Inspect the database, checkpoint and output files from a scrape run.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("command", nargs="?", default="stats",
                   choices=["stats", "sample", "checkpoint", "files"],
                   help="what to show (default: stats)")
    p.add_argument("--province", "-p", metavar="NAME",
                   help="restrict `stats`/`sample` to one province")
    p.add_argument("--limit", type=int, default=5, metavar="N",
                   help="rows for `sample` (default: 5)")
    p.add_argument("--clear", action="store_true",
                   help="checkpoint: delete it, so the next run starts over")
    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return cli.add_common_args(p)


def _db_path(cfg):
    return cfg.path(cfg.storage.get("sqlite_path", "data/database/instagram_jobs.db"))


def _job_clause(province: str | None) -> str:
    """A WHERE fragment usable by both ``count()`` and ``sample()``.

    ``SQLiteStore.sample()`` takes no bound parameters, so the province has to
    be inlined. Doubling any quote keeps a name like ``D'Angelo`` from ending
    the string literal early.
    """
    if not province:
        return "is_job_post = 1"
    return f"is_job_post = 1 AND province = '{province.replace(chr(39), chr(39) * 2)}'"


def cmd_stats(cfg, province: str | None = None) -> int:
    """Database summary. Also serves ``python -m src stats``."""
    path = _db_path(cfg)
    if not path.is_file():
        print(f"No database at {path} — run a scrape first.")
        return 1

    where = _job_clause(province)

    with SQLiteStore(path) as db:
        total = db.count()
        jobs = db.count(where)
        print(f"database   : {path}")
        if province:
            print(f"province   : {province}")
        print(f"records    : {total:,} total, {jobs:,} classified as job posts")
        print("\nby province:")
        for name, n in db.by_province():
            if province and name != province:
                continue
            print(f"  {name:<30} {n:>6,}")
        print("\nmost recent job posts:")
        for row in db.sample(5, where=where):
            print(f"  {row['published_at']}  @{row['account_username']:<22} "
                  f"{(row['job_title'] or '—')[:40]:<40} {row['province'] or '—'}")
    return 0


def cmd_sample(cfg, limit: int, province: str | None) -> int:
    path = _db_path(cfg)
    if not path.is_file():
        print(f"No database at {path} — run a scrape first.")
        return 1

    with SQLiteStore(path) as db:
        rows = db.sample(limit, where=_job_clause(province))
    if not rows:
        print("No matching records.")
        return 1

    for row in rows:
        print("-" * 72)
        print(f"  published : {row['published_at']}")
        print(f"  account   : @{row['account_username']}")
        print(f"  title     : {row['job_title'] or '—'}")
        print(f"  company   : {row.get('company_name') or '—'}")
        print(f"  province  : {row['province'] or '—'}")
        print(f"  url       : {row.get('post_url') or '—'}")
    return 0


def cmd_checkpoint(cfg, clear: bool) -> int:
    from .checkpoint import Checkpoint

    path = cfg.path(cfg.storage.get("checkpoint_path", "data/checkpoints/state.json"))
    print(f"checkpoint : {path}")
    if not path.is_file():
        print("           : none — the next run starts from the beginning.")
        return 0

    checkpoint = Checkpoint(path)
    if clear:
        checkpoint.clear()
        print("           : cleared. The next run will re-crawl every account.")
        return 0

    print(f"completed  : {checkpoint.completed_count()} account(s) already done")
    for province in cfg.provinces:
        done = checkpoint.completed_for(province)
        if done:
            print(f"  {province:<28} {len(done):>4}  {', '.join(sorted(done)[:6])}"
                  + (" …" if len(done) > 6 else ""))
    print("\nPass --clear to discard it, or run a scrape with --fresh.")
    return 0


def cmd_files(cfg) -> int:
    base = cfg.path(cfg.storage.get("base_dir", "data"))
    targets = [
        ("JSONL     ", base / "exports" / "jobs.jsonl"),
        ("CSV       ", base / "exports" / "jobs.csv"),
        ("SQLite    ", _db_path(cfg)),
        ("raw       ", base / "raw"),
        ("processed ", base / "processed"),
        ("clean     ", base / "clean"),
        ("OCR images", base / "ocr" / "images"),
    ]
    for label, path in targets:
        if not path.exists():
            print(f"  {label} —          {path}")
            continue
        if path.is_file():
            size, count = path.stat().st_size, 1
        else:
            files = [f for f in path.rglob("*") if f.is_file()]
            size, count = sum(f.stat().st_size for f in files), len(files)
        print(f"  {label} {_human(size):>9}  {count:>6} file(s)  {path}")
    return 0


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = cli.load(args)

    if args.command == "stats":
        return cmd_stats(cfg, args.province)
    if args.command == "sample":
        return cmd_sample(cfg, args.limit, args.province)
    if args.command == "checkpoint":
        return cmd_checkpoint(cfg, args.clear)
    return cmd_files(cfg)


if __name__ == "__main__":
    sys.exit(main())
