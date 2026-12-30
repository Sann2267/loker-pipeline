#!/usr/bin/env python3
"""
Entrypoint for the cleaning stage: processed scrape JSON → entry-ready TXT.

    python -m src.cleaning.main --date 2026-08-13
    python -m src.cleaning.main --date 2026-08-13 --province Lampung
    python -m src.cleaning.main --input data/processed/2026-08-13/Lampung.json
    python -m src.cleaning.main --date 2026-08-13 --all

The same thing is reachable as ``python -m src clean --date 2026-08-13``, which
forwards its arguments here unchanged.

Reads ``data/processed/<date>/<Province>.json`` (produced by a scrape run) and
re-extracts eight data-entry-ready fields per vacancy from ``caption`` +
``image_ocr_text`` — the scraper's own structured fields are unreliable on
aggregator reposts, because there the caption describes the aggregator rather
than the vacancy (the rule is spelled out in this package's ``__init__.py``).
Writes three files per province to ``data/clean/<date>/``:

    <Province>/clean.txt    — ready to copy into the entry form
    <Province>/review.txt   — incomplete / expired / uncategorised, for a human check
    <Province>/debug.json   — every field plus match metadata, for audit

Pure local file processing: no network access, and ``data/processed/`` is
never written to.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys
from pathlib import Path

import yaml

from ..storage.json_writer import _safe
from .cleaner import CleanerResources, clean_payload
from .llm import LLMExtractor
from .report import render_clean_txt, render_debug_json, render_review_txt

ROOT = Path(__file__).resolve().parents[2]
VERSION = "1.0.0"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m src.cleaning.main",
        description="Turn data/processed/<date>/<Province>.json into entry-ready TXT.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--date", metavar="YYYY-MM-DD",
                    help="process data/processed/<date>/ (all provinces unless --province is given)")
    p.add_argument("--province", "-p", action="append", metavar="NAME",
                    help="restrict to this province (matches <Province>.json). Repeatable.")
    p.add_argument("--input", metavar="PATH", help="process exactly one processed JSON file")
    p.add_argument("--all", action="store_true",
                    help="process every province file for --date (default when --province is omitted)")
    p.add_argument("--output-dir", metavar="PATH",
                    help="override the default data/clean/<date>/ output directory")
    p.add_argument("--config", default="config", metavar="DIR",
                    help="directory holding categories.json / category_keywords.json / "
                         "keywords.json / locations.json / settings.yaml (default: config)")
    llm = p.add_mutually_exclusive_group()
    llm.add_argument("--llm", dest="llm", action="store_true", default=None,
                     help="read each post with the LLM extractor (default: cleaning.llm.enabled in settings.yaml)")
    llm.add_argument("--no-llm", dest="llm", action="store_false",
                     help="regex extractors only, no network")
    vision = p.add_mutually_exclusive_group()
    vision.add_argument("--vision", dest="vision", action="store_true", default=None,
                        help="send the flyer image to a multimodal model first (default: cleaning.llm.vision.enabled)")
    vision.add_argument("--no-vision", dest="vision", action="store_false",
                        help="OCR text only, even if settings enable vision")
    p.add_argument("--require-phone", dest="require_phone", action="store_true", default=None,
                    help="rows without a mobile number go to review (default: cleaning.require_phone)")
    p.add_argument("--allow-no-phone", dest="require_phone", action="store_false")
    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return p


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def build_resources(config_dir: Path) -> CleanerResources:
    keywords = _load_json(config_dir / "keywords.json")
    locations = _load_json(config_dir / "locations.json")
    categories = _load_json(config_dir / "categories.json")
    category_keywords = _load_json(config_dir / "category_keywords.json")
    settings_path = config_dir / "settings.yaml"
    location_cfg = None
    if settings_path.is_file():
        location_cfg = _load_yaml(settings_path).get("location_detection")
    return CleanerResources(keywords, locations, categories, category_keywords, location_cfg)


def cleaning_settings(config_dir: Path) -> dict:
    settings_path = config_dir / "settings.yaml"
    if not settings_path.is_file():
        return {}
    return _load_yaml(settings_path).get("cleaning") or {}


def model_scores(config_dir: Path) -> dict[str, float]:
    """Measured scores (scripts/eval_extraction.py --per-model); a model without one is used."""
    try:
        data = json.loads((config_dir / "model_scores.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {m: float(v["score"]) for m, v in (data.get("scores") or {}).items() if v.get("score") is not None}


def build_llm(config_dir: Path, resources: CleanerResources, enabled: bool | None,
              vision: bool | None = None, scored: bool = True) -> LLMExtractor | None:
    cfg = dict(cleaning_settings(config_dir).get("llm") or {})
    if scored:
        cfg["scores"] = model_scores(config_dir)
    if enabled is not None:
        cfg["enabled"] = enabled
    if vision is not None:
        cfg["vision"] = dict(cfg.get("vision") or {}, enabled=vision)
    if not cfg.get("enabled", True):
        return None
    if cfg.get("cache_dir"):
        cfg["cache_dir"] = str((ROOT / cfg["cache_dir"]) if not Path(cfg["cache_dir"]).is_absolute() else cfg["cache_dir"])
    extractor = LLMExtractor(cfg, resources.taxonomy.categories, occupations=resources.occupations)
    if not extractor.available:
        print(f"[LLM] tidak dipakai: {extractor.reason_unavailable} -- lanjut dengan regex saja")
        return None
    if extractor.vision_enabled:
        print(f"[LLM] vision: {', '.join(extractor.vision_models)} (gambar flyer dari cache OCR)")
    if extractor.weak:
        print(f"[LLM] tidak dipakai (skor < {extractor.min_score:g}): {', '.join(extractor.weak)}")
    return extractor


def _resolve_targets(args: argparse.Namespace) -> list[Path]:
    if args.input:
        path = Path(args.input)
        if not path.is_file():
            raise SystemExit(f"[ERROR] --input file not found: {path}")
        return [path]

    if not args.date:
        raise SystemExit("[ERROR] --date is required unless --input is given")

    date_dir = ROOT / "data" / "processed" / args.date
    if not date_dir.is_dir():
        raise SystemExit(f"[ERROR] no such directory: {date_dir}")

    if args.province:
        targets = []
        for name in args.province:
            candidate = date_dir / f"{_safe(name)}.json"
            if not candidate.is_file():
                available = ", ".join(sorted(f.stem for f in date_dir.glob("*.json")))
                raise SystemExit(
                    f"[ERROR] no processed file for province {name!r} in {date_dir}\n"
                    f"        available: {available or '(none)'}"
                )
            targets.append(candidate)
        return targets

    # Bare --date and --date --all behave identically: every province file.
    targets = sorted(date_dir.glob("*.json"))
    if not targets:
        raise SystemExit(f"[ERROR] no processed JSON files in {date_dir}")
    return targets


def _output_dir(args: argparse.Namespace, input_path: Path) -> Path:
    if args.output_dir:
        return Path(args.output_dir)
    date = args.date or input_path.parent.name
    return ROOT / "data" / "clean" / date


def process_one(input_path: Path, resources: CleanerResources, out_dir: Path,
                llm: LLMExtractor | None = None, require_phone: bool = False) -> None:
    try:
        payload = _load_json(input_path)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[SKIP] {input_path}: could not read/parse ({exc})")
        return

    source_label = str(input_path.relative_to(ROOT)) if input_path.is_relative_to(ROOT) else str(input_path)
    result = clean_payload(payload, source_label, resources, llm=llm, require_phone=require_phone)

    stem = _safe(result.province or input_path.stem)
    # One directory per province rather than three files loose in the date
    # directory: at 38 provinces that was 114 files in one listing, and the
    # three that belong together did not sit together.
    prov_dir = out_dir / stem
    prov_dir.mkdir(parents=True, exist_ok=True)
    now = _dt.datetime.now().astimezone()

    (prov_dir / "clean.txt").write_text(render_clean_txt(result, processed_at=now), encoding="utf-8")
    (prov_dir / "review.txt").write_text(render_review_txt(result, processed_at=now), encoding="utf-8")
    (prov_dir / "debug.json").write_text(render_debug_json(result), encoding="utf-8")

    print(
        f"{result.province or input_path.stem:<20} "
        f"{result.job_posts:>4} loker | "
        f"{len(result.clean):>4} siap entry | "
        f"{len(result.review):>4} review | "
        f"{result.duplicates_removed:>3} duplikat | "
        f"{result.dropped_junk:>3} dibuang"
        + (f" | {result.llm_posts:>3} via LLM" if llm is not None else "")
    )
    if result.fallback_titles:
        print(f"{'':<20} -> Lainnya/Lainnya: {', '.join(result.fallback_titles[:15])}"
              + (" ..." if len(result.fallback_titles) > 15 else ""))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    config_dir = (ROOT / args.config) if not Path(args.config).is_absolute() else Path(args.config)
    if not config_dir.is_dir():
        print(f"[CONFIG ERROR] no such directory: {config_dir}", file=sys.stderr)
        return 2

    try:
        resources = build_resources(config_dir)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"[CONFIG ERROR] {exc}", file=sys.stderr)
        return 2

    try:
        targets = _resolve_targets(args)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 2

    settings = cleaning_settings(config_dir)
    require_phone = bool(settings.get("require_phone", True)) if args.require_phone is None else args.require_phone
    llm = build_llm(config_dir, resources, args.llm, vision=args.vision)

    for i, target in enumerate(targets, 1):
        # Read by the autopilot's Telegram progress message: "[PROV 12/35] Jawa Barat | token 812345".
        used = llm.stats["prompt_tokens"] + llm.stats["completion_tokens"] if llm is not None else 0
        print(f"[PROV {i}/{len(targets)}] {target.stem.replace('_', ' ')} | token {used}", flush=True)
        out_dir = _output_dir(args, target)
        process_one(target, resources, out_dir, llm=llm, require_phone=require_phone)

    if llm is not None:
        print(llm.summary())
    return 0


if __name__ == "__main__":
    sys.exit(main())
