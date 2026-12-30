#!/usr/bin/env python3
"""
Entrypoint for the extraction stage: text in, structured fields out.

    python -m src.extraction.main --text "LOWONGAN KERJA Admin Gudang, PT Maju ..."
    python -m src.extraction.main --file caption.txt
    python -m src.extraction.main --processed data/processed/2026-08-14/Bali.json
    python -m src.extraction.main --processed data/processed/2026-08-14/Bali.json --only-wrong

No network, no OCR, no database — this reads text and runs the same classifier,
caption extractor, contact harvester and location detector the pipeline uses.

That makes it the tool for tuning ``config/keywords.json`` and
``config/locations.json``: edit a weight, re-run this against a saved province
file, and see what moved. Doing the same through a scrape would cost an hour and
a few thousand requests.

``--only-wrong`` re-reads a processed file and shows just the records whose
extracted title looks wrong (empty, or carrying an @handle/#hashtag, or long
enough to be a sentence) — the fastest way to find what the rules still miss.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .. import cli
from ..utils.text import extract_hashtags
from .caption import CaptionExtractor
from .contact import ContactExtractor
from .job import JobClassifier
from .location import LocationDetector

VERSION = "1.0.0"

#: A title is suspicious if it is empty, mentions an account or hashtag, or runs
#: long enough to be caption prose rather than a job title.
_MAX_SANE_TITLE = 45


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m src.extraction.main",
        description="Run the extractors over text or a processed JSON file.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    src = p.add_argument_group("input (exactly one)")
    src.add_argument("--text", "-t", metavar="STRING", help="caption text to analyse")
    src.add_argument("--file", "-f", metavar="PATH", help="file holding one caption")
    src.add_argument("--processed", metavar="PATH",
                     help="a data/processed/<date>/<Province>.json written by a scrape")

    out = p.add_argument_group("output")
    out.add_argument("--only-wrong", action="store_true",
                     help="--processed: show only records with a suspicious job_title")
    out.add_argument("--limit", type=int, metavar="N", help="--processed: stop after N records")
    out.add_argument("--json", dest="as_json", action="store_true",
                     help="emit JSON instead of the human-readable report")
    out.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return cli.add_common_args(p)


class Extractors:
    """The four extractors the pipeline builds, wired from the same config."""

    def __init__(self, cfg):
        self.classifier = JobClassifier(cfg.keywords, cfg.classification)
        self.caption = CaptionExtractor(cfg.keywords)
        self.contact = ContactExtractor(cfg.keywords)
        self.locator = LocationDetector(cfg.locations, cfg.location_detection)

    def run(self, caption: str | None, ocr_text: str | None = None) -> dict:
        hashtags = extract_hashtags(caption)
        verdict = self.classifier.classify(caption, hashtags, ocr_text)
        fields = self.caption.extract(caption)
        if ocr_text:
            fields = fields.merge(self.caption.extract(ocr_text))
        location = self.locator.detect(caption, hashtags, ocr_text)
        return {
            "is_job_post": verdict.is_job_post,
            "confidence": round(verdict.confidence, 3),
            "raw_score": round(verdict.raw_score, 2),
            "signals": verdict.signals[:12],
            **fields.as_dict(),
            "province": location.province,
            "city": location.city,
            "location_confidence": round(location.confidence, 3),
            "location_evidence": location.evidence[:8],
            "hashtags": hashtags[:15],
            "contact": self.contact.extract(caption, ocr_text),
        }


def title_looks_wrong(title: str | None) -> bool:
    if not title or not title.strip():
        return True
    return "@" in title or "#" in title or len(title) > _MAX_SANE_TITLE


def _print_report(result: dict) -> None:
    verdict = "JOB POST" if result["is_job_post"] else "not a job post"
    print(f"  classification : {verdict}  (confidence {result['confidence']}, "
          f"raw {result['raw_score']})")
    if result["signals"]:
        print(f"  signals        : {', '.join(result['signals'])}")
    for key in ("job_title", "company_name", "employment_type", "salary",
                "requirements", "application_method"):
        value = result.get(key)
        if value:
            print(f"  {key:<15}: {str(value).replace(chr(10), ' ⏎ ')[:200]}")
    place = " / ".join(x for x in (result["province"], result["city"]) if x) or "—"
    print(f"  location       : {place}  (confidence {result['location_confidence']})")
    if result["location_evidence"]:
        print(f"  evidence       : {', '.join(result['location_evidence'])}")
    contact = result.get("contact")
    print(f"  contact        : {json.dumps(contact, ensure_ascii=False) if contact else '—'}")


def cmd_one(extractors: Extractors, text: str, as_json: bool) -> int:
    result = extractors.run(text)
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_report(result)
    return 0


def cmd_processed(extractors: Extractors, path: Path, args) -> int:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[ERROR] could not read {path}: {exc}", file=sys.stderr)
        return 2

    # ProcessedJSONWriter writes {"province", "count", "records": [...]}; a bare
    # list is accepted too so a hand-trimmed file still works.
    records = payload.get("records") if isinstance(payload, dict) else payload
    if not isinstance(records, list):
        print(f"[ERROR] {path} has no list of records", file=sys.stderr)
        return 2

    shown = suspicious = 0
    for record in records:
        if not isinstance(record, dict):
            continue
        result = extractors.run(record.get("caption"), record.get("image_ocr_text"))
        wrong = title_looks_wrong(result.get("job_title"))
        suspicious += wrong
        if args.only_wrong and not wrong:
            continue
        if args.limit and shown >= args.limit:
            break
        shown += 1

        if args.as_json:
            print(json.dumps({"post_url": record.get("post_url"), **result}, ensure_ascii=False))
            continue
        print("-" * 72)
        print(f"  {record.get('post_url') or record.get('code') or '?'}"
              f"{'   ← suspicious title' if wrong else ''}")
        _print_report(result)

    total = sum(1 for r in records if isinstance(r, dict))
    if not total:
        print("\nNo records.")
        return 1
    print(f"\n{shown} shown of {total} record(s); "
          f"{suspicious} ({suspicious / total:.0%}) have a suspicious job_title.")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    given = [bool(args.text), bool(args.file), bool(args.processed)]
    if sum(given) != 1:
        build_parser().print_help()
        print("\n[ERROR] give exactly one of --text, --file or --processed", file=sys.stderr)
        return 2

    cfg = cli.load(args, {"ocr": {"enabled": False}})
    extractors = Extractors(cfg)

    if args.processed:
        return cmd_processed(extractors, Path(args.processed), args)

    if args.file:
        path = Path(args.file)
        if not path.is_file():
            print(f"[ERROR] no such file: {path}", file=sys.stderr)
            return 2
        text = path.read_text(encoding="utf-8")
    else:
        text = args.text

    return cmd_one(extractors, text, args.as_json)


if __name__ == "__main__":
    sys.exit(main())
