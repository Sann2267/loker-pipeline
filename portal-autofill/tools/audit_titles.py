"""Flag job titles that will need correcting BEFORE they go live.

Submitting is cheap; correcting a live listing is not. Three bad titles
reached the site in one batch of 15 -- an email subject line, OCR of English
banner copy, and a trailing conjunction -- and each had to be fixed by hand
afterwards. This reads the same queue and says which ones look wrong while
they are still only a local file.

    .venv/bin/python tools/audit_titles.py --date 2026-08-26
    .venv/bin/python tools/audit_titles.py --date 2026-08-26 --best 20

Every check is one a correct Indonesian job title does not trigger, so a
flag is worth a few seconds of attention rather than noise. A dictionary
lookup was tried first and dropped: the only word list here is the
1,399-word OCR splitter vocabulary, which lacks "perilaku", "benang" and
"kembangkan" -- it flagged three ordinary titles for every real problem.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.existing import load_posted, post_key  # noqa: E402
from src.main import DEFAULT_CLEAN_ROOT, load_records  # noqa: E402
from src.mapping import map_all, quality_score  # noqa: E402
from src.reference import Reference  # noqa: E402

#: Four consonants in a row does not happen inside an Indonesian word.
#: "Pncfect" has "pncf"; "Perawat" and "Pramuniaga" have nothing close.
_CONSONANT_RUN_RE = re.compile(r"[bcdfghjklmnpqrstvwxyz]{4,}", re.IGNORECASE)

_VOWELS = set("aeiou")

_TOKEN_RE = re.compile(r"[A-Za-z]+")


#: Words that trip the orthographic tests but are ordinary in a job title.
#: English borrowings are vowel-poor by Indonesian standards -- "Staff" is
#: one vowel in five, which is below the floor and perfectly correct.
_ORTHOGRAPHY_EXEMPT = {
    "staff", "staf", "spg", "spb", "crew", "chef", "cook", "shift", "sales",
    "stylist", "stock", "spv", "driver", "barista", "kasir", "helper",
    "waiter", "waitress", "host", "trainer", "leader", "printer", "painter",
    "gudang", "produksi", "packing", "cleaning", "service", "security",
}


def looks_like_ocr_damage(token: str) -> bool:
    """Orthography that Indonesian does not produce.

    Deliberately NOT a dictionary lookup. The only word list this project
    has is the 1,399-word OCR splitter vocabulary, which does not contain
    "perilaku", "benang" or "kembangkan" -- checking against it flagged three
    perfectly ordinary titles for every real problem it found.
    """
    if len(token) < 5 or token.lower() in _ORTHOGRAPHY_EXEMPT:
        return False
    if _CONSONANT_RUN_RE.search(token):
        return True
    vowels = sum(1 for c in token.lower() if c in _VOWELS)
    return vowels / len(token) < 0.25


#: Banner text and application instructions that reached the employer
#: field. Every one of these is a real "company name" from this dataset.
_BAD_COMPANY_RE = re.compile(
    r"^(?:we'?re|hiring|lowongan|loker|dibutuhkan|dicari|open|urgent|join)\b"
    r"|^cv\s+(?:langsung|dalam|atau|ke|dan|anda|kamu)\b"
    r"|^(?:form|email|subject|kirim)\b",
    re.IGNORECASE,
)


def company_suspicion(company: str) -> list[str]:
    """A company name that portal would reject on sight.

    Checked alongside the title because a listing is only as submittable
    as its worst required field, and "HIRING!" or "WE'RE" as the employer
    is as fatal as a broken title.
    """
    reasons: list[str] = []
    name = (company or "").strip()
    if not name:
        return ["kosong"]
    if _BAD_COMPANY_RE.match(name):
        reasons.append("potongan banner, bukan nama usaha")
    if name.endswith("!") or name.endswith("?"):
        reasons.append("diakhiri tanda seru/tanya")
    # No orthographic check here on purpose. A brand chooses its own spelling
    # -- "Princessty", "Primaryschool", "Laddaes" are all real employers in
    # this dataset -- and nothing distinguishes an unusual brand from OCR
    # damage without knowing the brand. Flagging them buried the two names
    # that were genuinely broken.
    return reasons


def suspicion(title: str, fallback_category: bool) -> list[str]:
    """Why this title looks wrong. Empty list means it looks fine.

    Every check here is one that a correct Indonesian job title does not
    trigger, so a flag is worth a human's few seconds rather than noise.
    """
    reasons: list[str] = []
    stripped = title.strip()

    if any(ch.isdigit() for ch in stripped):
        reasons.append("mengandung angka")
    if len(stripped.split()) > 5:
        reasons.append(f"terlalu panjang ({len(stripped.split())} kata)")
    if stripped != stripped.rstrip("&,/+-"):
        reasons.append("berakhir dengan pemisah")
    if "(" in stripped or ")" in stripped:
        reasons.append("mengandung kurung")

    tokens = [t for t in _TOKEN_RE.findall(stripped) if len(t) > 2]
    damaged = [t for t in tokens if looks_like_ocr_damage(t)]
    if damaged:
        reasons.append(f"ejaan tidak wajar: {', '.join(damaged[:3])}")

    longest = max((len(t) for t in tokens), default=0)
    if longest >= 15:
        reasons.append(f"kata {longest} huruf, kemungkinan menempel")

    # Weakest signal, so it only counts on its own when nothing else is wrong:
    # the taxonomy recognising nothing in a title often means the title is not
    # a role at all.
    if fallback_category and not reasons:
        reasons.append("kategori jatuh ke Lainnya (taksonomi tidak mengenali)")
    return reasons


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", required=True, metavar="YYYY-MM-DD")
    ap.add_argument("--best", type=int, default=0,
                    help="audit only the N that would be submitted next")
    ap.add_argument("--clean-root", default=str(DEFAULT_CLEAN_ROOT))
    args = ap.parse_args()

    records = load_records(Path(args.clean_root), args.date, None)
    ready, _ = map_all(records, Reference.load(), today=_dt.date.today())

    already = load_posted()
    ready = [m for m in ready
             if post_key(m.payload["source_url"], m.title) not in already]
    ready.sort(key=quality_score, reverse=True)
    if args.best:
        ready = ready[: args.best]

    # match_method comes from the cleaning stage, not the payload.
    fallback = {post_key(r.get("sumber_url"), r.get("judul_pekerjaan")): 
                r.get("match_method") == "fallback" for r in records}
    flagged = []
    for m in ready:
        key = post_key(m.payload["source_url"], m.title)
        reasons = suspicion(m.title, fallback.get(key, False))
        reasons += ["perusahaan: " + r for r in company_suspicion(m.payload["company_name"])]
        flagged.append((m, reasons))
    bad = [(m, r) for m, r in flagged if r]

    print(f"belum terkirim : {len(ready)}")
    print(f"perlu dicek    : {len(bad)} ({100 * len(bad) / max(len(ready), 1):.0f}%)")
    print()
    for m, reasons in bad:
        print(f"  [{quality_score(m):2}] {m.title[:40]:42} | {m.payload['company_name'][:26]:28}")
        print(f"       {'; '.join(reasons)}")
    if not bad:
        print("  (tidak ada yang mencurigakan)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
