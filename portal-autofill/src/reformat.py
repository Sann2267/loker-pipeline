"""Re-save already-posted vacancies with properly structured rich text.

The Deskripsi and Persyaratan fields on portal are a contenteditable rich-text
editor, not plain text. Submitting newline-separated text made the site render
the whole thing as one run-on paragraph. The fix is to send the markup the
editor itself produces: a plain heading line, then the items as a ``<ul>``.

Reference format, taken from a listing the operator corrected by hand:

    <b>WE ARE HIRING!</b><ul><li>Staff Promotion</li></ul><br>
    Benefit<ul><li>fee training</li><li>Disediakan Mess</li></ul><br>
    Contact Person<ul><li>08814153961</li></ul>

Empty sections are left out entirely rather than printed as "-", which is
also what the operator did by hand.

**Every other field is read off the edit page and sent back unchanged.** Two
of them have to be, or they are destroyed: ``subcategory_id`` and
``regency_id`` are populated by JavaScript from a ``data-selected``
attribute, so a form submitted before that script runs clears them. That is
already visible on one hand-edited listing, whose subcategory and city came
back empty.

    python -m src.reformat --date 2026-08-26            # preview
    python -m src.reformat --date 2026-08-26 --apply
"""

from __future__ import annotations

import argparse
import datetime as _dt
import html
import logging
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.existing import JOBS_URL, last_page, post_key  # noqa: E402
from src.main import DEFAULT_CLEAN_ROOT, load_pick, load_records  # noqa: E402
from src.mapping import map_all  # noqa: E402
from src.reference import Reference  # noqa: E402
from src.richtext import build_description_html, build_requirements_html  # noqa: E402
from src.session import BASE, extract_csrf, login  # noqa: E402

log = logging.getLogger("reformat")

EDIT_URL = f"{BASE}/marketer/job-edit"

#: Text fields carried straight back. Anything not listed here is either
#: rebuilt (description, requirements), re-minted (csrf_token) or a file
#: upload we must not touch (evidences[]).
_TEXT_FIELDS = (
    "company_name", "company_website", "company_instagram", "company_email",
    "pic_name", "pic_whatsapp", "title", "deadline", "salary_min", "source_url",
)
_SELECT_FIELDS = (
    "job_type", "experience", "category_id", "subcategory_id",
    "province_id", "regency_id", "min_education",
)

_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.DOTALL | re.IGNORECASE)
_UUID_RE = re.compile(r"job-edit\?uuid=([0-9a-f-]{36})")
_SOURCE_RE = re.compile(r'href="(https?://[^"]*(?:instagram\.com|facebook\.com)[^"]*)"')
_DIV_TEXT_RE = re.compile(r"<div[^>]*>(.*?)</div>", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def _text(fragment: str) -> str:
    return " ".join(html.unescape(_TAG_RE.sub(" ", fragment)).split())


def fetch_rows(session: Any, timeout: float = 30.0) -> list[dict]:
    """``[{uuid, title, source_url}]`` for every listing on the account."""
    first = session.get(JOBS_URL, timeout=timeout)
    pages = last_page(first.text)
    out: list[dict] = []
    for page in range(1, pages + 1):
        body = first.text if page == 1 else session.get(
            f"{JOBS_URL}?page={page}", timeout=timeout).text
        for row in _ROW_RE.findall(body):
            uuid = _UUID_RE.search(row)
            source = _SOURCE_RE.search(row)
            if not (uuid and source):
                continue
            divs = [d for d in (_text(x) for x in _DIV_TEXT_RE.findall(row)) if d]
            out.append({
                "uuid": uuid.group(1),
                "title": divs[0] if divs else "",
                "source_url": html.unescape(source.group(1)),
            })
    return out


def read_edit_form(session: Any, uuid: str, timeout: float = 30.0) -> dict[str, str]:
    """Every current value on the edit form, including the JS-driven selects."""
    page = session.get(f"{EDIT_URL}?uuid={uuid}", timeout=timeout)
    if page.status_code != 200 or "/marketer/login" in str(page.url):
        raise RuntimeError(f"cannot open edit form (HTTP {page.status_code})")
    body = page.text

    values: dict[str, str] = {"_csrf": extract_csrf(body) or ""}
    for name in _TEXT_FIELDS:
        match = re.search(
            rf'<input[^>]*name="{re.escape(name)}"[^>]*>', body)
        raw = ""
        if match:
            value = re.search(r'value="([^"]*)"', match.group(0))
            raw = html.unescape(value.group(1)) if value else ""
        values[name] = raw

    for name in _SELECT_FIELDS:
        block = re.search(
            rf'<select[^>]*name="{re.escape(name)}".*?</select>', body, re.S)
        chosen = ""
        if block:
            # Rendered selects mark the saved option; the two JS-populated ones
            # only carry it in data-selected, and losing that silently wipes
            # the field.
            picked = re.search(r'<option[^>]*value="([^"]*)"[^>]*selected', block.group(0))
            if picked:
                chosen = picked.group(1)
            else:
                attr = re.search(r'data-selected="([^"]*)"', block.group(0))
                chosen = attr.group(1) if attr else ""
        values[name] = chosen
    return values


# -- the markup -------------------------------------------------------------
def save(session: Any, uuid: str, values: dict[str, str],
         description_html: str, requirements_html: str, timeout: float = 45.0) -> tuple[bool, str]:
    """Re-save one listing. Returns ``(ok, detail)``."""
    url = f"{EDIT_URL}?uuid={uuid}"
    page = session.get(url, timeout=timeout)
    token = extract_csrf(page.text)
    if not token:
        return False, "csrf_token tidak ditemukan"

    payload = {name: values.get(name, "") for name in (*_TEXT_FIELDS, *_SELECT_FIELDS)}
    payload["description"] = description_html
    payload["requirements"] = requirements_html
    payload["csrf_token"] = token

    response = session.post(
        url, data=payload,
        headers={"Referer": url, "Origin": BASE},
        timeout=timeout, allow_redirects=True,
    )
    text = (response.text or "").lower()
    if response.status_code not in (200, 302):
        return False, f"HTTP {response.status_code}"
    for marker in ("berhasil", "sukses", "tersimpan", "diperbarui", "success"):
        if marker in text:
            return True, "ok"
    for marker in ("gagal", "error", "wajib", "tidak valid"):
        if marker in text:
            return False, "ditolak form: " + " ".join((response.text or "").split())[:160]
    return True, "tersimpan (tanpa pesan konfirmasi)"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", required=True, action="append", metavar="YYYY-MM-DD",
                    help="scrape day to read. Repeatable: the listings on the "
                         "account span many days, and a repair set spans "
                         "whichever ones it needs.")
    ap.add_argument("--apply", action="store_true",
                    help="actually re-save. Without this nothing is written.")
    ap.add_argument("--pick", metavar="FILE",
                    help="restrict to the vacancies listed in this JSON file "
                         "(a list of {source_url, title}), the same format "
                         "src.main --pick takes.")
    ap.add_argument("--skip", action="append", default=[], metavar="UUID",
                    help="leave this listing alone. Repeatable.")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--delay", type=float, default=4.0)
    ap.add_argument("--clean-root", default=str(DEFAULT_CLEAN_ROOT))
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    records = load_records(Path(args.clean_root), args.date, None)
    ready, _ = map_all(records, Reference.load(), today=_dt.date.today())
    mine = {post_key(m.payload["source_url"], m.title): m for m in ready}

    session = login()
    rows = fetch_rows(session)
    log.info("%d lowongan di akun, %d record lokal untuk dicocokkan", len(rows), len(mine))

    wanted_keys = load_pick(Path(args.pick)) if args.pick else None
    targets: list[tuple[dict, Any]] = []
    for row in rows:
        if row["uuid"] in args.skip:
            continue
        key = post_key(row["source_url"], row["title"])
        if wanted_keys is not None and key not in wanted_keys:
            continue
        mapped = mine.get(key)
        if mapped:
            targets.append((row, mapped))
    if wanted_keys is not None and len(targets) < len(wanted_keys):
        log.warning("--pick: %d dari %d baris tidak ketemu di akun/data ini",
                    len(wanted_keys) - len(targets), len(wanted_keys))
    if args.limit:
        targets = targets[: args.limit]

    print(f"cocok dan bisa dirapikan: {len(targets)}")
    if not targets:
        return 0

    if not args.apply:
        out_path = ROOT / "out" / "reformat-preview.txt"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        for row, mapped in targets:
            lines.append("=" * 72)
            lines.append(f"{mapped.title}  --  {mapped.payload['company_name']}")
            lines.append(f"edit: {EDIT_URL}?uuid={row['uuid']}")
            lines.append(f"sumber: {mapped.payload['source_url']}")
            lines.append("-" * 72)
            lines.append("DESKRIPSI (teks polos, sebelum dijadikan markup):")
            for line in (mapped.payload["description"] or "").splitlines():
                lines.append(f"    {line}")
            lines.append("")
            lines.append("PERSYARATAN:")
            for line in (mapped.payload["requirements"] or "").splitlines():
                if line.strip():
                    lines.append(f"    - {line.strip()}")
            lines.append("")
        out_path.write_text("\n".join(lines), encoding="utf-8")
        print(f"preview lengkap: {out_path}")
        print()
        print("DRY RUN - tidak ada yang diubah. Tambahkan --apply untuk menyimpan.")
        return 0

    ok = fail = 0
    for i, (row, mapped) in enumerate(targets, start=1):
        try:
            values = read_edit_form(session, row["uuid"])
            success, detail = save(
                session, row["uuid"], values,
                build_description_html(mapped.payload["description"], mapped.payload["title"]),
                build_requirements_html(mapped.payload["requirements"]),
            )
        except Exception as exc:
            success, detail = False, f"{type(exc).__name__}: {exc}"
        if success:
            ok += 1
            log.info("[%d/%d] OK   %s", i, len(targets), mapped.title)
        else:
            fail += 1
            log.error("[%d/%d] GAGAL %s -- %s", i, len(targets), mapped.title, detail)
        if i < len(targets):
            time.sleep(args.delay)

    print()
    print(f"dirapikan: {ok}  gagal: {fail}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
