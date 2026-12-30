"""What is already on portal.example, so nothing gets posted twice.

``/marketer/jobs`` lists every vacancy this account has entered, paginated,
and each row carries the Instagram permalink it came from. That permalink is
the same ``source_url`` this tool submits, which makes it an exact dedup key
rather than a fuzzy title match.

    python -m src.existing            # snapshot to out/posted-on-site.json
    python -m src.existing --show     # ... and print what it found

``src.main`` reads that snapshot alongside ``out/submitted.json`` and refuses
to re-post anything in either, and refreshes it automatically before a
``--submit`` run so entries made by hand in the browser are also respected.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.session import BASE, login  # noqa: E402

log = logging.getLogger("existing")

JOBS_URL = f"{BASE}/marketer/jobs"
POSTED_PATH = ROOT / "out" / "posted-on-site.json"

_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.DOTALL | re.IGNORECASE)
_SOURCE_RE = re.compile(r'href="(https?://[^"]*(?:instagram\.com|facebook\.com)[^"]*)"')
_DIV_TEXT_RE = re.compile(r"<div[^>]*>(.*?)</div>", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_PAGE_RE = re.compile(r"[?&]page=(\d+)")


#: Instagram permalinks come back from the dashboard with whatever tracking
#: query string the operator pasted in ("?utm_source=ig_web_copy_link&igsh=..."),
#: HTML-escaped on top. This tool submits the bare permalink. Comparing the
#: raw strings therefore never matches, so both sides are reduced to the post
#: shortcode, which is the only part that identifies the posting.
_SHORTCODE_RE = re.compile(r"/(?:p|reel|tv)/([A-Za-z0-9_-]+)")


def post_key(source_url: str | None, title: str | None) -> str:
    """The identity of one listing: post shortcode plus job title.

    Title is part of the key on purpose -- one post advertising six roles is
    six separate listings, and the operator has already entered posts that way.
    """
    url = html.unescape(source_url or "")
    match = _SHORTCODE_RE.search(url)
    ident = match.group(1) if match else url.split("?")[0].rstrip("/").lower()
    return f"{ident}|{(title or '').strip().lower()}"


def _text(fragment: str) -> str:
    return " ".join(html.unescape(_TAG_RE.sub(" ", fragment)).split())


def parse_rows(page_html: str) -> list[dict]:
    """One dict per listed vacancy: title, company, and its source URL."""
    rows: list[dict] = []
    for row in _ROW_RE.findall(page_html):
        source = _SOURCE_RE.search(row)
        if not source:
            continue  # header row, or a row with no source link
        divs = [_text(d) for d in _DIV_TEXT_RE.findall(row)]
        divs = [d for d in divs if d]
        rows.append({
            "title": divs[0] if divs else "",
            "company_name": divs[1] if len(divs) > 1 else "",
            "location": divs[2] if len(divs) > 2 else "",
            "source_url": source.group(1),
        })
    return rows


def last_page(page_html: str) -> int:
    pages = [int(n) for n in _PAGE_RE.findall(page_html)]
    return max(pages) if pages else 1


def fetch_posted(session: Any, timeout: float = 30.0, max_pages: int = 1000) -> list[dict]:
    """Every vacancy already on the account, walking the pager to the end."""
    first = session.get(JOBS_URL, timeout=timeout)
    if first.status_code != 200 or "/marketer/login" in str(first.url):
        raise RuntimeError(f"cannot read {JOBS_URL} (HTTP {first.status_code})")

    total_pages = min(last_page(first.text), max_pages)
    rows = parse_rows(first.text)
    log.info("page 1/%d: %d vacancies", total_pages, len(rows))

    for page in range(2, total_pages + 1):
        response = session.get(f"{JOBS_URL}?page={page}", timeout=timeout)
        if response.status_code != 200:
            log.warning("page %d returned HTTP %d, stopping", page, response.status_code)
            break
        found = parse_rows(response.text)
        log.info("page %d/%d: %d vacancies", page, total_pages, len(found))
        if not found:
            break
        rows.extend(found)

    # The same post can legitimately appear more than once when it advertised
    # several positions, so dedup on URL AND title, not URL alone.
    seen: set[str] = set()
    unique: list[dict] = []
    for row in rows:
        row["source_url"] = html.unescape(row["source_url"])
        key = post_key(row["source_url"], row["title"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return unique


def load_posted(path: Path | None = None) -> set[str]:
    """``{source_url|title}`` keys from the snapshot, matching src.main."""
    path = path or POSTED_PATH
    if not path.is_file():
        return set()
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return set()
    return {post_key(r.get("source_url"), r.get("title")) for r in rows}


def posted_titles_by_post(path: Path | None = None) -> dict[str, list[str]]:
    """``{shortcode: [titles already on the site]}``.

    Used to flag the near-miss case: the post is already on portal under a
    title that does not match ours. That is usually a genuinely different
    position from the same flyer, but it is also exactly what a typo or a
    differently-worded title looks like, so it is surfaced rather than
    assumed either way.
    """
    path = path or POSTED_PATH
    if not path.is_file():
        return {}
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    index: dict[str, list[str]] = {}
    for row in rows:
        code = post_key(row.get("source_url"), "").split("|")[0]
        index.setdefault(code, []).append(row.get("title") or "")
    return index


def save_posted(rows: list[dict], path: Path | None = None) -> Path:
    path = path or POSTED_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def refresh(session: Any | None = None) -> list[dict]:
    rows = fetch_posted(session or login())
    save_posted(rows)
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--show", action="store_true", help="print every vacancy found")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    rows = refresh()
    urls = {r["source_url"] for r in rows}
    print()
    print(f"sudah ada di portal : {len(rows)} lowongan dari {len(urls)} postingan")
    print(f"disimpan ke         : {POSTED_PATH}")
    if args.show:
        print()
        for row in rows:
            print(f"  {row['title'][:34]:36} {row['company_name'][:26]:28} {row['source_url']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
