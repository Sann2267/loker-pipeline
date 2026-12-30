#!/usr/bin/env python3
"""
Re-clean the text of vacancies already entered on portal.example.

    python -m src.reclean --since 2026-08-22                 # preview: out/reclean/preview-<ts>.txt
    python -m src.reclean --since 2026-08-22 --apply         # rewrite them on the site
    python -m src.reclean --uuid <uuid> --apply              # just one
    python -m src.reclean --restore out/reclean/applied-<ts>.json   # put the old text back

Why. The listings entered before 2026-09-07 were built from the old OCR
(glued words) by the regex extractors, and it shows on the site: a benefit
line reading "SCAN", "SUBJEK: NAMADSEPENEMPATAN" under Benefit, "Lamar
Sekarang" as a requirement, a wrapped line split into two bullets
("Memiliki Pengalaman di Bidang Sales" / "(Lebih Diutamakan)"), the fee
under Lokasi, and -- worst -- a second role's duties and requirements pasted
into the first role's listing when one post advertised two jobs.

What this does. For every vacancy in the marketer's list that matches
``--status`` (default: Menunggu Review) and was entered on or after
``--since``, the edit form is fetched, the Deskripsi sections and the
Persyaratan list are read back out of the editor's markup, and a model is
asked to return the same sections cleaned: fragments merged, numbering and
headings and calls-to-action removed, items that belong to another role
dropped, spelling and spacing repaired, nothing added. The original
Instagram post (caption + OCR text from loker-search's database) is given
as context so a truncated item can be completed from the source rather
than guessed. Every returned item is then checked against the source and
the current text -- an item whose words are not there is dropped -- and
the Contact Person section is never sent to the model at all: it is kept
verbatim. The other form fields (title, company, category, deadline, ...)
are posted back unchanged.

Subcategory and city. The edit form's category and province come back
pre-selected, but the dependent subcategory and regency dropdowns are
loaded by the page's JavaScript and arrive EMPTY in the HTML
(``data-selected=""``), so posting the form back as read wipes both on the
site -- which is exactly what the first run on 2026-09-07 did to 165
listings (the list's city column turned into the province). Every save now
re-resolves them: the regency from the city named in the marketer list
(read at the start of the run, before anything is edited, and saved to
``out/reclean/list-<ts>.json``; ``--snapshot`` points at an older one), the
subcategory from the title through loker-search's taxonomy dictionary,
restricted to the category the listing already has. ``--meta-only`` does
just that, without the model, to repair listings saved before this fix.

Nothing is written without ``--apply``. With it, the old text of every
changed listing is saved to ``out/reclean/applied-<ts>.json`` first, and
``--restore`` posts it back.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import html
import json
import logging
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.llm_client import DEFAULT_MODELS, GroqClient, LLMUnavailable, load_api_key  # noqa: E402
from src.reference import Reference  # noqa: E402
from src.richtext import TEMPLATE_HEADINGS, _ul  # noqa: E402
from src.session import BASE, extract_csrf, login  # noqa: E402

log = logging.getLogger("reclean")

JOBS_URL = f"{BASE}/marketer/jobs"
EDIT_URL = f"{BASE}/marketer/job-edit?uuid="
OUT_DIR = ROOT / "out" / "reclean"
DEFAULT_DB = ROOT.parent / "loker-search" / "data" / "database" / "instagram_jobs.db"
LOKER_SEARCH_CONFIG = ROOT.parent / "loker-search" / "config"

SECTIONS = ("Benefit", "Deskripsi Pekerjaan / Tugas Utama", "Berkas", "Lokasi / Penempatan",
            "Informasi Tambahan", "Contact Person")
KEYS = {"Benefit": "benefit", "Deskripsi Pekerjaan / Tugas Utama": "tugas", "Berkas": "berkas",
        "Lokasi / Penempatan": "lokasi", "Informasi Tambahan": "informasi_tambahan"}
LIMITS = {"benefit": 12, "tugas": 15, "berkas": 8, "lokasi": 5, "informasi_tambahan": 8, "persyaratan": 20}

_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "mei": 5, "may": 5, "jun": 6, "jul": 7, "agu": 8, "aug": 8,
           "sep": 9, "okt": 10, "oct": 10, "nov": 11, "des": 12, "dec": 12}
_SHORTCODE_RE = re.compile(r"/(?:p|reel|tv)/([A-Za-z0-9_-]+)")
_WORD_RE = re.compile(r"[a-z0-9]{3,}")


# ---------------------------------------------------------------------------
# The marketer's list, with status and date
# ---------------------------------------------------------------------------

def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def parse_rows_full(page_html: str) -> list[dict]:
    """Every listed vacancy with id, uuid, title, company, date, status, source."""
    rows: list[dict] = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page_html, re.S | re.I):
        ev = re.search(r"openEvModal\((\d+),\s*&quot;(.*?)&quot;,\s*&quot;([0-9a-f-]{36})&quot;\)", row)
        edit = re.search(r"job-edit\?uuid=([0-9a-f-]{36})", row)
        if not (ev or edit):
            continue
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        lowongan = cells[1] if len(cells) > 1 else ""
        divs = [d for d in (_text(x) for x in re.findall(r"<div[^>]*>(.*?)</div>", lowongan, re.S)) if d]
        date = re.search(r"(\d{1,2}) (\w{3}) (\d{4})", lowongan)
        iso = None
        if date:
            d, m, y = date.groups()
            month = _MONTHS.get(m.lower())
            if month:
                iso = f"{y}-{month:02d}-{int(d):02d}"
        src = re.search(r'href="(https?://[^"]*(?:instagram\.com|facebook\.com)[^"]*)"', lowongan)
        status = re.search(r'<span style="background[^"]*">([^<]+)</span>', cells[3] if len(cells) > 3 else "")
        rows.append({
            "id": int(ev.group(1)) if ev else None,
            "uuid": ev.group(3) if ev else edit.group(1),
            "title": html.unescape(ev.group(2)) if ev else (divs[0] if divs else ""),
            "company": divs[1] if len(divs) > 1 else "",
            "location": divs[2] if len(divs) > 2 else "",
            "date": iso,
            "status": _text(status.group(1)) if status else None,
            "source_url": html.unescape(src.group(1)) if src else None,
        })
    return rows


def _last_page(page_html: str) -> int:
    pages = [int(p) for p in re.findall(r"[?&]page=(\d+)", page_html)]
    return max(pages) if pages else 1


def fetch_rows(session: Any, timeout: float = 30.0) -> list[dict]:
    first = session.get(JOBS_URL, timeout=timeout)
    if first.status_code != 200 or "/marketer/login" in str(first.url):
        raise RuntimeError(f"cannot read {JOBS_URL} (HTTP {first.status_code})")
    rows = parse_rows_full(first.text)
    for page in range(2, _last_page(first.text) + 1):
        response = session.get(f"{JOBS_URL}?page={page}", timeout=timeout)
        if response.status_code != 200:
            break
        rows.extend(parse_rows_full(response.text))
    return rows


# ---------------------------------------------------------------------------
# The edit form
# ---------------------------------------------------------------------------

def parse_edit_form(page: str) -> dict[str, str]:
    """Every field of the job-edit form with its current value (selects: the selected option)."""
    fields: dict[str, str] = {}
    for m in re.finditer(r"<input\b([^>]*)>", page):
        attrs = m.group(1)
        name = re.search(r'name="([^"]*)"', attrs)
        typ = re.search(r'type="([^"]*)"', attrs)
        if not name or (typ and typ.group(1) in ("file", "submit", "button")):
            continue
        value = re.search(r'value="([^"]*)"', attrs)
        fields[name.group(1)] = html.unescape(value.group(1)) if value else ""
    for m in re.finditer(r"<select\b([^>]*)>(.*?)</select>", page, re.S):
        name = re.search(r'name="([^"]*)"', m.group(1))
        if not name:
            continue
        selected = re.search(r"<option\b([^>]*\bselected\b[^>]*)>", m.group(2))
        value = re.search(r'value="([^"]*)"', selected.group(1)) if selected else None
        fields[name.group(1)] = html.unescape(value.group(1)) if value else ""
    for m in re.finditer(r"<textarea\b([^>]*)>(.*?)</textarea>", page, re.S):
        name = re.search(r'name="([^"]*)"', m.group(1))
        if name:
            fields[name.group(1)] = html.unescape(m.group(2))
    return fields


def parse_description(desc_html: str) -> tuple[str, dict[str, list[str]]]:
    """The title line and the items under each template heading."""
    title = ""
    sections: dict[str, list[str]] = {h: [] for h in SECTIONS}
    for block in desc_html.split("<br>"):
        head = _text(re.sub(r"<ul>.*", "", block, flags=re.S)).strip(" :")
        items = [_text(li) for li in re.findall(r"<li>(.*?)</li>", block, re.S)]
        items = [i for i in items if i and i != "-"]
        if head.upper() == "WE ARE HIRING!":
            title = items[0] if items else ""
        elif head in sections:
            sections[head].extend(items)
        elif items:
            # Unknown heading: keep the items with the closest section so
            # nothing the operator typed is silently lost.
            sections["Informasi Tambahan"].extend(items)
    return title, sections


def parse_requirements(req_html: str) -> list[str]:
    items = [_text(li) for li in re.findall(r"<li>(.*?)</li>", req_html, re.S)]
    if not items and req_html.strip():
        items = [_text(req_html)]
    return [i for i in items if i and i != "-"]


def build_description(title: str, sections: dict[str, list[str]]) -> str:
    blocks = ["<b>WE ARE HIRING!</b>" + _ul([title])]
    for heading in TEMPLATE_HEADINGS[1:]:
        items = sections.get(heading) or []
        if items:
            blocks.append(html.escape(heading) + _ul(items))
    return "<br>".join(blocks)


# ---------------------------------------------------------------------------
# Source post
# ---------------------------------------------------------------------------

def source_post(db_path: Path, source_url: str | None) -> Optional[dict]:
    if not source_url or not db_path.is_file():
        return None
    match = _SHORTCODE_RE.search(html.unescape(source_url))
    if not match:
        return None
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT caption, image_ocr_text FROM job_posts WHERE post_url LIKE ? LIMIT 1",
            (f"%/{match.group(1)}/%",),
        ).fetchone()
    finally:
        con.close()
    if not row:
        return None
    return {"caption": row[0] or "", "ocr": row[1] or ""}


# ---------------------------------------------------------------------------
# Subcategory and regency: re-resolved on every save
# ---------------------------------------------------------------------------

def _alpha(text: str | None) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split())


class Taxonomy:
    """Title -> (category name, subcategory name) from loker-search's
    config/categories.json + category_keywords.json: exact name, then the
    longest keyword phrase, then a fuzzy match. Same rules as loker-search's
    TaxonomyMatcher, re-implemented here because both projects have a
    top-level ``src`` package and cannot import each other."""

    def __init__(self, categories: dict, keywords: dict):
        self.parent: dict[str, str] = {}
        for cat in categories.get("categories", []):
            for sub in cat.get("subcategories", []):
                self.parent[sub] = cat["name"]
        self.exact = {_alpha(sub): sub for sub in self.parent}
        pairs = []
        for sub, terms in (keywords.get("subcategories") or {}).items():
            for term in terms:
                if _alpha(term):
                    pairs.append((_alpha(term), sub))
        self.keywords = sorted(pairs, key=lambda p: -len(p[0]))
        self.min_fuzzy = float(keywords.get("min_fuzzy_score", 0.86))

    @classmethod
    def load(cls, config_dir: Path = LOKER_SEARCH_CONFIG) -> Optional["Taxonomy"]:
        try:
            categories = json.loads((config_dir / "categories.json").read_text(encoding="utf-8"))
            keywords = json.loads((config_dir / "category_keywords.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return cls(categories, keywords)

    def match(self, title: str | None) -> Optional[tuple[str, str]]:
        import difflib

        norm = _alpha(title)
        if not norm:
            return None
        if norm in self.exact:
            sub = self.exact[norm]
            return self.parent[sub], sub
        for term, sub in self.keywords:
            if re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", norm):
                return self.parent[sub], sub
        best, score = None, 0.0
        for key, sub in self.exact.items():
            ratio = difflib.SequenceMatcher(None, norm, key).ratio()
            if ratio > score:
                best, score = sub, ratio
        if best and score >= self.min_fuzzy:
            return self.parent[best], best
        return None


def resolve_subcategory(ref: Reference, taxonomy: Optional[Taxonomy], category_id: str | None,
                        title: str | None) -> str:
    """A subcategory id inside ``category_id`` for this title, or ''."""
    if not category_id:
        return ""
    if taxonomy:
        hit = taxonomy.match(title)
        if hit:
            _category, sub = hit
            found = ref.subcategory_id(category_id, sub)
            if found:
                return found
    # No dictionary hit inside this category: the closest subcategory name.
    import difflib

    norm = _alpha(title)
    best, score = "", 0.0
    for name, sub_id in ref.subcategories.get(category_id, {}).items():
        ratio = difflib.SequenceMatcher(None, norm, name).ratio()
        if norm and (name in norm or norm in name):
            ratio = max(ratio, 0.9)
        if ratio > score:
            best, score = sub_id, ratio
    return best if score >= 0.6 else ""


def resolve_regency(ref: Reference, province_id: str | None, location: str | None) -> str:
    """The regency id for the city the list shows, or '' (a province name is not a city)."""
    if not province_id or not location:
        return ""
    if ref.province_id(location) == province_id:
        return ""
    return ref.regency_id(province_id, location) or ""


def resolve_meta(form: dict[str, str], row: dict, ref: Reference, taxonomy: Optional[Taxonomy]) -> dict[str, str]:
    """The form with subcategory_id and regency_id filled in (never emptied)."""
    out = dict(form)
    sub = resolve_subcategory(ref, taxonomy, form.get("category_id"), form.get("title") or row.get("title"))
    reg = resolve_regency(ref, form.get("province_id"), row.get("location"))
    if sub:
        out["subcategory_id"] = sub
    if reg:
        out["regency_id"] = reg
    return out


# ---------------------------------------------------------------------------
# The model
# ---------------------------------------------------------------------------

SYSTEM = (
    "You clean up the text of ONE Indonesian job listing that was extracted automatically from an "
    "Instagram post and is now on a job board. You receive the listing's title and company, its "
    "current sections (lists of items), and the original post (caption + OCR text of the flyer) for "
    "reference. Return ONLY a JSON object:\n"
    '{"benefit": [string], "tugas": [string], "berkas": [string], "lokasi": [string], '
    '"informasi_tambahan": [string], "persyaratan": [string]}\n'
    "Rules:\n"
    "- Keep the meaning and the facts. Never add a benefit, duty, requirement, place, or number that "
    "neither the current text nor the original post states. Prefer the original post's wording when "
    "the current item is a garbled version of it.\n"
    "- The listing is for the given title only. If the post advertises several roles, drop the items "
    "that belong to another role (its duties, its requirements, its own section headings).\n"
    "- Merge fragments of one sentence that were split across items back into one item "
    "(e.g. 'Memiliki Pengalaman di Bidang Sales' + '(Lebih Diutamakan)' -> one item). Split an item "
    "that glues two requirements together.\n"
    "- Remove numbering ('1.', '2)', 'a.'), bullet characters, headings ('KUALIFIKASI:', 'BENEFIT'), "
    "calls to action ('Lamar Sekarang', 'Kirim CV ke ...', 'SCAN', 'SUBJEK: ...', 'Follow ...'), "
    "hashtags, handles, and OCR debris that carries no meaning.\n"
    "- Put items under the right section: pay, bonus, allowances, BPJS, THR, meals, training under "
    "benefit; what the person will do under tugas; documents to bring under berkas; the workplace "
    "address or area under lokasi; anything else worth keeping under informasi_tambahan; applicant "
    "criteria under persyaratan. Contact numbers, e-mails, and 'hubungi ...' lines do not belong "
    "anywhere here: drop them (the listing keeps its own contact section).\n"
    "- Application instructions and conditions are information for the applicant and must be KEPT "
    "under informasi_tambahan, never dropped: e.g. 'TIDAK MENERIMA LAMARAN KERJA VIA WA/ EMAIL' -> "
    "informasi_tambahan 'Tidak menerima lamaran kerja via WA/email'; 'Gaji & sop dijelaskan saat "
    "interview' -> informasi_tambahan 'Gaji dan SOP dijelaskan saat interview'; 'wawancara langsung "
    "di ...', 'bawa berkas ...' likewise (berkas when they list documents). Only a bare phone number, "
    "e-mail, or 'hubungi/WA/chat ...' line is dropped. Landmarks and directions ('patokan: sebelah ...', "
    "'seberang ...') stay under lokasi with the address. Keep every requirement that applies to this "
    "role, however unusual. Do not add generic disclaimers the post does not contain.\n"
    "- Fix spacing and spelling from the OCR ('fungsikontrol' -> 'fungsi kontrol', 'Minamal' -> "
    "'Minimal', 'SiM C' -> 'SIM C'). You may expand 'min/max/thn' to 'minimal/maksimal/tahun'. Do NOT "
    "change acronyms, brand names, or product names (LPK stays LPK, N4 stays N4), and do not "
    "'correct' colloquial words whose meaning you are unsure of ('ga lola' stays 'ga lola'). Use "
    "normal sentence case, not ALL CAPS, not Title Case On Every Word. Keep the commas inside an "
    "item; only drop the trailing period. Keep Indonesian.\n"
    "- An empty section stays an empty list. Output the JSON only."
)


def user_prompt(title: str, company: str, sections: dict[str, list[str]], requirements: list[str],
                post: Optional[dict], max_chars: int = 6000) -> str:
    parts = [f"TITLE: {title}", f"COMPANY: {company or '-'}", "", "CURRENT SECTIONS:"]
    for heading in SECTIONS[:-1]:
        parts.append(f"[{heading}]")
        parts += [f"- {i}" for i in sections.get(heading) or []] or ["(kosong)"]
    parts.append("[Persyaratan]")
    parts += [f"- {i}" for i in requirements] or ["(kosong)"]
    if post:
        parts += ["", "ORIGINAL POST (caption):", (post.get("caption") or "").strip() or "(kosong)",
                  "", "ORIGINAL POST (OCR of the flyer):", (post.get("ocr") or "").strip() or "(kosong)"]
    text = "\n".join(parts)
    return text[:max_chars] + ("\n[dipotong]" if len(text) > max_chars else "")


def _words(text: str) -> set[str]:
    return set(_WORD_RE.findall(text.lower()))


_NUMBERING_RE = re.compile(r"^\s*(?:[-•·*▪◦●○➤➢‣»>–—]+|\d{1,2}[.)]|[a-z][.)])\s*")
_ACRONYM_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,4}\b")
_CONTACT_RE = re.compile(r"(?<!\d)(?:0|\+?62)8\d{7,}")


def _strip_numbering(item: str) -> str:
    text = _NUMBERING_RE.sub("", item.strip())
    return re.sub(r"\s+", " ", text).strip(" .;:-")


def _grounded(text: str, vouch: set[str], src_digits: str) -> Optional[str]:
    """None when the source vouches for this item, else the reason it does not."""
    words = _words(text)
    numbers = re.findall(r"\d+", text)
    if words:
        overlap = len(words & vouch) / len(words)
        numbers_ok = bool(numbers) and all(n in src_digits for n in numbers)
        if overlap < 0.4 and not (numbers_ok and overlap >= 0.25):
            return "tidak ada di sumber"
    if any(len(n) >= 6 and n not in src_digits for n in numbers):
        return "angka tidak ada di sumber"
    for acronym in _ACRONYM_RE.findall(text):
        if acronym.lower() not in vouch and not acronym.isdigit():
            return f"singkatan {acronym!r} tidak ada di sumber"
    return None


def _closest(text: str, originals: list[str]) -> Optional[str]:
    """The original item the model most likely rewrote, if the overlap is convincing."""
    words = _words(text)
    best, best_score = None, 0.0
    for original in originals:
        ow = _words(original)
        if not ow or not words:
            continue
        score = len(words & ow) / max(len(words), len(ow))
        if score > best_score:
            best, best_score = original, score
    return best if best_score >= 0.5 else None


def validate(raw: dict, sections: dict[str, list[str]], requirements: list[str],
             post: Optional[dict]) -> tuple[dict[str, list[str]], list[str]]:
    """Keep the model's items only where the current text or the post vouches
    for them. An item that fails the check but clearly rewrites an existing
    item is replaced by that existing item (numbering stripped) rather than
    lost: a wrong 'correction' of an acronym must not cost the requirement."""
    originals = [i for items in sections.values() for i in items] + list(requirements)
    vouch = _words(" ".join(originals))
    if post:
        vouch |= _words((post.get("caption") or "") + " " + (post.get("ocr") or ""))
    # Abbreviations the model is allowed to expand.
    if vouch & {"min", "mnimal", "minimal"}:
        vouch.add("minimal")
    if vouch & {"max", "maks", "maksimal"}:
        vouch.add("maksimal")
    if vouch & {"thn", "th", "tahun"}:
        vouch.add("tahun")
    src_digits = re.sub(r"\D", "", " ".join(originals)
                        + ((post.get("caption") or "") + (post.get("ocr") or "") if post else ""))
    notes: list[str] = []
    out: dict[str, list[str]] = {}
    for key, limit in LIMITS.items():
        value = raw.get(key)
        if isinstance(value, str):
            value = [value]
        items: list[str] = []
        seen: set[str] = set()
        for item in value if isinstance(value, list) else []:
            if not isinstance(item, str):
                continue
            text = _strip_numbering(item)
            if not text or len(text) > 240:
                continue
            if _CONTACT_RE.search(re.sub(r"[\s.\-]", "", text)) or "@" in text:
                notes.append(f"{key}: dibuang, kontak: {text!r}")
                continue
            reason = _grounded(text, vouch, src_digits)
            if reason:
                fallback = _closest(text, originals)
                if fallback:
                    notes.append(f"{key}: {reason}, pakai teks lama: {text!r} -> {fallback!r}")
                    text = _strip_numbering(fallback)
                else:
                    notes.append(f"{key}: dibuang, {reason}: {text!r}")
                    continue
            low = text.lower()
            if low in seen:
                continue
            seen.add(low)
            items.append(text)
            if len(items) >= limit:
                break
        out[key] = items
    if not out["persyaratan"] and requirements:
        notes.append("persyaratan kosong dari model, yang lama dipertahankan")
        out["persyaratan"] = [_strip_numbering(r) for r in requirements]
    return out, notes


# ---------------------------------------------------------------------------
# One listing
# ---------------------------------------------------------------------------

def reclean_one(session: Any, client: GroqClient, row: dict, db_path: Path, *, timeout: float = 30.0,
                ref: Reference | None = None, taxonomy: Taxonomy | None = None) -> dict:
    page = session.get(EDIT_URL + row["uuid"], timeout=timeout)
    if page.status_code != 200 or "/marketer/login" in str(page.url):
        return {"uuid": row["uuid"], "title": row["title"], "status": "failed", "detail": f"edit page HTTP {page.status_code}"}
    form = parse_edit_form(page.text)
    if ref is not None:
        form = resolve_meta(form, row, ref, taxonomy)
    title, sections = parse_description(form.get("description", ""))
    title = title or form.get("title") or row["title"]
    requirements = parse_requirements(form.get("requirements", ""))
    post = source_post(db_path, form.get("source_url") or row.get("source_url"))
    try:
        raw, model = client.complete_json(SYSTEM, user_prompt(title, form.get("company_name") or row["company"],
                                                              sections, requirements, post))
    except LLMUnavailable as exc:
        return {"uuid": row["uuid"], "title": title, "status": "failed", "detail": str(exc)}
    cleaned, notes = validate(raw, sections, requirements, post)
    new_sections = {h: cleaned[KEYS[h]] for h in SECTIONS[:-1]}
    new_sections["Contact Person"] = list(sections["Contact Person"])
    new_desc = build_description(title, new_sections)
    new_req = _ul(cleaned["persyaratan"]) if cleaned["persyaratan"] else ""
    result = {
        "uuid": row["uuid"], "id": row.get("id"), "title": title, "company": form.get("company_name") or row["company"],
        "date": row.get("date"), "source_url": form.get("source_url"), "model": model, "notes": notes,
        "before": {"description": form.get("description", ""), "requirements": form.get("requirements", "")},
        "after": {"description": new_desc, "requirements": new_req},
        "before_items": {"sections": sections, "persyaratan": requirements},
        "after_items": {"sections": new_sections, "persyaratan": cleaned["persyaratan"]},
        "form": {k: v for k, v in form.items() if k not in ("csrf_token", "description", "requirements")},
        "status": "unchanged" if (new_desc == form.get("description") and new_req == form.get("requirements")) else "changed",
    }
    return result


def post_edit(session: Any, uuid: str, form_fields: dict[str, str], description: str, requirements: str,
              *, timeout: float = 45.0) -> tuple[bool, str]:
    """Save one listing; returns (ok, detail). Verified by reading the form back."""
    page = session.get(EDIT_URL + uuid, timeout=timeout)
    if page.status_code != 200 or "/marketer/login" in str(page.url):
        return False, f"edit page HTTP {page.status_code}"
    token = extract_csrf(page.text)
    if not token:
        return False, "csrf_token tidak ditemukan"
    body = dict(form_fields)
    body.update({"csrf_token": token, "description": description, "requirements": requirements})
    response = session.post(EDIT_URL + uuid, data=body, timeout=timeout, allow_redirects=True,
                            headers={"Referer": EDIT_URL + uuid, "Origin": BASE})
    if response.status_code != 200:
        return False, f"HTTP {response.status_code}"
    check = parse_edit_form(session.get(EDIT_URL + uuid, timeout=timeout).text)
    if check.get("description") != description or check.get("requirements") != requirements:
        return False, "form tidak berubah setelah disimpan"
    return True, "ok"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def placement_filter():
    """``(line) -> bool`` from loker-search: does this line name a place?

    The rule the cleaning stage applies now, so a listing repaired here and
    one entered fresh end up with the same block.
    """
    # Both projects call their package "src", so loker-search's is swapped in
    # for the length of the import and this one is put back afterwards; the
    # objects the closure keeps stay alive either way.
    scraper = str(ROOT.parent / "loker-search")
    ours = {k: v for k, v in sys.modules.items() if k == "src" or k.startswith("src.")}
    for name in list(ours):
        del sys.modules[name]
    sys.path.insert(0, scraper)
    try:
        from src.cleaning.main import build_resources
        from src.cleaning.placement import PlacementMatcher
        resources = build_resources(LOKER_SEARCH_CONFIG)
        matcher = PlacementMatcher.load(LOKER_SEARCH_CONFIG / "placement.json",
                                        places=resources.location_display_names)
    finally:
        sys.path.remove(scraper)
        for name in [k for k in sys.modules if k == "src" or k.startswith("src.")]:
            del sys.modules[name]
        sys.modules.update(ours)
    def keeps(line: str, company: str = "", title: str = "") -> bool:
        """``company`` and ``title`` are accepted for call-site symmetry; the
        taxonomy decides on the line alone, and says which entry did."""
        return matcher.keeps(line)

    return keeps


def _preview_text(results: list[dict]) -> str:
    lines: list[str] = []
    for r in results:
        lines.append(f"===== [{r['status']}] {r.get('date')} {r['title']} | {r.get('company')} | {r['uuid']}")
        if r["status"] == "failed":
            lines.append(f"  {r.get('detail')}")
            continue
        for heading in SECTIONS[:-1]:
            before = r["before_items"]["sections"].get(heading) or []
            after = r["after_items"]["sections"].get(heading) or []
            if before or after:
                lines.append(f"  [{heading}]")
                lines += [f"    - {i}" for i in before] or ["    (kosong)"]
                lines.append("    -->")
                lines += [f"    + {i}" for i in after] or ["    (kosong)"]
        lines.append("  [Persyaratan]")
        lines += [f"    - {i}" for i in r["before_items"]["persyaratan"]]
        lines.append("    -->")
        lines += [f"    + {i}" for i in r["after_items"]["persyaratan"]]
        if r.get("notes"):
            lines.append("  catatan: " + "; ".join(r["notes"]))
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", metavar="YYYY-MM-DD", help="listings entered on or after this date")
    ap.add_argument("--status", default="Menunggu Review", help='status badge to match (default "Menunggu Review")')
    ap.add_argument("--uuid", action="append", help="only this listing (repeatable)")
    ap.add_argument("--limit", type=int, default=0, help="stop after N listings (0 = all)")
    ap.add_argument("--apply", action="store_true", help="write the cleaned text to the site")
    ap.add_argument("--delay", type=float, default=2.0, help="seconds between saves")
    ap.add_argument("--db", default=str(DEFAULT_DB), help="loker-search SQLite with the source posts")
    ap.add_argument("--skip-applied", action="store_true",
                    help="leave out listings already saved by an earlier run (out/reclean/applied-*.json)")
    ap.add_argument("--fix-placement", action="store_true",
                    help="only drop non-places from Lokasi / Penempatan (no model, nothing else touched)")
    ap.add_argument("--meta-only", action="store_true",
                    help="only re-set subcategory and regency (no model, text untouched)")
    ap.add_argument("--snapshot", metavar="FILE",
                    help="list snapshot (out/reclean/list-*.json) whose city column predates an earlier edit")
    ap.add_argument("--restore", metavar="FILE", help="post the 'before' text from an applied-*.json back")
    ap.add_argument("--models", help="comma-separated Groq models to try in order")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")

    session = login()
    if args.restore:
        applied = json.loads(Path(args.restore).read_text(encoding="utf-8"))
        ok = fail = 0
        for r in applied:
            success, detail = post_edit(session, r["uuid"], r["form"], r["before"]["description"], r["before"]["requirements"])
            ok += success
            fail += not success
            print(f"  {'OK   ' if success else 'GAGAL'} {r['title']} -- {detail}")
            time.sleep(args.delay)
        print(f"restore: berhasil {ok} gagal {fail}")
        return 0 if fail == 0 else 1

    key = load_api_key()
    if not key and not (args.meta_only or args.fix_placement):
        print("[ERROR] GROQ_API_KEY tidak ada (env atau .env)", file=sys.stderr)
        return 2
    client = GroqClient(key or "-", models=tuple(args.models.split(",")) if args.models else DEFAULT_MODELS)

    rows = fetch_rows(session)
    (OUT_DIR / f"list-{stamp}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    if args.snapshot:
        older = {r["uuid"]: r for r in json.loads(Path(args.snapshot).read_text(encoding="utf-8"))}
        for r in rows:
            if r["uuid"] in older and older[r["uuid"]].get("location"):
                r["location"] = older[r["uuid"]]["location"]
    ref = Reference.load()
    taxonomy = Taxonomy.load()
    if taxonomy is None:
        print(f"[WARN] taksonomi loker-search tidak terbaca di {LOKER_SEARCH_CONFIG}; subkategori hanya dari nama")
    targets = [r for r in rows if (not args.status or r["status"] == args.status)
               and (not args.since or (r["date"] and r["date"] >= args.since))
               and (not args.uuid or r["uuid"] in set(args.uuid))]
    if args.skip_applied:
        done: set[str] = set()
        for path in OUT_DIR.glob("applied-*.json"):
            try:
                done |= {r["uuid"] for r in json.loads(path.read_text(encoding="utf-8"))}
            except (OSError, ValueError, KeyError, TypeError):
                continue
        targets = [r for r in targets if r["uuid"] not in done]
    targets.sort(key=lambda r: (r["date"] or "", r["id"] or 0))
    if args.limit:
        targets = targets[: args.limit]
    print(f"{len(rows)} lowongan di akun | {len(targets)} cocok"
          f" (status={args.status!r}, sejak={args.since or '-'})")

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"[WARN] database sumber tidak ada: {db_path} -- model hanya melihat teks yang sekarang")
    results: list[dict] = []
    applied: list[dict] = []
    if args.fix_placement:
        keeps = placement_filter()
        ok = fail = untouched = 0
        for i, row in enumerate(targets, start=1):
            page = session.get(EDIT_URL + row["uuid"], timeout=30)
            if page.status_code != 200:
                fail += 1
                print(f"[{i}/{len(targets)}] GAGAL {row['title'][:40]} -- HTTP {page.status_code}", flush=True)
                continue
            form = parse_edit_form(page.text)
            title, sections = parse_description(form.get("description", ""))
            # parse_description keys the sections by their heading text.
            before = list(sections.get("Lokasi / Penempatan") or [])
            after = [line for line in before
                     if keeps(line, row.get("company_name") or form.get("company_name", ""), title or row.get("title") or "")]
            if after == before:
                untouched += 1
                continue
            sections["Lokasi / Penempatan"] = after
            dropped = [line for line in before if line not in after]
            description = build_description(title or row.get("title") or "", sections)
            print(f"[{i}/{len(targets)}] {row['title'][:38]:<38} buang: {' | '.join(dropped)[:70]}", flush=True)
            if not args.apply:
                continue
            meta = resolve_meta(form, row, ref, taxonomy)
            fields = {k: v for k, v in meta.items() if k not in ("csrf_token", "description", "requirements")}
            success, detail = post_edit(session, row["uuid"], fields, description, form.get("requirements", ""))
            ok += success
            fail += not success
            applied.append({"uuid": row["uuid"], "title": title or row.get("title"), "form": fields,
                            "before": {"description": form.get("description", ""),
                                       "requirements": form.get("requirements", "")},
                            "after": {"description": description, "requirements": form.get("requirements", "")},
                            "dropped": dropped})
            (OUT_DIR / f"applied-placement-{stamp}.json").write_text(
                json.dumps(applied, ensure_ascii=False, indent=1), encoding="utf-8")
            if not success:
                print(f"      GAGAL simpan: {detail}", flush=True)
            time.sleep(args.delay)
        print(f"\nfix-placement: {ok} disimpan, {fail} gagal, {untouched} sudah bersih"
              + ("" if args.apply else " (preview -- tambahkan --apply untuk menyimpan)"))
        return 0 if fail == 0 else 1
    if args.meta_only:
        ok = fail = 0
        for i, row in enumerate(targets, start=1):
            page = session.get(EDIT_URL + row["uuid"], timeout=30)
            if page.status_code != 200:
                fail += 1
                print(f"[{i}/{len(targets)}] GAGAL {row['title'][:40]} -- HTTP {page.status_code}")
                continue
            form = parse_edit_form(page.text)
            meta = resolve_meta(form, row, ref, taxonomy)
            sub, reg = meta.get("subcategory_id", ""), meta.get("regency_id", "")
            label = f"sub={sub or '-'} reg={reg or '-'} ({row.get('location') or '-'})"
            if not args.apply:
                print(f"[{i}/{len(targets)}] preview      {row['title'][:40]:<40} {label}")
                continue
            fields = {k: v for k, v in meta.items() if k not in ("csrf_token", "description", "requirements")}
            success, detail = post_edit(session, row["uuid"], fields, form.get("description", ""), form.get("requirements", ""))
            ok += success
            fail += not success
            print(f"[{i}/{len(targets)}] {'saved' if success else 'GAGAL'} {row['title'][:40]:<40} {label} {'' if success else detail}", flush=True)
            time.sleep(args.delay)
        print(f"\nmeta-only: berhasil {ok} gagal {fail}")
        return 0 if fail == 0 else 1
    for i, row in enumerate(targets, start=1):
        result = reclean_one(session, client, row, db_path, ref=ref, taxonomy=taxonomy)
        results.append(result)
        tag = result["status"]
        if result["status"] == "changed" and args.apply:
            success, detail = post_edit(session, row["uuid"], result["form"], result["after"]["description"],
                                        result["after"]["requirements"])
            tag = "saved" if success else f"save-failed ({detail})"
            if success:
                result["status"] = "saved"
                applied.append({k: result[k] for k in ("uuid", "title", "form", "before", "after")})
                (OUT_DIR / f"applied-{stamp}.json").write_text(json.dumps(applied, ensure_ascii=False, indent=1), encoding="utf-8")
            else:
                result["status"] = "save-failed"
                result["detail"] = detail
            time.sleep(args.delay)
        print(f"[{i}/{len(targets)}] {tag:<12} {row.get('date')} {result['title'][:40]:<40} {result.get('model', '') or result.get('detail', '')}", flush=True)

    preview = OUT_DIR / f"preview-{stamp}.txt"
    preview.write_text(_preview_text(results), encoding="utf-8")
    counts = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print()
    print("hasil      :", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    print("preview    :", preview)
    if applied:
        print("backup     :", OUT_DIR / f"applied-{stamp}.json", f"({len(applied)} lowongan; --restore untuk mengembalikan)")
    print(client.summary())
    return 0


if __name__ == "__main__":
    sys.exit(main())
