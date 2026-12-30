#!/usr/bin/env python3
"""Phase 1 of a flyer sent to the bot by hand: OCR its images in place.

    python scripts/manual_flyer_ocr.py data/manual/<job>/processed.json

The autopilot (autopilot/flyer.py) has already copied the images into the OCR
image cache under ``manual://<job>/img-NN.jpg`` keys, so this is the same
re-read ``src.ocr.reocr`` does for scraped posts: no network. Prints one line,
``ocr <status> <images read>/<images>``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import cli  # noqa: E402
from src.ocr.processor import OCRProcessor  # noqa: E402
from src.ocr.reocr import reocr_record  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("processed")
    ap.add_argument("--config", default=None)
    args = ap.parse_args(argv)
    cfg = cli.load(args, {"ocr": {"enabled": True}})
    processor = OCRProcessor(dict(cfg.ocr), fetcher=None, cache_dir=cfg.path("data", "ocr", "images"))
    if not processor.available():
        print("ocr engine_unavailable 0/0")
        return 2
    path = Path(args.processed)
    payload = json.loads(path.read_text(encoding="utf-8"))
    read = total = 0
    for record in payload.get("records", []):
        total += len(record.get("image_urls") or [])
        _changed, n, _missing = reocr_record(record, processor)
        read += n
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    status = payload["records"][0].get("ocr_status") if payload.get("records") else "skipped"
    print(f"ocr {status} {read}/{total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
