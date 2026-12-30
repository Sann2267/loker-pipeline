"""What is wrong with the listings ALREADY on portal, field by field.

``tools/audit_titles.py`` next door catches a bad title before it is
submitted. This one looks the other way: at the vacancies that are already
live, whose titles and employer names were entered by an earlier, weaker
version of the extractor and can now only be corrected by re-saving them.

    .venv/bin/python tools/audit_posted.py
    .venv/bin/python tools/audit_posted.py --limit 95 --only-problems

Reads portal-autofill's snapshot of the account (``out/posted-on-site.json``,
which is the site's own list) and matches each row to the local cleaned
record it came from. Nothing here touches the network and nothing is
written -- the output is a list for a person to act on.

Two judgements, both deliberately one-sided:

* **Title** -- flagged only when ``TitleGate`` in strict mode refuses it, so
  a title that merely reads oddly to a human is left alone. That gate is the
  same one that picked the 30-listing batch on 2026-08-31.
* **Employer** -- flagged when the name is too thin to be a business
  ("Setrika", "Scuff"), and separately reported when re-extraction from the
  original caption and OCR now yields a better one.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.cleaning.main import build_resources  # noqa: E402
from src.utils.text import alpha_only  # noqa: E402

DEFAULT_POSTED = ROOT.parent / "portal-autofill" / "out" / "posted-on-site.json"
DEFAULT_CLEAN = ROOT / "data" / "clean"

#: portal stores whatever the operator pasted, query string and all, while the
#: tool submits a bare permalink. The shortcode is the only stable part.
_SHORTCODE_RE = re.compile(r"/(?:p|reel|tv)/([A-Za-z0-9_-]+)")

#: A legal-entity prefix means the name is a real registered business however
#: short the rest of it is.
_ENTITY_RE = re.compile(r"^\s*(?:pt|cv|ud|koperasi|yayasan|perum)[\s.]", re.IGNORECASE)


def shortcode(url: str) -> str:
    match = _SHORTCODE_RE.search(url or "")
    return match.group(1) if match else ""


def post_key(url: str, title: str) -> str:
    return f"{shortcode(url)}|{(title or '').strip().lower()}"


def company_is_thin(name: str) -> bool:
    """Too little to identify a business.

    Not a verdict that the name is WRONG -- "Foodgasm Bistro" is thin by this
    measure and perfectly real. It is a shortlist for a person to read.
    """
    name = (name or "").strip()
    if not name:
        return True
    if _ENTITY_RE.match(name):
        return False
    return len(name.split()) <= 2


def load_local(clean_root: Path, dates: list[str] | None) -> dict[str, dict]:
    """Every cleaned record, keyed the way the site rows will be matched."""
    out: dict[str, dict] = {}
    for debug in sorted(clean_root.glob("*/*/debug.json")):
        if dates and debug.parent.parent.name not in dates:
            continue
        payload = json.loads(debug.read_text(encoding="utf-8"))
        for record in payload.get("records", []):
            key = post_key(record.get("sumber_url", ""), record.get("judul_pekerjaan", ""))
            out.setdefault(key, record)
            # A repost carries the same shortcode under a different title, so
            # also index by shortcode alone for the title-changed case.
            out.setdefault(shortcode(record.get("sumber_url", "")), record)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--posted", default=str(DEFAULT_POSTED),
                    help="portal-autofill's snapshot of the live account")
    ap.add_argument("--clean-root", default=str(DEFAULT_CLEAN))
    ap.add_argument("--date", action="append", metavar="YYYY-MM-DD",
                    help="only these scrape days. Repeatable.")
    ap.add_argument("--limit", type=int, default=0,
                    help="only the first N site rows (the account lists "
                         "newest first, so 95 is the tool-entered batch)")
    ap.add_argument("--only-problems", action="store_true",
                    help="leave out the rows that look fine")
    args = ap.parse_args()

    posted_path = Path(args.posted)
    if not posted_path.is_file():
        raise SystemExit(f"tidak ada snapshot di {posted_path}. "
                         "Jalankan `python -m src.existing --show` di portal-autofill.")
    rows = json.loads(posted_path.read_text(encoding="utf-8"))
    if args.limit:
        rows = rows[: args.limit]

    resources = build_resources(ROOT / "config")
    gate = resources.title_gate
    local = load_local(Path(args.clean_root), args.date)

    bad_title: list[tuple[int, dict, str]] = []
    thin_company: list[tuple[int, dict, str]] = []
    unmatched: list[tuple[int, dict]] = []

    for index, row in enumerate(rows, start=1):
        title = (row.get("title") or "").strip()
        company = (row.get("company_name") or "").strip()
        record = local.get(post_key(row.get("source_url", ""), title)) \
            or local.get(shortcode(row.get("source_url", "")))
        if record is None:
            unmatched.append((index, row))

        verdict = gate.verdict(title, strict=True)
        if verdict:
            suggestion = (record or {}).get("judul_pekerjaan") or ""
            if suggestion and gate.verdict(suggestion, strict=True):
                suggestion = ""
            bad_title.append((index, row, suggestion))

        if company_is_thin(company):
            fresh = (record or {}).get("perusahaan") or ""
            better = ""
            if fresh and not company_is_thin(fresh) and alpha_only(fresh) != alpha_only(company):
                better = fresh
            thin_company.append((index, row, better))

    print(f"baris situs diperiksa : {len(rows)}")
    print(f"judul ditolak gate    : {len(bad_title)}")
    print(f"nama perusahaan tipis : {len(thin_company)}")
    print(f"tanpa padanan lokal   : {len(unmatched)}")

    print()
    print("=" * 72)
    print("JUDUL yang ditolak gate ketat")
    print("=" * 72)
    for index, row, suggestion in bad_title:
        arrow = f"  ->  {suggestion}" if suggestion else "  ->  (tidak ada usulan)"
        print(f"#{index:3} {row['title'][:38]:38}{arrow}")

    print()
    print("=" * 72)
    print("NAMA PERUSAHAAN yang terlalu tipis")
    print("=" * 72)
    for index, row, better in thin_company:
        arrow = f"  ->  {better}" if better else "  ->  (ekstraksi ulang tidak menemukan yang lebih baik)"
        print(f"#{index:3} {row['company_name'][:38]:38}{arrow}")

    if unmatched and not args.only_problems:
        print()
        print("=" * 72)
        print("TANPA padanan record lokal (hanya bisa diperbaiki manual)")
        print("=" * 72)
        for index, row in unmatched:
            print(f"#{index:3} {row['title'][:34]:34} | {row['company_name'][:30]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
