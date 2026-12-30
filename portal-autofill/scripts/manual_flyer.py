#!/usr/bin/env python3
"""portal's side of a flyer sent to the bot by hand (autopilot/flyer.py).

    python scripts/manual_flyer.py dedup   <clean-root> <job>            # JSON verdict per position
    python scripts/manual_flyer.py publish <clean-root> <job> [--force]  # dedup again, submit, skip WA
    python scripts/manual_flyer.py edit    <clean-root> <job> <index> <uuid>

<clean-root>/<job>/*/debug.json is the draft, as loker-search writes it.

Duplicates are checked strictly, against the WHOLE marketer list read fresh
(every status, every source, not only Instagram links) plus out/submitted.json:
a position is a duplicate when its post key matches, or when both its company
and its title match after normalising ("PT. Maju Jaya" = "Maju Jaya", "Staff
Admin" = "Admin"). Publishing refuses duplicates unless --force, and refuses
everything when the list cannot be read. What is published is added to
out/wa-skip.json: the employer asked for it, so no "may we post this?" message.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import difflib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.existing import post_key  # noqa: E402

SKIP_PATH = ROOT / "out" / "wa-skip.json"
SUBMITTED_PATH = ROOT / "out" / "submitted.json"

_LEGAL = {"pt", "cv", "tbk", "persero", "ud", "pd", "fa", "perum", "perseroan", "terbatas", "koperasi", "yayasan"}
_GENERIC = {"group", "grup", "indonesia", "jaya", "abadi", "sejahtera", "mandiri", "makmur", "official", "store",
            "toko", "cafe", "resto", "shop", "official", "the", "dan", "and"}
_TITLE_NOISE = {"staff", "staf", "lowongan", "loker", "dibutuhkan", "hiring", "karyawan", "pegawai", "tenaga",
                "bagian", "posisi", "crew", "kru"}


def _tokens(text: str | None, drop: set[str]) -> list[str]:
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    kept = [w for w in words if w not in drop]
    return kept or words          # "PT" alone stays "pt" rather than nothing


def same_company(a: str | None, b: str | None) -> bool:
    ta, tb = _tokens(a, _LEGAL), _tokens(b, _LEGAL)
    if not ta or not tb:
        return False
    ja, jb = " ".join(ta), " ".join(tb)
    if ja == jb or difflib.SequenceMatcher(None, ja, jb).ratio() >= 0.88:
        return True
    small, big = (set(ta), set(tb)) if len(ta) <= len(tb) else (set(tb), set(ta))
    meaningful = small - _GENERIC
    return small <= big and len("".join(meaningful)) >= 5     # "Indomaret" in "Indomarco Prismatama (Indomaret)"


def same_title(a: str | None, b: str | None) -> bool:
    ta, tb = _tokens(a, _TITLE_NOISE), _tokens(b, _TITLE_NOISE)
    if not ta or not tb:
        return False
    ja, jb = " ".join(ta), " ".join(tb)
    if ja == jb or difflib.SequenceMatcher(None, ja, jb).ratio() >= 0.85:
        return True
    return set(ta) <= set(tb) or set(tb) <= set(ta)          # "Admin" vs "Admin Gudang": ask, don't guess


def verdict(record: dict, rows: list[dict]) -> dict:
    """``rows``: {title, company, source_url, status?, uuid?}. ``dup`` = the same listing already exists."""
    title, company = record.get("judul_pekerjaan"), record.get("perusahaan")
    key = post_key(record.get("sumber_url"), title) if record.get("sumber_url") else None
    dups, same_co = [], []
    for row in rows:
        hit = {k: row.get(k) for k in ("title", "company", "status", "uuid", "source_url")}
        if key and post_key(row.get("source_url"), row.get("title")) == key:
            dups.append({**hit, "why": "link sumber dan judul sama"})
        elif same_company(company, row.get("company")):
            if same_title(title, row.get("title")):
                dups.append({**hit, "why": "perusahaan dan judul sama"})
            else:
                same_co.append(hit)
    return {"index": record.get("position_index"), "title": title, "company": company,
            "dup": dups[:5], "same_company": same_co[:8]}


def load_draft(root: Path, job: str) -> list[dict]:
    records: list[dict] = []
    for debug in sorted((root / job).glob("*/debug.json")):
        records += json.loads(debug.read_text(encoding="utf-8")).get("records", [])
    if not records:
        raise SystemExit(f"tidak ada draft di {root / job}")
    return records


def site_rows() -> list[dict]:
    """The marketer list read now, plus what this tool submitted. Raises when portal cannot be read."""
    from src.reclean import fetch_rows
    from src.session import login
    rows = [{**r} for r in fetch_rows(login())]
    try:
        for s in json.loads(SUBMITTED_PATH.read_text(encoding="utf-8")):
            rows.append({"title": s.get("title"), "company": s.get("company_name"),
                         "source_url": s.get("source_url"), "status": "submitted.json"})
    except (OSError, ValueError):
        pass
    return rows


def cmd_dedup(root: Path, job: str) -> int:
    records = load_draft(root, job)
    try:
        rows = site_rows()
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, "rows": len(rows), "positions": [verdict(r, rows) for r in records]},
                     ensure_ascii=False))
    return 0


def cmd_publish(root: Path, job: str, force: bool) -> int:
    from src import main as submit
    records = load_draft(root, job)
    try:
        rows = site_rows()
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"daftar portal tidak terbaca ({exc}); publish dibatalkan"}))
        return 1
    allowed, refused = [], []
    for r in records:
        v = verdict(r, rows)
        (refused if v["dup"] and not force else allowed).append(r)
    before = {post_key(s.get("source_url"), s.get("title")) for s in _json(SUBMITTED_PATH, [])}
    if allowed:
        pick = ROOT / "out" / f"pick-manual-{job}.json"
        pick.write_text(json.dumps([{"source_url": r.get("sumber_url"), "title": r.get("judul_pekerjaan")}
                                    for r in allowed], ensure_ascii=False), encoding="utf-8")
        submit.main(["--clean-root", str(root), "--date", job, "--submit", "--pick", str(pick)])
    new = [s for s in _json(SUBMITTED_PATH, []) if post_key(s.get("source_url"), s.get("title")) not in before]
    if new:
        skip = _json(SKIP_PATH, [])
        today = _dt.date.today().isoformat()
        skip += [{"source_url": s["source_url"], "title": s["title"],
                  "reason": f"flyer manual dari bot ({job}): pemberi kerja yang minta", "added": today}
                 for s in new]
        SKIP_PATH.write_text(json.dumps(skip, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    uuids = {}
    if new:
        from src.reclean import fetch_rows
        from src.session import login
        keys = {post_key(s["source_url"], s["title"]): s["title"] for s in new}
        for row in fetch_rows(login()):
            k = post_key(row.get("source_url"), row.get("title"))
            if k in keys:
                uuids[keys[k]] = row.get("uuid")
    print(json.dumps({"ok": True, "published": [s["title"] for s in new], "uuids": uuids,
                      "refused_dup": [r.get("judul_pekerjaan") for r in refused],
                      "failed": [r.get("judul_pekerjaan") for r in allowed
                                 if post_key(r.get("sumber_url"), r.get("judul_pekerjaan"))
                                 not in {post_key(s["source_url"], s["title"]) for s in new}]},
                     ensure_ascii=False))
    return 0


def cmd_edit(root: Path, job: str, index: int, uuid: str) -> int:
    """Rewrite one published listing from the (edited) draft; verified by reading it back."""
    from src.mapping import map_all
    from src.reclean import EDIT_URL, parse_edit_form, post_edit
    from src.reference import Reference
    from src.richtext import build_description_html, build_requirements_html
    from src.session import login
    record = next((r for r in load_draft(root, job) if r.get("position_index") == index), None)
    if record is None:
        print(json.dumps({"ok": False, "error": f"posisi {index} tidak ada"}))
        return 1
    ready, skipped = map_all([record], Reference.load(), today=_dt.date.today())
    if not ready:
        print(json.dumps({"ok": False, "error": "; ".join(skipped[0].skipped if skipped else ["tidak terpetakan"])},
                         ensure_ascii=False))
        return 1
    payload = ready[0].payload
    session = login()
    form = parse_edit_form(session.get(EDIT_URL + uuid, timeout=45).text)
    if not form:
        print(json.dumps({"ok": False, "error": "form edit tidak terbaca"}))
        return 1
    for k, v in payload.items():
        if k in form and k not in ("description", "requirements"):
            form[k] = v
    ok, detail = post_edit(session, uuid, form, build_description_html(payload["description"], payload["title"]),
                           build_requirements_html(payload["requirements"]))
    print(json.dumps({"ok": ok, "detail": detail}, ensure_ascii=False))
    return 0 if ok else 1


def _json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("dedup", "publish", "edit"):
        p = sub.add_parser(name)
        p.add_argument("root")
        p.add_argument("job")
        if name == "publish":
            p.add_argument("--force", action="store_true", help="also the positions found on portal already")
        if name == "edit":
            p.add_argument("index", type=int)
            p.add_argument("uuid")
    a = ap.parse_args(argv)
    root = Path(a.root)
    if a.cmd == "dedup":
        return cmd_dedup(root, a.job)
    if a.cmd == "publish":
        return cmd_publish(root, a.job, a.force)
    return cmd_edit(root, a.job, a.index, a.uuid)


if __name__ == "__main__":
    raise SystemExit(main())
