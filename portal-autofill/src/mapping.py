"""One cleaned vacancy -> one job-create payload, or a stated reason not to.

The form marks nine fields required:

    company_name  pic_name  pic_whatsapp  title  job_type
    deadline      category_id  province_id  source_url

Anything this module cannot fill correctly it refuses to submit, and says
why. A vacancy skipped here is listed for the operator to enter by hand;
a vacancy submitted with a wrong required field is a bad row in a live
database that someone has to find and undo.

Defaults for the three dropdowns the flyer usually does not state were
confirmed with the operator: Penuh Waktu, SMA/SMK, Fresh Graduate. All three
are real options on the form (verified against the authenticated page).
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field as dc_field
from typing import Any, Optional

from src.reference import Reference
from src.richtext import TEMPLATE_HEADINGS, section_lines

#: Used when the post names no contact person. Standard on Indonesian job
#: ads, and honest: it does not invent a person.
DEFAULT_PIC_NAME = "HRD"

DEFAULT_JOB_TYPE = "Penuh Waktu"
DEFAULT_EDUCATION = "SMA/SMK"
DEFAULT_EXPERIENCE = "Fresh Graduate"

REQUIRED = (
    "company_name", "pic_name", "pic_whatsapp", "title", "job_type",
    "deadline", "category_id", "province_id", "source_url",
)

_YEARS_RE = re.compile(r"(\d+)")
#: Above this many years a "pengalaman" figure is an age that leaked out of
#: the cleaner ("Pria/Wanita, min. 18 thn" -> "Min. 18 tahun"), not a
#: requirement: no Instagram flyer asks for 15 years of experience.
_MAX_PLAUSIBLE_YEARS = 12
_EDUCATION_PATTERNS = (
    ("S3", r"\bs-?3\b|doktor"),
    ("S2", r"\bs-?2\b|magister|master"),
    # "Pendidikan Profesi Apoteker", "profesi ners": a professional degree
    # sits on top of a bachelor's, and S1 is the closest bucket portal has.
    ("S1", r"\bs-?1\b|sarjana|strata\s*1|\bprofesi\b|\bapoteker\b"),
    ("D3", r"\bd-?3\b|\bd-?4\b|diploma"),
    ("SMA/SMK", r"\bsma\b|\bsmk\b|\bslta\b|\bman\b|sederajat"),
    ("SMP", r"\bsmp\b|\bmts\b|\bsltp\b"),
)
#: Whole words only. The old bare stems mislabelled real vacancies:
#: "intern" in "audit internal" made an auditor an intern, "kontrak" in
#: "kontraktor" a contract job, and "harian" in the benefit line "tunjangan
#: harian (makan & transport)" turned a UMR job with BPJS into freelance.
_JOB_TYPE_PATTERNS = (
    ("Magang", r"\bmagang\b|\bintern(?:ship)?\b"),
    ("Kontrak", r"\bkontrak\b|\bpkwt\b|\bcontract\b"),
    ("Freelance", r"\bfreelance(?:r)?\b|\b(?:kerja|tenaga|pekerja)\s+lepas\b|\b(?:pekerja|tenaga|kerja)\s+harian\b|\bharian\s+lepas\b|\bdaily\s+worker\b"),
    ("Penuh Waktu", r"penuh\s*waktu|full\s*time|fulltime|\btetap\b"),
)


@dataclass
class Mapped:
    """A payload ready to post, or a refusal with its reasons."""

    post_url: str
    title: str
    payload: dict[str, str] = dc_field(default_factory=dict)
    skipped: list[str] = dc_field(default_factory=list)
    notes: list[str] = dc_field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.skipped


#: A legal-entity prefix on its own is not a company name. The upstream
#: extractor sometimes returns just "CV" or "PT" when the flyer sets the
#: prefix and the name in different type sizes and OCR splits them.
_ENTITY_ONLY = {"pt", "cv", "ud", "pd", "rs", "yayasan", "koperasi", "pt.", "cv.", "ud."}


def _squash_name(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _looks_like_the_company(title: str, company: str) -> bool:
    """Is this "job title" really the employer's name again?

    Compared with separators and the legal prefix stripped, because that is
    how the two differ when it happens: "Bina Arthy" against "PT Bina Artha
    Ventura". A real title shares no such run with the company name.
    """
    a = _squash_name(title)
    b = _squash_name(re.sub(r"^\s*(pt|cv|ud|pd)\b\.?\s*", "", company, flags=re.IGNORECASE))
    if len(a) < 6 or len(b) < 6:
        return False
    return a in b or b in a or a[:8] == b[:8]


def _valid_company(name: str) -> bool:
    if len(name) < 3:
        return False
    return name.strip().rstrip(".").lower() not in _ENTITY_ONLY


def _first_line(value: str | None) -> str:
    return (value or "").strip().splitlines()[0].strip() if value else ""


def _to_iso_date(value: str | None) -> Optional[str]:
    """``DD-MM-YYYY`` (what the cleaner emits) -> ``YYYY-MM-DD`` (what an
    ``input type=date`` submits)."""
    if not value:
        return None
    for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return _dt.datetime.strptime(value.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _split_domisili(value: str | None) -> tuple[Optional[str], Optional[str]]:
    """``"Bandar Lampung, Lampung"`` -> ``("Lampung", "Bandar Lampung")``."""
    if not value:
        return None, None
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if len(parts) >= 2:
        return parts[-1], parts[0]
    return parts[0], None


def _match_education(*texts: str | None) -> Optional[str]:
    blob = " ".join(t for t in texts if t).lower()
    for label, pattern in _EDUCATION_PATTERNS:
        if re.search(pattern, blob, re.IGNORECASE):
            return label
    return None


def _match_job_type(*texts: str | None) -> Optional[str]:
    blob = " ".join(t for t in texts if t).lower()
    for label, pattern in _JOB_TYPE_PATTERNS:
        if re.search(pattern, blob, re.IGNORECASE):
            return label
    return None


#: Pay as it is actually written on a flyer. Ordered longest-first so
#: "1.800.000" is read before the bare "1" in it.
_SALARY_PATTERNS = (
    # 1.800.000 / 1,800,000 / Rp1.800.000
    (re.compile(r"(?:rp\.?\s*)?(\d{1,3}(?:[.,]\d{3}){2,})", re.IGNORECASE), "grouped"),
    # 5-15 juta / 3 - 4,5 jt: the unit is written once, after the range, so
    # the bare "5" before the dash never matched and the TOP of the range
    # became the minimum. The low end is the answer salary_min asks for.
    (re.compile(r"(?:rp\.?\s*)?(\d+(?:[.,]\d+)?)\s*[-–]\s*\d+(?:[.,]\d+)?\s*(?:juta|jt)\b", re.IGNORECASE), "juta"),
    # 3 juta / 3,5jt / 2.5 jt
    (re.compile(r"(?:rp\.?\s*)?(\d+(?:[.,]\d+)?)\s*(?:juta|jt)\b", re.IGNORECASE), "juta"),
    # 800 ribu / 800rb / 500k
    (re.compile(r"(?:rp\.?\s*)?(\d+(?:[.,]\d+)?)\s*(?:ribu|rb|k)\b", re.IGNORECASE), "ribu"),
)

#: Below this a "salary" is a typo, a shift time or a house number rather than
#: a monthly wage. Indonesia's lowest provincial minimum wage is ~1.7M.
_MIN_PLAUSIBLE_SALARY = 500_000
_MAX_PLAUSIBLE_SALARY = 100_000_000


def extract_salary_min(*texts: str | None) -> Optional[str]:
    """The lowest monthly figure the post states, as plain digits.

    The form's salary_min is a free-text box but the value is a number, so
    anything that cannot be read as one ("UMR", "nego", "sesuai pengalaman")
    is deliberately left blank rather than pasted in as words. Where a range
    is given the bottom of it is the answer, which is what salary_MIN asks for.
    """
    found: list[int] = []
    for text in texts:
        if not text:
            continue
        for pattern, kind in _SALARY_PATTERNS:
            for raw in pattern.findall(text):
                digits = raw.replace(".", "").replace(",", ".")
                try:
                    value = float(digits)
                except ValueError:
                    continue
                if kind == "juta":
                    value *= 1_000_000
                elif kind == "ribu":
                    value *= 1_000
                amount = int(value)
                if _MIN_PLAUSIBLE_SALARY <= amount <= _MAX_PLAUSIBLE_SALARY:
                    found.append(amount)
    return str(min(found)) if found else None


def _match_experience(pengalaman: str | None) -> Optional[str]:
    """The cleaner emits free text ("Min. 2 tahun"); the form wants a bucket."""
    if not pengalaman:
        return None
    text = pengalaman.lower()
    if "fresh" in text or "tanpa pengalaman" in text or "lulusan baru" in text:
        return "Fresh Graduate"
    numbers = [int(n) for n in _YEARS_RE.findall(text) if int(n) <= _MAX_PLAUSIBLE_YEARS]
    if numbers:
        years = max(numbers)
        if years < 1:
            return "Kurang dari 1 Tahun"
        if years <= 3:
            return "1-3 Tahun"
        if years <= 5:
            return "3-5 Tahun"
        return "Lebih dari 5 Tahun"
    if "berpengalaman" in text:
        return "1-3 Tahun"
    return None


def map_record(record: dict, ref: Reference, *, today: _dt.date | None = None) -> Mapped:
    """Build the payload for one row of a cleaning-stage ``debug.json``."""
    today = today or _dt.date.today()
    title = (record.get("judul_pekerjaan") or "").strip()
    result = Mapped(post_url=record.get("sumber_url") or "", title=title or "(tanpa judul)")

    # -- the operator's two hard exclusions ---------------------------------
    phone = (record.get("no_telepon") or "").strip()
    if not phone:
        result.skipped.append("tidak ada nomor telepon")
    # ``record["expired"]`` was computed by loker-search on the day it
    # scraped, so a deadline that has passed SINCE then still reads as live.
    # On the 2026-08-31 run that let a 2026-08-26 deadline through. Compared
    # against today instead, with the stored flag kept as the fallback for a
    # row whose deadline never parsed.
    deadline_iso = _to_iso_date(record.get("deadline"))
    expired = bool(record.get("expired"))
    if deadline_iso:
        expired = _dt.date.fromisoformat(deadline_iso) < today
    if expired:
        result.skipped.append(f"deadline sudah lewat ({record.get('deadline')})")

    # -- required, and not always present -----------------------------------
    company = _first_line(record.get("perusahaan"))
    if not company:
        result.skipped.append("nama perusahaan tidak terdeteksi")
    elif not _valid_company(company):
        result.skipped.append(f"nama perusahaan tidak lengkap ({company!r})")
    elif company.lstrip().startswith("("):
        # "(Nail Salon)", "(FULL LAPANGAN)" -- a parenthetical caught off the
        # flyer, never how a business writes its own name.
        result.skipped.append(f"nama perusahaan hanya keterangan ({company!r})")
    elif title and company.strip().lower() == title.strip().lower():
        # "Toko Sembako" as both the job and the employer means the extractor
        # found one generic phrase and used it twice.
        result.skipped.append("nama perusahaan sama persis dengan judul lowongan")
    if not title or title == "-":
        result.skipped.append("judul pekerjaan tidak terdeteksi")
    elif title.count(")") != title.count("("):
        # "Otomotif/Administrasi/Manajemen)" -- the tail of a bracketed list
        # the extractor cut in half, not a role.
        result.skipped.append(f"judul terpotong dari daftar ({title!r})")
    elif company and _looks_like_the_company(title, company):
        # "Bina Arthy" as the job at "PT Bina Artha Ventura": the employer's
        # name found its way into the title slot.
        result.skipped.append("judul lowongan sebenarnya nama perusahaan")

    source_url = (record.get("sumber_url") or "").strip()
    if not source_url:
        result.skipped.append("sumber_url kosong")

    deadline = _to_iso_date(record.get("deadline"))
    if not deadline:
        result.skipped.append(f"deadline tidak terbaca ({record.get('deadline')!r})")

    province_name, city_name = _split_domisili(record.get("domisili"))
    province_id = ref.province_id(province_name)
    if not province_id:
        result.skipped.append(
            f"provinsi tidak ada di portal ({province_name!r})" if province_name
            else "domisili tidak terdeteksi"
        )

    category_id = ref.category_id(record.get("kategori"))
    if not category_id:
        result.skipped.append(f"kategori tidak dikenal ({record.get('kategori')!r})")

    if result.skipped:
        return result

    # -- optional, best effort ----------------------------------------------
    subcategory_id = ref.subcategory_id(category_id, record.get("subkategori"))
    regency_id = ref.regency_id(province_id, city_name)

    description = record.get("deskripsi") or ""
    requirements = record.get("persyaratan") or []
    if isinstance(requirements, list):
        requirements = chr(10).join(requirements)

    pic_name = _first_line(record.get("pic_name")) or DEFAULT_PIC_NAME
    if pic_name == DEFAULT_PIC_NAME:
        result.notes.append("nama PIC tidak disebut, pakai " + DEFAULT_PIC_NAME)

    # loker-search's LLM extractor (2026-09-07) writes these as structured
    # values; when present they are the flyer's own statement and beat the
    # pattern guesses below. The regex path leaves them null.
    structured_type = record.get("tipe_pekerjaan")
    if structured_type in ref.job_types:
        job_type = structured_type
    else:
        job_type = _match_job_type(description, requirements) or DEFAULT_JOB_TYPE
        if job_type not in ref.job_types:
            job_type = DEFAULT_JOB_TYPE

    structured_education = record.get("pendidikan")
    if structured_education in ref.educations:
        education = structured_education
    else:
        education = _match_education(requirements) or DEFAULT_EDUCATION
        if education not in ref.educations:
            education = DEFAULT_EDUCATION

    experience = _match_experience(record.get("pengalaman")) or DEFAULT_EXPERIENCE
    if experience not in ref.experiences:
        experience = DEFAULT_EXPERIENCE

    structured_salary = record.get("gaji_min")
    salary_min = (str(int(structured_salary)) if isinstance(structured_salary, (int, float)) and structured_salary > 0
                  else extract_salary_min(record.get("deskripsi"), *(record.get("benefit") or [])) or "")

    if not subcategory_id:
        result.notes.append(f"subkategori {record.get('subkategori')!r} tidak dipetakan")
    if city_name and not regency_id:
        result.notes.append(f"kota {city_name!r} tidak dipetakan")

    payload = {
        "company_name": company,
        "company_email": (record.get("email") or "").strip(),
        "company_instagram": (record.get("account_username") or "").strip(),
        "company_website": "",
        "pic_name": pic_name,
        "pic_whatsapp": phone,
        "title": title,
        "job_type": job_type,
        "experience": experience,
        "min_education": education,
        "deadline": deadline,
        "salary_min": salary_min,
        "category_id": category_id,
        "subcategory_id": subcategory_id or "",
        "province_id": province_id,
        "regency_id": regency_id or "",
        "description": description,
        "requirements": requirements,
        "source_url": source_url,
    }

    missing = [f for f in REQUIRED if not payload.get(f)]
    if missing:
        result.skipped.append("field wajib kosong: " + ", ".join(missing))
        return result

    result.payload = payload
    return result


#: What "good" means for a listing, and what each part is worth. Weighted by
#: what a person reading the posting actually needs: a vacancy with real
#: requirements and duties is useful even without an email, while one that is
#: only a job title and a phone number is thin however many optional fields
#: happen to be filled.
_QUALITY_WEIGHTS = (
    ("requirements", 4, lambda p: bool(p["requirements"].strip())),
    ("duties", 3, lambda p: _has_duties(p["description"])),
    ("real_company", 3, lambda p: len(p["company_name"].split()) >= 2),
    ("benefit", 2, lambda p: _has_section(p["description"], "Benefit")),
    ("specific_category", 2, lambda p: p["category_id"] != "22"),
    ("subcategory", 1, lambda p: bool(p["subcategory_id"])),
    ("regency", 1, lambda p: bool(p["regency_id"])),
    ("named_pic", 1, lambda p: p["pic_name"] != DEFAULT_PIC_NAME),
    ("email", 1, lambda p: bool(p["company_email"].strip())),
    ("salary", 1, lambda p: bool(p["salary_min"].strip())),
)

#: This module used to carry its own byte-identical copy of
#: ``TEMPLATE_HEADINGS`` and ``section_lines``. Two copies of the list that
#: defines where a section ENDS is a trap: adding a heading to one of them
#: leaves the other treating that heading as ordinary text, so the new
#: section's items are silently counted as part of the section above it.
#: Imported from richtext.py instead -- one definition, one place to change.


def _has_section(description: str, heading: str) -> bool:
    return bool(section_lines(description, heading))


def _has_duties(description: str) -> bool:
    return bool(section_lines(description, "Deskripsi Pekerjaan / Tugas Utama"))


def quality_score(mapped: Mapped) -> int:
    """How complete this listing is, 0-19. Higher is better."""
    if not mapped.ok:
        return -1
    return sum(weight for _name, weight, test in _QUALITY_WEIGHTS if test(mapped.payload))


def quality_breakdown(mapped: Mapped) -> list[str]:
    """Which parts a listing has, for explaining a ranking."""
    return [name for name, _w, test in _QUALITY_WEIGHTS if test(mapped.payload)]


#: Where the "Tugas Utama" items live inside the description template.
_DUTIES_HEADING = "Deskripsi Pekerjaan / Tugas Utama"


def _duties_key(payload: dict) -> str:
    """The duties block, normalised, for comparing two roles from one post."""
    items = section_lines(payload.get("description") or "", _DUTIES_HEADING)
    return " | ".join(re.sub(r"[^a-z0-9]+", " ", i.lower()).strip() for i in items)


def _drop_shared_duties(ready: list[Mapped], skipped: list[Mapped]) -> None:
    """Refuse roles from one post that all carry the SAME duties block.

    A flyer advertising several roles often has one OCR'd duties block, and
    both extractors then hand every role the same one -- which is how
    "Barista" went out with a security guard's patrol duties (2026-09-07),
    and how an "Engineering" post carried an HR manager's. Identical duties
    under two different titles cannot both be right, and a listing with the
    wrong duties is worse than one with none, so those rows are held back for
    a human instead of published. A role whose duties are its own is
    untouched, which is the normal multi-role case.
    """
    by_post: dict[str, dict[str, list[Mapped]]] = {}
    for item in ready:
        if not item.post_url:
            continue
        key = _duties_key(item.payload)
        if key:
            by_post.setdefault(item.post_url, {}).setdefault(key, []).append(item)

    shared = {id(m) for groups in by_post.values() for rows in groups.values() if len(rows) > 1 for m in rows}
    if not shared:
        return
    kept = []
    for item in ready:
        if id(item) in shared:
            item.skipped.append(
                "tugas identik dengan posisi lain di post yang sama — kemungkinan tugas milik posisi lain"
            )
            skipped.append(item)
        else:
            kept.append(item)
    ready[:] = kept


def map_all(records: list[dict], ref: Reference,
            today: _dt.date | None = None) -> tuple[list[Mapped], list[Mapped]]:
    """``(ready, skipped)``, deduplicated on source URL + title.

    The same vacancy can appear in both clean.txt and review.txt inputs, and
    a repost can carry the same URL twice; posting either twice would create
    duplicate listings that the operator then has to delete by hand.
    """
    ready: list[Mapped] = []
    skipped: list[Mapped] = []
    seen: set[tuple[str, str]] = set()

    for record in records:
        mapped = map_record(record, ref, today=today)
        key = (mapped.post_url, mapped.title.lower())
        if mapped.ok:
            if key in seen:
                mapped.skipped.append("duplikat dalam batch ini")
                skipped.append(mapped)
                continue
            seen.add(key)
            ready.append(mapped)
        else:
            skipped.append(mapped)
    _drop_shared_duties(ready, skipped)
    return ready, skipped
