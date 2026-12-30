"""Files the VPS needs to clean one scrape batch, relative to loker-search/:
the processed JSON of that day and the cached flyer images its records point
at (cleaning.vision reads them back to show the flyer to a model).

    python ../autopilot/batch_files.py 2026-11-30      # run from loker-search/

One path per line, for `tar -T -`.
"""
import hashlib
import json
import sys
from pathlib import Path

IMAGE_DIR = Path("data/ocr/images")  # config/settings.yaml: image_cache_dir


def image_path(url: str) -> Path:
    # Same rule as src.ocr.processor.image_cache_path; copied so this runs
    # without loker-search's dependencies.
    return IMAGE_DIR / f"{hashlib.sha256(url.encode('utf-8')).hexdigest()[:24]}.img"


def batch_files(date: str, root: Path = Path(".")) -> list[Path]:
    """Paths relative to ``root`` (the loker-search folder)."""
    jsons = sorted(p.relative_to(root) for p in (root / "data" / "processed" / date).glob("*.json"))
    if not jsons:
        raise SystemExit(f"tidak ada data/processed/{date}/*.json (jalankan dari folder loker-search)")
    images: dict[Path, None] = {}
    for f in jsons:
        for record in json.loads((root / f).read_text(encoding="utf-8")).get("records") or []:
            for url in record.get("image_urls") or []:
                p = image_path(url)
                if (root / p).is_file():
                    images[p] = None
    return jsons + list(images)


if __name__ == "__main__":
    print("\n".join(str(p) for p in batch_files(sys.argv[1])))
