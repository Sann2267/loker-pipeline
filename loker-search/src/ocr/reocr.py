#!/usr/bin/env python3
"""
Re-read already-downloaded flyer images with the current OCR settings.

    python -m src.ocr.reocr --date 2026-09-06
    python -m src.ocr.reocr --date 2026-09-06 --province "Jawa Barat"
    python -m src.ocr.reocr --date 2026-09-06 --dry-run

Exists because the OCR engine changed (2026-09-07: the English PP-OCRv4
recognizer replaced the Chinese+English one that glued Indonesian words
together) and the posts scraped before that are still worth cleaning. Every
image the scraper ever OCR'd is cached under ``data/ocr/images/``, keyed on
the image URL, so nothing here touches the network: for each job post in
``data/processed/<date>/<Province>.json`` the cached bytes are read again
through :class:`src.ocr.processor.OCRProcessor` (which also consults and
fills the recognised-text cache under the new engine fingerprint), and the
record's ``image_ocr_text`` / ``image_ocr_slides`` / ``ocr_status`` are
rewritten in place. The same three columns are updated in the SQLite store
(``--no-db`` to skip), so the dashboard's next corpus sync carries them too.

Posts whose images are not in the cache keep their old text -- the CDN URLs
expire within days, so there is nothing to re-download.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

from .. import cli
from ..storage.json_writer import _safe
from .processor import OCRProcessor

ROOT = Path(__file__).resolve().parents[2]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m src.ocr.reocr",
        description="Re-OCR cached flyer images for one scrape date with the current settings.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--date", required=True, metavar="YYYY-MM-DD",
                   help="data/processed/<date>/ to rewrite")
    p.add_argument("--province", "-p", action="append", metavar="NAME",
                   help="restrict to this province. Repeatable.")
    p.add_argument("--all-posts", action="store_true",
                   help="also re-OCR posts the classifier marked as non-job (default: job posts only)")
    p.add_argument("--no-db", action="store_true",
                   help="rewrite the processed JSON only; leave the SQLite store alone")
    p.add_argument("--dry-run", action="store_true",
                   help="OCR and report, but write nothing")
    return cli.add_common_args(p)


def _targets(date: str, provinces: list[str] | None) -> list[Path]:
    date_dir = ROOT / "data" / "processed" / date
    if not date_dir.is_dir():
        raise SystemExit(f"[ERROR] no such directory: {date_dir}")
    if provinces:
        out = []
        for name in provinces:
            candidate = date_dir / f"{_safe(name)}.json"
            if not candidate.is_file():
                raise SystemExit(f"[ERROR] no processed file for province {name!r} in {date_dir}")
            out.append(candidate)
        return out
    return sorted(date_dir.glob("*.json"))


def reocr_record(record: dict, processor: OCRProcessor) -> tuple[bool, int, int]:
    """Rewrite one record's OCR fields from cached images.

    Returns ``(changed, images_read, images_missing)``. A record with no
    cached image at all is left untouched.
    """
    urls = record.get("image_urls") or []
    if isinstance(urls, str):
        urls = [u for u in urls.split(" | ") if u]
    urls = urls[: processor.max_images]
    if not urls:
        return False, 0, 0
    texts: list[str] = []
    read = missing = 0
    started = time.time()
    for url in urls:
        path = processor._cache_path(url)
        if not path or not path.is_file():
            missing += 1
            continue
        data = path.read_bytes()
        if len(data) < processor.min_bytes:
            missing += 1
            continue
        text = processor.read_image(data)
        read += 1
        if text and text.strip():
            texts.append(text.strip())
    if not read:
        return False, 0, missing
    result = processor._assemble(texts, read, missing, int((time.time() - started) * 1000))
    before = (record.get("image_ocr_text"), list(record.get("image_ocr_slides") or []))
    record["image_ocr_text"] = result.text
    record["image_ocr_slides"] = list(result.per_image)
    record["ocr_status"] = result.status
    return (record["image_ocr_text"], record["image_ocr_slides"]) != before, read, missing


def _update_db(db_path: Path, rows: list[dict]) -> int:
    if not rows or not db_path.is_file():
        return 0
    con = sqlite3.connect(str(db_path))
    try:
        cur = con.executemany(
            "UPDATE job_posts SET image_ocr_text=?, image_ocr_slides=?, ocr_status=? WHERE post_id=?",
            [(r["image_ocr_text"], json.dumps(r.get("image_ocr_slides") or [], ensure_ascii=False),
              r.get("ocr_status"), r["post_id"]) for r in rows],
        )
        con.commit()
        return cur.rowcount if cur.rowcount is not None else len(rows)
    finally:
        con.close()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = cli.load(args, {"ocr": {"enabled": True}})
    processor = OCRProcessor(dict(cfg.ocr), fetcher=None, cache_dir=cfg.path("data", "ocr", "images"))
    if not processor.available():
        print("[ERROR] OCR engine not available", file=sys.stderr)
        return 2

    db_path = cfg.path("data", "database", "instagram_jobs.db")
    grand = {"posts": 0, "changed": 0, "images": 0, "missing": 0, "cache_hits": 0}
    for target in _targets(args.date, args.province):
        payload = json.loads(target.read_text(encoding="utf-8"))
        records = payload.get("records", [])
        changed_rows: list[dict] = []
        posts = images = missing = 0
        hits_before = processor.cache_hits
        started = time.time()
        for record in records:
            if not args.all_posts and not record.get("is_job_post"):
                continue
            changed, read, absent = reocr_record(record, processor)
            posts += 1
            images += read
            missing += absent
            if changed:
                changed_rows.append(record)
        elapsed = time.time() - started
        print(
            f"{payload.get('province') or target.stem:<20} "
            f"{posts:>4} posts | {images:>4} images read ({processor.cache_hits - hits_before} from text cache) | "
            f"{missing:>3} not cached | {len(changed_rows):>4} changed | {elapsed:6.1f}s",
            flush=True,
        )
        grand["posts"] += posts
        grand["changed"] += len(changed_rows)
        grand["images"] += images
        grand["missing"] += missing
        if args.dry_run or not changed_rows:
            continue
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(target)
        if not args.no_db:
            _update_db(db_path, changed_rows)
    print(
        f"\nTOTAL {grand['posts']} posts | {grand['images']} images | "
        f"{grand['missing']} not cached | {grand['changed']} records rewritten"
        + (" (dry run, nothing written)" if args.dry_run else "")
    )
    processor.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
