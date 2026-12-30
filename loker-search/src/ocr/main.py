#!/usr/bin/env python3
"""
Entrypoint for the OCR stage: run RapidOCR on one image, or many, and see
exactly what it produced — no scrape, no network (unless ``--url`` is given).

    python -m src.ocr.main --image data/ocr/images/<hash>.img
    python -m src.ocr.main --image flyer.jpg --show-boxes
    python -m src.ocr.main --dir data/ocr/images --limit 50 --compare-config
    python -m src.ocr.main --url https://.../flyer.jpg

This exists because the honest way to answer "is the OCR fix actually better?"
is to run it on real images and look, not to reason about it. ``data/ocr/images/``
holds thousands of already-downloaded flyers from real scrapes — a ready-made
regression set, since every one of them already has a prior ``image_ocr_text``
somewhere under ``data/processed/`` to compare against.

``--compare-config`` is the one that matters: it runs the SAME image through
the settings this project shipped with before this cleanup (score threshold
0.5 built into RapidOCR, upscale floor 800px that RapidOCR's own detector then
re-shrinks to 736px anyway, row-major box order, no vocabulary re-spacing) and
through the current ``config/settings.yaml`` values, side by side, and reports
a per-image verdict — better / worse / same — using average alphabetic-token
length as the proxy for "words are still glued together" (Indonesian prose
averages ~6 characters per word; a wall of glued text averages much higher).
That was the diagnostic signal used to find the problem in the first place
(see recon/README.md), so using it here keeps the before/after claim honest
rather than asserting improvement without measuring it.
"""

from __future__ import annotations

import argparse
import statistics
import sys
from pathlib import Path

from .. import cli
from ..utils.text import repair_ocr_spacing
from .processor import RapidOCREngine

VERSION = "1.0.0"

#: The settings this project shipped with before this cleanup, kept here ONLY
#: as the comparison baseline for --compare-config — nothing in the pipeline
#: uses these anymore. RapidOCR's own built-in defaults (text_score=0.5,
#: det_limit_side_len=736) apply when engine_params is empty, which is what
#: this reconstructs.
_OLD_ENGINE = None  # built lazily; see _old_engine()
_NEW_ENGINE = None  # built lazily; see _new_engine()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m src.ocr.main",
        description="Run OCR on one or many images and inspect the raw output.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    src = p.add_argument_group("input (exactly one)")
    src.add_argument("--image", metavar="PATH", help="a local image file")
    src.add_argument("--dir", metavar="PATH", help="a directory of images")
    src.add_argument("--url", metavar="URL", help="download and OCR one image (network)")

    out = p.add_argument_group("output")
    out.add_argument("--show-boxes", action="store_true",
                     help="print each detected box: score, reading-order position, text")
    out.add_argument("--show-parsed", action="store_true",
                     help="also run the caption extractor over the (re-spaced) OCR text")
    out.add_argument("--limit", type=int, default=20, metavar="N",
                     help="--dir: stop after N images (default: 20)")
    out.add_argument("--compare-config", action="store_true",
                     help="run old vs current settings side by side; see module docstring")
    out.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return cli.add_common_args(p)


def _old_engine() -> RapidOCREngine:
    global _OLD_ENGINE
    if _OLD_ENGINE is None:
        _OLD_ENGINE = RapidOCREngine(
            engine_params={},          # RapidOCR's own built-in defaults
            min_box_score=0.0,         # no independent filter
            upscale_min_side=800,      # the old floor
            preprocess=False,
        )
    return _OLD_ENGINE


def _new_engine(cfg) -> RapidOCREngine:
    global _NEW_ENGINE
    if _NEW_ENGINE is None:
        ocr_cfg = cfg.ocr if cfg else {}
        _NEW_ENGINE = RapidOCREngine(
            engine_params=ocr_cfg.get("engine_params"),
            min_box_score=float(ocr_cfg.get("min_box_score", 0.5)),
            upscale_min_side=int(ocr_cfg.get("upscale_min_side", 1400)),
            preprocess=bool(ocr_cfg.get("preprocess", False)),
            rec_lang=str(ocr_cfg.get("rec_lang", "en")),
        )
    return _NEW_ENGINE


def _mean_token_length(text: str) -> float:
    """Average length of alphabetic runs — the glued-text proxy.

    Indonesian prose averages roughly 6 characters/word. Glued OCR output
    (``Melakukanpenawarandanpenjualan``) inflates this well past 10. Not a
    perfect metric — a genuinely long word count as "glued" too — but it is
    exactly the signal that surfaced this problem during diagnosis, applied
    consistently, so an old-vs-new comparison on it is meaningful.
    """
    import re

    tokens = [t for t in re.findall(r"[A-Za-z]+", text) if len(t) >= 2]
    return statistics.mean(len(t) for t in tokens) if tokens else 0.0


def _run_both(image_bytes: bytes, cfg):
    old = _old_engine().read_detailed(image_bytes)
    new = _new_engine(cfg).read_detailed(image_bytes)
    return old, new


def _print_detail(label: str, result, *, show_boxes: bool) -> None:
    print(f"  [{label}] {len(result.texts)} box(es) kept, "
          f"{result.dropped_low_score} dropped by score, "
          f"mean token length {_mean_token_length(result.text):.1f}")
    if show_boxes:
        for i, (text, score) in enumerate(zip(result.texts, result.scores)):
            print(f"      #{i:<3} score={score:.2f}  {text!r}")
    else:
        preview = result.text.replace("\n", " ⏎ ")
        print(f"      {preview[:300]}{'…' if len(preview) > 300 else ''}")


def cmd_one(image_bytes: bytes, label: str, args, cfg) -> tuple[float, float]:
    """Returns (old_mean, new_mean) token length for --compare-config aggregation."""
    print("-" * 72)
    print(f"  {label}")

    if not args.compare_config:
        engine = _new_engine(cfg)
        result = engine.read_detailed(image_bytes)
        _print_detail("current settings", result, show_boxes=args.show_boxes)
        if args.show_parsed:
            _print_parsed(result.text, cfg)
        return (0.0, 0.0)

    old, new = _run_both(image_bytes, cfg)
    _print_detail("OLD (pre-cleanup defaults)", old, show_boxes=args.show_boxes)
    _print_detail("NEW (current settings)   ", new, show_boxes=args.show_boxes)

    old_mean, new_mean = _mean_token_length(old.text), _mean_token_length(new.text)
    if old_mean and new_mean:
        # Lower mean token length = less glued text = closer to real Indonesian
        # prose (~6 chars/word). A verdict needs a deadband — a 0.3-char swing
        # either way is noise, not a real change.
        delta = old_mean - new_mean
        verdict = "BETTER" if delta > 0.5 else "WORSE" if delta < -0.5 else "same"
        print(f"  verdict: {verdict}  (mean token length {old_mean:.1f} -> {new_mean:.1f})")
    if args.show_parsed:
        _print_parsed(new.text, cfg)
    return (old_mean, new_mean)


def _print_parsed(raw_text: str, cfg) -> None:
    from ..extraction.caption import CaptionExtractor

    respaced = repair_ocr_spacing(raw_text)
    fields = CaptionExtractor(cfg.keywords).extract(respaced) if cfg else None
    print(f"      re-spaced: {respaced[:300]}{'…' if len(respaced) > 300 else ''}")
    if fields:
        for key, value in fields.as_dict().items():
            if value:
                print(f"      {key:<18}: {str(value)[:150]}")


def cmd_dir(directory: Path, args, cfg) -> int:
    paths = sorted(p for p in directory.iterdir() if p.is_file())[: args.limit]
    if not paths:
        print(f"No files in {directory}")
        return 1

    deltas: list[float] = []
    better = worse = same = 0
    for path in paths:
        old_mean, new_mean = cmd_one(path.read_bytes(), str(path.name), args, cfg)
        if args.compare_config and old_mean and new_mean:
            delta = old_mean - new_mean
            deltas.append(delta)
            if delta > 0.5:
                better += 1
            elif delta < -0.5:
                worse += 1
            else:
                same += 1

    if args.compare_config and deltas:
        print("\n" + "=" * 72)
        print(f"SUMMARY over {len(deltas)} image(s):")
        print(f"  better : {better}")
        print(f"  worse  : {worse}")
        print(f"  same   : {same}")
        print(f"  mean token-length delta: {statistics.mean(deltas):+.2f} "
              "(positive = less glued text = improvement)")
        if worse > better:
            print("\n  WARNING: more images got worse than better — do not ship this config.")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    given = [bool(args.image), bool(args.dir), bool(args.url)]
    if sum(given) != 1:
        build_parser().print_help()
        print("\n[ERROR] give exactly one of --image, --dir or --url", file=sys.stderr)
        return 2

    cfg = cli.load(args, {"ocr": {"enabled": True}})

    if not _new_engine(cfg).is_available():
        print("[ERROR] rapidocr-onnxruntime is not installed in this environment.",
              file=sys.stderr)
        return 2

    if args.url:
        from ..scraper.browser_profiles import resolve as resolve_browser_profile
        from ..scraper.fetcher import Fetcher

        profile = resolve_browser_profile(cfg.scraper.get("impersonate"))
        with Fetcher(impersonate=profile.impersonate, user_agent=profile.user_agent) as fetcher:
            data = fetcher.get_bytes(args.url, label="image")
        cmd_one(data, args.url, args, cfg)
        return 0

    if args.image:
        path = Path(args.image)
        if not path.is_file():
            print(f"[ERROR] no such file: {path}", file=sys.stderr)
            return 2
        cmd_one(path.read_bytes(), str(path), args, cfg)
        return 0

    directory = Path(args.dir)
    if not directory.is_dir():
        print(f"[ERROR] no such directory: {directory}", file=sys.stderr)
        return 2
    return cmd_dir(directory, args, cfg)


if __name__ == "__main__":
    sys.exit(main())
