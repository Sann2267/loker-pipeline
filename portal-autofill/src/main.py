"""Fill portal.example/marketer/job-create from loker-search's cleaned output.

    python -m src.main --date 2026-08-24                    # preview only
    python -m src.main --date 2026-08-24 --province Lampung
    python -m src.main --date 2026-08-24 --submit           # actually post

Preview is the default and touches the network only to log in. It writes
``out/preview-<date>.txt`` showing every field that would be sent, plus the
list of vacancies it refuses to send and why.

``--submit`` posts for real, one vacancy at a time, with a delay between
them. Every success is appended to ``out/submitted.json`` and skipped on
later runs, so re-running after an interruption does not double-post.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.existing import (  # noqa: E402
    load_posted, post_key, posted_titles_by_post, refresh as refresh_posted,
)
from src.mapping import Mapped, map_all, quality_breakdown, quality_score  # noqa: E402
from src.reference import Reference  # noqa: E402
from src.richtext import build_description_html, build_requirements_html  # noqa: E402
from src.session import JOB_CREATE_URL, extract_csrf, login  # noqa: E402

log = logging.getLogger("portal")

#: loker-search writes data/clean/<date>/<Province>/debug.json
DEFAULT_CLEAN_ROOT = ROOT.parent / "loker-search" / "data" / "clean"

SUBMITTED_PATH = ROOT / "out" / "submitted.json"


def load_records(clean_root: Path, date: str | list[str],
                 provinces: list[str] | None) -> list[dict]:
    """Rows for one date, or for several pooled together.

    A hand-reviewed selection routinely spans more than one scrape day, so
    ``date`` also takes a list. ``map_all`` deduplicates the pooled rows on
    source URL + title, which is what makes pooling safe: a vacancy reposted
    on two days is still one listing.
    """
    dates = [date] if isinstance(date, str) else list(date)
    wanted = {p.lower().replace(" ", "_") for p in (provinces or [])}
    records: list[dict] = []
    for one in dates:
        date_dir = clean_root / one
        if not date_dir.is_dir():
            raise SystemExit(f"no cleaned data at {date_dir}")
        for debug in sorted(date_dir.glob("*/debug.json")):
            province_dir = debug.parent.name
            if wanted and province_dir.lower() not in wanted:
                continue
            payload = json.loads(debug.read_text(encoding="utf-8"))
            for record in payload.get("records", []):
                record.setdefault("_province_dir", province_dir)
                records.append(record)
    if not records:
        raise SystemExit(f"no records found in {', '.join(dates)}"
                         + (f" for {provinces}" if provinces else ""))
    return records


def load_pick(path: Path) -> set[str]:
    """Post keys from a hand-reviewed selection file.

    JSON, a list of objects carrying ``source_url`` and ``title`` -- the same
    two fields ``out/submitted.json`` records, so a past run's output can be
    fed straight back in. Matched on ``post_key``, not on the raw URL, for the
    reason the README gives: the strings differ, the shortcode does not.
    """
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"tidak bisa membaca --pick {path}: {exc}")
    if not isinstance(rows, list):
        raise SystemExit(f"--pick {path} harus berisi list JSON")
    keys: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not row.get("source_url") or not row.get("title"):
            raise SystemExit(f"--pick {path}: tiap baris butuh source_url dan title")
        keys.add(post_key(row["source_url"], row["title"]))
    if not keys:
        raise SystemExit(f"--pick {path} kosong")
    return keys


def load_submitted() -> set[str]:
    if not SUBMITTED_PATH.is_file():
        return set()
    try:
        rows = json.loads(SUBMITTED_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return set()
    return {post_key(r.get("source_url"), r.get("title")) for r in rows}


def record_submitted(entry: dict) -> None:
    SUBMITTED_PATH.parent.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    if SUBMITTED_PATH.is_file():
        try:
            rows = json.loads(SUBMITTED_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            rows = []
    rows.append(entry)
    SUBMITTED_PATH.write_text(
        json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def render_preview(ready: list[Mapped], skipped: list[Mapped], date: str) -> str:
    rule = "=" * 72
    out: list[str] = [
        f"PORTAL JOB-CREATE PREVIEW - {date}",
        f"siap dikirim : {len(ready)}",
        f"dilewati     : {len(skipped)}",
        rule,
        "",
    ]
    for i, item in enumerate(ready, start=1):
        out += [rule, f"[{i}] {item.title}", rule]
        for key, value in item.payload.items():
            if key in ("description", "requirements"):
                continue
            out.append(f"  {key:<18}: {value or '-'}")
        out.append("")
        out.append("  description:")
        out += ["    " + line for line in (item.payload.get("description") or "-").splitlines()]
        out.append("")
        out.append("  requirements:")
        out += ["    " + line for line in (item.payload.get("requirements") or "-").splitlines()]
        if item.notes:
            out.append("")
            out.append("  catatan: " + "; ".join(item.notes))
        out.append("")

    if skipped:
        out += [rule, "DILEWATI (tidak dikirim)", rule]
        for item in skipped:
            out.append(f"  - {item.title}  [{item.post_url}]")
            for reason in item.skipped:
                out.append(f"      {reason}")
    return chr(10).join(out) + chr(10)


def preview_document(ready: list[Mapped], skipped: list[Mapped], date: str,
                     total_records: int, submit: bool) -> dict:
    """The preview as data, for the dashboard. Same content as the text file.

    ``key`` is ``post_key`` so a selection made on screen can be fed back in
    through ``--pick`` and match exactly what this run would have sent.
    """
    def key(item: Mapped) -> str:
        return post_key(item.payload.get("source_url") or item.post_url, item.title)

    return {
        "date": date,
        "generated_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "submit": submit,
        "total_records": total_records,
        "ready": [
            {"key": key(i), "title": i.title, "post_url": i.post_url, "payload": i.payload,
             "notes": i.notes, "score": quality_score(i), "quality": quality_breakdown(i)}
            for i in ready
        ],
        "skipped": [
            {"key": key(i), "title": i.title, "post_url": i.post_url, "reasons": i.skipped,
             "company_name": i.payload.get("company_name") or None,
             "province": i.payload.get("province_id") or None}
            for i in skipped
        ],
    }


def submit_one(session: Any, payload: dict, timeout: float = 45.0) -> tuple[bool, str]:
    """Post one vacancy. Returns ``(ok, detail)``.

    The CSRF token is re-read from a fresh GET of the form before every post,
    rather than reused: it is minted per page render, and a stale one is
    rejected.
    """
    page = session.get(JOB_CREATE_URL, timeout=timeout)
    if page.status_code != 200 or "/marketer/login" in str(page.url):
        return False, f"form tidak bisa dibuka (HTTP {page.status_code})"

    token = extract_csrf(page.text)
    if not token:
        return False, "csrf_token tidak ditemukan di form"

    body = dict(payload)
    # Deskripsi and Persyaratan are a rich-text editor, so plain newlines
    # collapse into one run-on paragraph. Converted here rather than in the
    # payload so the preview stays readable as text.
    body["description"] = build_description_html(payload["description"], payload["title"])
    body["requirements"] = build_requirements_html(payload["requirements"])
    body["csrf_token"] = token
    response = session.post(
        JOB_CREATE_URL, data=body,
        headers={"Referer": JOB_CREATE_URL, "Origin": "https://portal.example",
                 "Content-Type": "application/x-www-form-urlencoded"},
        timeout=timeout, allow_redirects=True,
    )

    text = (response.text or "").lower()
    if response.status_code not in (200, 302):
        return False, f"HTTP {response.status_code}"
    # The form re-renders itself with the error when it rejects input, so a
    # 200 alone does not mean the row was created.
    for marker in ("berhasil", "sukses", "tersimpan", "success"):
        if marker in text:
            return True, "ok"
    for marker in ("gagal", "error", "wajib", "tidak valid", "invalid"):
        if marker in text:
            snippet = " ".join((response.text or "").split())[:180]
            return False, f"ditolak form: {snippet}"
    if str(response.url) != JOB_CREATE_URL:
        return True, f"redirect ke {response.url}"
    return False, "hasil tidak jelas - cek dashboard sebelum lanjut"


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m src.main", description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", required=True, action="append", metavar="YYYY-MM-DD",
                    help="scrape day to read. Repeatable: a hand-reviewed "
                         "selection often spans several days.")
    ap.add_argument("--province", "-p", action="append", metavar="NAME",
                    help="restrict to this province directory. Repeatable.")
    ap.add_argument("--submit", action="store_true",
                    help="actually post. Without this nothing is sent.")
    ap.add_argument("--only", metavar="SUBSTRING",
                    help="restrict to vacancies whose source URL or title contains "
                         "this. Use it to submit or re-check one specific posting.")
    ap.add_argument("--company", action="append", metavar="PREFIX",
                    help="restrict to vacancies whose company name starts with "
                         "this word, e.g. --company PT. Repeatable. Case is "
                         "ignored and a trailing dot is optional, so PT matches "
                         "both 'PT Intrias' and 'PT. Diva' but not 'Pertamina'.")
    ap.add_argument("--pick", metavar="FILE",
                    help="restrict to the vacancies listed in this JSON file "
                         "(a list of {source_url, title}), matched on the same "
                         "post key the dedup uses. Sends a set that was checked "
                         "by hand exactly as it was checked.")
    ap.add_argument("--limit", type=int, default=0,
                    help="stop after N vacancies (0 = no limit)")
    ap.add_argument("--best", type=int, default=0, metavar="N",
                    help="take the N most complete vacancies rather than the "
                         "first N. Ranked on what a reader needs: real "
                         "requirements and duties first, optional fields last.")
    ap.add_argument("--delay", type=float, default=4.0,
                    help="seconds between submissions (default: 4)")
    ap.add_argument("--clean-root", default=str(DEFAULT_CLEAN_ROOT),
                    help="loker-search data/clean directory")
    ap.add_argument("--refresh-posted", action="store_true",
                    help="re-read /marketer/jobs before deciding what is new. "
                         "Done automatically for --submit; use this to make a "
                         "preview reflect vacancies entered by hand since the "
                         "last snapshot.")
    ap.add_argument("--no-refresh-posted", action="store_true",
                    help="skip that refresh even when submitting (offline use)")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    records = load_records(Path(args.clean_root), args.date, args.province)
    ref = Reference.load()
    ready, skipped = map_all(records, ref, today=_dt.date.today())

    # Vacancies entered by hand in the browser are invisible to
    # out/submitted.json, so the site's own list is the authority on what
    # already exists. Refreshed automatically before submitting, because that
    # is the moment a stale snapshot would actually cause a duplicate.
    if (args.submit or args.refresh_posted) and not args.no_refresh_posted:
        try:
            rows = refresh_posted()
            log.info("portal sudah punya %d lowongan", len(rows))
        except Exception as exc:
            if args.submit:
                raise SystemExit(
                    f"tidak bisa membaca daftar lowongan yang sudah ada ({exc}). "
                    "Batal submit supaya tidak dobel. Pakai --no-refresh-posted "
                    "kalau memang mau lanjut tanpa pengecekan itu."
                )
            log.warning("gagal refresh daftar lowongan: %s", exc)

    already = load_submitted() | load_posted()
    fresh: list[Mapped] = []
    for item in ready:
        key = post_key(item.payload["source_url"], item.title)
        if key in already:
            item.skipped.append("sudah ada di portal")
            skipped.append(item)
        else:
            fresh.append(item)
    ready = fresh

    if args.only:
        needle = args.only.lower()
        ready = [m for m in ready
                 if needle in m.payload["source_url"].lower()
                 or needle in m.title.lower()]

    # A company-name prefix, matched on a word boundary: --company PT must
    # not also take in "Pertamina". Filtered rows drop out silently, the way
    # --only's do -- they are not refusals, just outside what was asked for.
    if args.company:
        wanted = [w.strip().rstrip(".").lower() for w in args.company if w.strip()]
        pattern = re.compile(
            r"^(?:" + "|".join(re.escape(w) for w in wanted) + r")[\s.]", re.I)
        ready = [m for m in ready
                 if pattern.match(m.payload["company_name"].strip())]

    if args.pick:
        wanted_keys = load_pick(Path(args.pick))
        ready = [m for m in ready
                 if post_key(m.payload["source_url"], m.title) in wanted_keys]
        missing = len(wanted_keys) - len(ready)
        if missing:
            log.warning("--pick: %d dari %d baris tidak ketemu di data ini "
                        "(sudah terkirim, di luar --date, atau tidak lolos "
                        "syarat form)", missing, len(wanted_keys))

    # Same flyer already on the site under another title. Almost always a
    # different position from a multi-role post, which is fine -- but it is
    # also what a re-worded title looks like, so say so instead of guessing.
    by_post = posted_titles_by_post()
    for item in ready:
        code = post_key(item.payload["source_url"], "").split("|")[0]
        others = by_post.get(code)
        if others:
            item.notes.append(
                "postingan ini sudah punya " + str(len(others))
                + " lowongan di portal (" + ", ".join(others[:4])
                + "); pastikan ini posisi yang berbeda"
            )

    if args.best:
        ready.sort(key=quality_score, reverse=True)
        ready = ready[: args.best]
        log.info("kualitas terpilih: skor %d (terbaik) sampai %d (terendah)",
                 quality_score(ready[0]) if ready else 0,
                 quality_score(ready[-1]) if ready else 0)

    if args.limit:
        ready = ready[: args.limit]

    out_dir = ROOT / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    label = "+".join(args.date)
    preview_path = out_dir / f"preview-{label}.txt"
    preview_path.write_text(render_preview(ready, skipped, label), encoding="utf-8")
    preview_json = out_dir / f"preview-{label}.json"
    preview_json.write_text(
        json.dumps(preview_document(ready, skipped, label, len(records), args.submit),
                   ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8")

    print(f"total record  : {len(records)}")
    print(f"siap dikirim  : {len(ready)}")
    print(f"dilewati      : {len(skipped)}")
    print(f"preview       : {preview_path}")
    print(f"preview_json  : {preview_json}")

    if not args.submit:
        print()
        print("DRY RUN - tidak ada yang dikirim. Cek preview di atas,")
        print("lalu jalankan ulang dengan --submit untuk benar-benar mengisi form.")
        return 0

    if not ready:
        print("tidak ada yang perlu dikirim.")
        return 0

    session = login()
    ok_count = fail_count = 0
    for i, item in enumerate(ready, start=1):
        success, detail = submit_one(session, item.payload)
        if success:
            ok_count += 1
            log.info("[%d/%d] OK   %s", i, len(ready), item.title)
            record_submitted({
                "source_url": item.payload["source_url"],
                "title": item.title,
                "company_name": item.payload["company_name"],
                "submitted_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            })
        else:
            fail_count += 1
            log.error("[%d/%d] GAGAL %s -- %s", i, len(ready), item.title, detail)
        if i < len(ready):
            time.sleep(args.delay)

    print()
    print(f"berhasil: {ok_count}  gagal: {fail_count}")
    return 0 if fail_count == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
