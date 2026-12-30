"""Snapshot of every id the job-create form submits.

The form posts numeric ids, not names: ``category_id=18``, not
``category_id=Administrasi & Sekretariat``. Category and province ids are in
the page markup; subcategory and regency are loaded on demand from two public
endpoints that need no login:

    /api/subcategories.php?category_id=N   -> [{"id": .., "name": ..}, ...]
    /api/regencies.php?province_id=N       -> [{"id": .., "name": ..}, ...]

Fetching all of them takes ~56 requests, so the result is cached in
``data/portal-reference.json`` and re-read on every later run. Rebuild with:

    python -m src.reference --refresh

The four Papua provinces created in 2022-2023 (Papua Selatan, Papua Tengah,
Papua Pegunungan, Papua Barat Daya) are not in portal's list of 34, so
PROVINCE_ALIASES folds them back into the parent province they were split
from. Without that, every vacancy from those regions would be unsubmittable.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.session import BASE, JOB_CREATE_URL, login  # noqa: E402

log = logging.getLogger("reference")

REFERENCE_PATH = ROOT / "data" / "portal-reference.json"

#: Province names this project uses that portal does not offer, mapped to the
#: province they were part of before the 2022-2023 split.
PROVINCE_ALIASES = {
    "papua selatan": "Papua",
    "papua tengah": "Papua",
    "papua pegunungan": "Papua",
    "papua barat daya": "Papua Barat",
}


def _norm(text: str) -> str:
    return " ".join((text or "").strip().lower().split())


def _options(schema: dict, field: str) -> dict[str, str]:
    """``{normalised label: value}`` for one select, placeholder dropped."""
    for entry in schema.get("fields", []):
        if entry.get("name") == field and entry.get("kind") == "select":
            return {
                _norm(o["label"]): o["value"]
                for o in entry.get("options", [])
                if o.get("value")
            }
    return {}


def build(session: Any, schema: dict, delay: float = 0.4) -> dict:
    """Fetch every dependent list. ``session`` may be anonymous for the two
    APIs, but the schema itself came from the authenticated page."""
    categories = _options(schema, "category_id")
    provinces = _options(schema, "province_id")

    subcategories: dict[str, dict[str, str]] = {}
    for name, cat_id in sorted(categories.items(), key=lambda kv: int(kv[1])):
        url = f"{BASE}/api/subcategories.php?category_id={cat_id}"
        rows = session.get(url, timeout=30).json()
        subcategories[cat_id] = {_norm(r["name"]): str(r["id"]) for r in rows}
        log.info("category %-3s %-32s %d subcategories", cat_id, name, len(rows))
        time.sleep(delay)

    regencies: dict[str, dict[str, str]] = {}
    for name, prov_id in sorted(provinces.items(), key=lambda kv: int(kv[1])):
        url = f"{BASE}/api/regencies.php?province_id={prov_id}"
        rows = session.get(url, timeout=30).json()
        regencies[prov_id] = {_norm(r["name"]): str(r["id"]) for r in rows}
        log.info("province %-3s %-32s %d regencies", prov_id, name, len(rows))
        time.sleep(delay)

    return {
        "source": JOB_CREATE_URL,
        # The VALUES, not the normalised label keys: these three selects post
        # their label verbatim ("Penuh Waktu"), and mapping.py checks its
        # defaults against this list before using them. Storing the lowercased
        # keys made every check fail, silently forcing the default.
        "job_type": sorted(_options(schema, "job_type").values()),
        "experience": sorted(_options(schema, "experience").values()),
        "min_education": sorted(_options(schema, "min_education").values()),
        "categories": categories,
        "subcategories": subcategories,
        "provinces": provinces,
        "regencies": regencies,
    }


class Reference:
    """Lookups from a name to the id the form wants."""

    def __init__(self, data: dict):
        self.data = data
        self.categories = data["categories"]
        self.subcategories = data["subcategories"]
        self.provinces = data["provinces"]
        self.regencies = data["regencies"]
        self.job_types = set(data.get("job_type", []))
        self.experiences = set(data.get("experience", []))
        self.educations = set(data.get("min_education", []))

    @classmethod
    def load(cls, path: Path | None = None) -> "Reference":
        path = path or REFERENCE_PATH
        if not path.is_file():
            raise SystemExit(
                f"no reference data at {path}. Run: python -m src.reference --refresh"
            )
        return cls(json.loads(path.read_text(encoding="utf-8")))

    # -- lookups -------------------------------------------------------------
    def category_id(self, name: str | None) -> str | None:
        return self.categories.get(_norm(name or ""))

    def subcategory_id(self, category_id: str | None, name: str | None) -> str | None:
        if not category_id or not name:
            return None
        return self.subcategories.get(category_id, {}).get(_norm(name))

    def province_id(self, name: str | None) -> str | None:
        key = _norm(name or "")
        if not key:
            return None
        if key in self.provinces:
            return self.provinces[key]
        alias = PROVINCE_ALIASES.get(key)
        return self.provinces.get(_norm(alias)) if alias else None

    def regency_id(self, province_id: str | None, name: str | None) -> str | None:
        if not province_id or not name:
            return None
        table = self.regencies.get(province_id, {})
        key = _norm(name)
        if key in table:
            return table[key]
        # "Kota Bandar Lampung" vs "Bandar Lampung", and the reverse.
        for prefix in ("kota ", "kabupaten ", "kab "):
            if key.startswith(prefix) and key[len(prefix):] in table:
                return table[key[len(prefix):]]
            if prefix + key in table:
                return table[prefix + key]
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--refresh", action="store_true",
                    help="re-fetch everything and overwrite the cache")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if REFERENCE_PATH.is_file() and not args.refresh:
        ref = Reference.load()
        print(f"{REFERENCE_PATH} already exists:")
        print(f"  categories {len(ref.categories)}  provinces {len(ref.provinces)}")
        print("  pass --refresh to rebuild")
        return 0

    schema_path = ROOT / "out" / "form-schema.json"
    if not schema_path.is_file():
        raise SystemExit("run `python -m src.form_recon` first")
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    session = login()
    data = build(session, schema)
    REFERENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
    REFERENCE_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    total_sub = sum(len(v) for v in data["subcategories"].values())
    total_reg = sum(len(v) for v in data["regencies"].values())
    print(f"categories    {len(data['categories'])}")
    print(f"subcategories {total_sub}")
    print(f"provinces     {len(data['provinces'])}")
    print(f"regencies     {total_reg}")
    print(f"written to    {REFERENCE_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
