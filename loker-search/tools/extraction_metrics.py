"""How much of each post's text actually survives into the clean output?

Run before and after any change to section detection or the cleaning filters:

    .venv/bin/python tools/extraction_metrics.py --date 2026-08-24

The headline number is `lines UNASSIGNED`. Every caption/OCR line that
``split_sections()`` does not put into a bucket is silently discarded, so it
can never reach Deskripsi or Persyaratan no matter what the cleaner does
downstream. That is the metric that explains "the info is on the flyer but
not in the output".
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.cleaning.main import build_resources  # noqa: E402
from src.utils.text import repair_ocr_spacing  # noqa: E402


def measure(date: str, config_dir: Path) -> dict:
    processed = ROOT / "data" / "processed" / date
    if not processed.is_dir():
        raise SystemExit(f"no such directory: {processed}")

    resources = build_resources(config_dir)
    extractor = resources.caption_extractor

    posts = 0
    empty_sections = 0
    total_lines = 0
    assigned_lines = 0

    for path in sorted(processed.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        for record in payload.get("records", []):
            if not record.get("is_job_post"):
                continue
            posts += 1
            caption = record.get("caption") or ""
            ocr = repair_ocr_spacing(record.get("image_ocr_text") or "")

            sections: dict[str, list[str]] = {}
            for text in (caption, ocr):
                for name, body in extractor.split_sections(text).items():
                    sections.setdefault(name, []).append(body)
            if not sections:
                empty_sections += 1

            source_lines = [
                ln.strip()
                for text in (caption, ocr)
                for ln in text.splitlines()
                if ln.strip()
            ]
            total_lines += len(source_lines)
            in_sections = set()
            for bodies in sections.values():
                for body in bodies:
                    for ln in body.splitlines():
                        if ln.strip():
                            in_sections.add(ln.strip())
            assigned_lines += sum(1 for ln in source_lines if ln in in_sections)

    return {
        "posts": posts,
        "posts_with_zero_sections": empty_sections,
        "total_lines": total_lines,
        "assigned_lines": assigned_lines,
        "unassigned_lines": total_lines - assigned_lines,
    }


def measure_clean(date: str) -> dict:
    """Fallback rate and empty-field rate from an already-written clean run."""
    clean_dir = ROOT / "data" / "clean" / date
    rows: list[dict] = []
    seen: set[Path] = set()
    if clean_dir.is_dir():
        for pattern in ("*debug.json", "debug.json"):
            for path in clean_dir.rglob(pattern):
                if path in seen:
                    continue
                seen.add(path)
                payload = json.loads(path.read_text(encoding="utf-8"))
                rows.extend(payload.get("records", []))
    if not rows:
        return {}
    fallback = sum(1 for r in rows if r.get("match_method") == "fallback")
    both_empty = sum(
        1 for r in rows if not r.get("deskripsi") and not r.get("persyaratan")
    )
    return {
        "clean_records": len(rows),
        "category_fallback": fallback,
        "both_blocks_empty": both_empty,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--date", required=True)
    ap.add_argument("--config", default="config")
    args = ap.parse_args()

    stats = measure(args.date, ROOT / args.config)

    pct = 100.0 * stats["unassigned_lines"] / max(stats["total_lines"], 1)
    zero_pct = 100.0 * stats["posts_with_zero_sections"] / max(stats["posts"], 1)

    print(f"=== extraction metrics for {args.date} ===")
    print(f"  job posts                 : {stats['posts']}")
    print(f"  source lines              : {stats['total_lines']}")
    print(f"  lines assigned to sections: {stats['assigned_lines']}")
    print(f"  lines UNASSIGNED (lost)   : {stats['unassigned_lines']}  ({pct:.1f}%)")
    print(f"  posts with ZERO sections  : {stats['posts_with_zero_sections']}  ({zero_pct:.1f}%)")

    clean = measure_clean(args.date)
    if clean:
        n = clean["clean_records"]
        print(f"  --- from the last clean run ({n} records) ---")
        print(f"  category fallback              : {clean['category_fallback']}"
              f"  ({100.0 * clean['category_fallback'] / n:.1f}%)")
        print(f"  deskripsi AND persyaratan empty: {clean['both_blocks_empty']}"
              f"  ({100.0 * clean['both_blocks_empty'] / n:.1f}%)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
