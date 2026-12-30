"""Structured field extraction from free text (caption or OCR).

Indonesian vacancy posts follow a recognisable layout:

    WE ARE HIRING — CREATIVE          ← title, often on the first non-empty line
    PT Denim Goods Dept.              ← company, or a "PT/CV" token anywhere
    KUALIFIKASI                       ← section heading
    · Pria/Wanita, maks. 27 tahun     ← section body
    JOBDESC
    · Membuat konsep dan konten…
    LOKASI: Melong, Cimahi Selatan
    GAJI: Rp 3.000.000
    KIRIM CV: tokocontohjaya@gmail.com

So the extractor is a section splitter: find headings from
``keywords.json → section_markers``, assign the lines beneath each to a field,
and fall back to targeted patterns for title/company/salary/employment type.

**Every function returns ``None`` when it is not confident.** Nothing here
guesses — an empty ``job_title`` is correct output when the post has no title.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from ..utils.text import clean_field, fold_unicode, normalize, repair_ocr_spacing, strip_emoji

log = logging.getLogger(__name__)

# A heading is a short line, often ALL CAPS and/or ending in ':'.
# 8 rather than 6: "Persyaratan Umum Untuk Semua Posisi Yang Dibuka" is a real
# heading seen in this corpus and was being missed at 6.
_HEADING_MAX_WORDS = 8
_BULLET_RE = re.compile(r"^\s*[-•·*▪◦●○➤➢‣»>–—]+\s*")
_LABEL_SPLIT_RE = re.compile(r"^\s*([^:\n]{2,40})\s*[:：]\s*(.*)$")

# Per-field line budget. OCR text of a two-column flyer arrives with no blank
# lines, so the blank-line terminator never fires and a "GAJI" heading would
# otherwise absorb the address, the phone number and the next column. Salary and
# application details are inherently short; requirements and job descriptions
# genuinely run long, so they stay uncapped.
_SECTION_MAX_LINES = {
    "salary": 3,
    "application_method": 8,
}

#: Lines that belong to no recognised section. Not a field anyone fills in --
#: a holding area so unmatched text stays auditable instead of disappearing.
UNCLASSIFIED = "unclassified"

# Connector words that precede a title but are not part of it.
_TITLE_PREFIX_RE = re.compile(
    r"^(?:untuk\s+)?(?:beberapa\s+|berbagai\s+|sejumlah\s+)?"
    r"(?:posisi|jabatan|sebagai|bagian|divisi|yaitu|adalah|yakni)\s*[:\-–—]?\s*",
    re.IGNORECASE,
)
# Phrases that a hiring headline ends with but which are not job titles.
_TITLE_STOPWORDS = {
    "ini", "itu", "berikut", "berikut ini", "sebagai berikut", "sbb", "dsb", "dll",
    "segera", "baru", "terbaru", "hari ini", "kami", "anda", "kamu", "yang",
    "untuk", "posisi", "jabatan", "di bawah ini", "dibawah ini", "sekarang",
    "lowongan", "loker", "karyawan", "pegawai", "tim kami", "team kami",
    "kerja", "pekerjaan", "penempatan", "lokasi", "beberapa", "berbagai",
}

# A salary section keeps only its leading run of salary-looking lines. OCR of a
# multi-column flyer interleaves the address and the WhatsApp number right after
# the pay figure, and a digit test alone would happily swallow the phone number.
_SALARY_HINT_RE = re.compile(
    r"\d|\brp\b|gaji|upah|thp|umr|umk|bonus|tunjangan|insentif|komisi|benefit|fee|"
    r"penghasilan|menarik|nego|kompetitif|bpjs|asuransi|uang\s+makan|jenjang",
    re.IGNORECASE,
)
_NOT_SALARY_RE = re.compile(
    r"@|https?://|\bwa\b|whatsapp|telp|telepon|\bhp\b|kirim|lamaran|alamat|"
    r"\bjl\.?\b|\bjalan\b|email|e-mail|cv\b|hubungi|daftar",
    re.IGNORECASE,
)


@dataclass
class ExtractedFields:
    job_title: Optional[str] = None
    company_name: Optional[str] = None
    employment_type: Optional[str] = None
    salary: Optional[str] = None
    description: Optional[str] = None
    requirements: Optional[str] = None
    application_method: Optional[str] = None
    sections: dict[str, str] = field(default_factory=dict)

    def merge(self, other: "ExtractedFields") -> "ExtractedFields":
        """Fill only the gaps from ``other``.

        Used to layer OCR results under caption results: the caption is the more
        reliable source, so it wins wherever it has a value, and OCR supplies
        what the caption left empty.
        """
        merged = ExtractedFields(**{**other.__dict__, **{
            k: v for k, v in self.__dict__.items() if v not in (None, {}, "")
        }})
        merged.sections = {**other.sections, **self.sections}
        return merged

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_title": self.job_title,
            "company_name": self.company_name,
            "employment_type": self.employment_type,
            "salary": self.salary,
            "description": self.description,
            "requirements": self.requirements,
            "application_method": self.application_method,
        }


class CaptionExtractor:
    def __init__(self, keywords: dict):
        self.kw = keywords
        sections = keywords.get("section_markers", {}) or {}
        self.section_markers = {
            field_name: sorted((m.lower() for m in markers), key=len, reverse=True)
            for field_name, markers in sections.items()
            if not field_name.startswith("_")
        }
        self.title_labels = sorted(
            (l.lower() for l in (keywords.get("job_title_markers", {}) or {}).get("labels", [])),
            key=len, reverse=True,
        )
        self.employment = [
            p for p in (keywords.get("employment_types", {}) or {}).get("patterns", [])
            if isinstance(p, dict)
        ]
        self.salary_res = [
            re.compile(p, re.IGNORECASE)
            for p in (keywords.get("salary_patterns", {}) or {}).get("regexes", [])
        ]
        company = keywords.get("company_markers", {}) or {}
        self.entity_prefixes = [p.lower() for p in company.get("entity_prefixes", ["pt", "cv"])]
        self.company_labels = [l.lower() for l in company.get("labels", [])]
        self.occupations = sorted(
            (t.lower() for t in
             (keywords.get("signals", {}).get("occupation", {}) or {}).get("terms", [])),
            key=len, reverse=True,
        )

    # -- section splitting ---------------------------------------------------
    def _lines(self, text: str) -> list[str]:
        cleaned = fold_unicode(text).replace("\r\n", "\n").replace("\r", "\n")
        return [_BULLET_RE.sub("", ln).strip() for ln in cleaned.split("\n")]

    def _heading_field(self, line: str) -> Optional[tuple[str, str, bool]]:
        """If ``line`` is a section heading, return ``(field, inline, inline_opened)``.

        Three shapes count as a heading:

        * bare label — ``KUALIFIKASI`` — body is the lines that follow;
        * label ending in a colon — ``Cara Melamar:`` — same, body follows;
        * label WITH content on the same line — ``Benefit: Gaji Pokok``,
          ``Kirim CV ke hrd@x.com``. Here the line already carries the value, so
          ``inline_opened`` is True and :meth:`split_sections` closes the section
          at the next blank line instead of letting it swallow the rest of the
          post. Without that guard, ``💼 Benefit: Gaji Pokok`` absorbed every
          following line into ``salary`` — observed on a real caption.
        """
        bare = strip_emoji(line).strip()
        if not bare:
            return None

        inline = ""
        m = _LABEL_SPLIT_RE.match(bare)
        head = (m.group(1) if m else bare).strip().lower()
        if m:
            inline = m.group(2).strip()

        # A heading is short. Without this, a sentence containing "gaji" would
        # swallow the rest of the post as a salary section.
        if len(head.split()) > _HEADING_MAX_WORDS:
            return None

        head_norm = normalize(head, keep_newlines=False).rstrip(":").strip()
        # "SYARAT/KUALIFIKASI:" and "TUGAS & TANGGUNG JAWAB" are single headings
        # written as two, and matched nothing at all before. Try the compound
        # first, then each part. repair_ocr_spacing covers the glued spellings
        # OCR produces for the same words ("gajipokok", "tugasutama").
        variants = [head_norm]
        repaired = normalize(repair_ocr_spacing(head_norm), keep_newlines=False).strip()
        if repaired != head_norm:
            variants.append(repaired)
        for base in list(variants):
            for part in re.split(r"[&/,]+| dan ", base):
                part = part.strip()
                if part and part not in variants:
                    variants.append(part)

        for field_name, markers in self.section_markers.items():
            # "_comment" and friends are documentation, not fields. Iterating a
            # string here yields one character per "marker", which could open a
            # section named after the metadata key.
            if field_name.startswith("_") or not isinstance(markers, list):
                continue
            for marker in markers:
                if any(v == marker for v in variants):
                    return field_name, inline, bool(inline)
                if head_norm.startswith(marker + " "):
                    if inline:
                        # "Kirim CV ke:" + value — label and value on one line.
                        return field_name, f"{m.group(1).strip()}: {inline}", True
                    if not m:
                        # "Kirim CV ke hrd@x.com" — the whole line is the value.
                        return field_name, bare, True
                    # "Silakan kirim CV melalui:" — a real heading; body follows.
                    return field_name, "", False
        return None

    def split_sections(self, text: str) -> dict[str, str]:
        """Group lines under the section headings they follow.

        A section ends at: the next mapped heading, any other ALL-CAPS heading,
        or — for sections opened with inline content — the next blank line.
        """
        sections: dict[str, list[str]] = {}
        current: Optional[str] = None
        current_is_inline = False

        for line in self._lines(text):
            if not line.strip():
                # A blank line closes an inline-opened section ("Gaji: 3jt"),
                # but not a bare-heading section, whose bullets are often
                # separated by blank lines.
                if current_is_inline:
                    current, current_is_inline = None, False
                continue

            hit = self._heading_field(line)
            if hit:
                current, inline, current_is_inline = hit
                sections.setdefault(current, [])
                if inline:
                    sections[current].append(inline)
                continue

            if current:
                # A new heading of any kind ends the current section, even one
                # we do not map to a field.
                if self._looks_like_other_heading(line):
                    current, current_is_inline = None, False
                    sections.setdefault(UNCLASSIFIED, []).append(line)
                    continue
                sections[current].append(line)
            else:
                # Text before the first heading, or under a heading we do not
                # recognise. Previously this fell off the end of the loop and
                # vanished with no record that it had ever existed, which is
                # what made the loss invisible. Keeping it in its own bucket
                # lets the cleaner use it as a last resort and lets
                # tools/extraction_metrics.py measure what is still unmatched.
                sections.setdefault(UNCLASSIFIED, []).append(line)

        return {
            name: "\n".join(lines[: _SECTION_MAX_LINES.get(name, len(lines))]).strip()
            for name, lines in sections.items()
            if any(l.strip() for l in lines)
        }

    def _looks_like_other_heading(self, line: str) -> bool:
        """An unmapped heading, whose job here is to CLOSE the open section.

        This used to return True for any short ALL-CAPS line. Indonesian job
        flyers are overwhelmingly typeset in full capitals, so on those every
        body line looked like a heading and closed the section it belonged to:
        measured over 667 real posts, 71% of all caption/OCR lines never
        reached any bucket and 65 posts produced no sections whatsoever.

        The two failure directions are not symmetric. Closing wrongly discards
        the entire remainder of a section; failing to close lets a few stray
        lines in, which the per-section caps in _SECTION_MAX_LINES already
        bound. So this now requires the one signal that is unambiguous in this
        corpus -- a trailing colon. Unmapped headings written without one
        (JOBDESK, TUGAS UTAMA, BERKAS) are handled by listing them in
        config/keywords.json section_markers instead of guessing here.
        """
        bare = strip_emoji(line).strip()
        if not bare or len(bare.split()) > _HEADING_MAX_WORDS:
            return False
        return bare.endswith(":")

    # -- individual fields ---------------------------------------------------
    def _plausible_title(self, candidate: str | None) -> Optional[str]:
        """Reject filler that a headline pattern happened to capture.

        "Lowongan kerja berikut ini" would otherwise yield the title "ini", and
        "dibutuhkan segera!!" the title "SEGERA!!" — both seen on real posts. A
        null title is correct output; a meaningless one is corruption.
        """
        cleaned = clean_field(_TITLE_PREFIX_RE.sub("", candidate or ""), max_len=120)
        if not cleaned:
            return None
        # A trailing apply-link belongs in application_method, not the title.
        cleaned = re.sub(r"\s*[:\-–—]?\s*(?:https?://|www\.|bit\.ly/)\S*$", "", cleaned)
        cleaned = cleaned.rstrip(" .!?,;:")
        norm = normalize(cleaned, keep_newlines=False).strip(" .!?,:-")
        if not norm or norm in _TITLE_STOPWORDS:
            return None
        # A job title never opens with "untuk …" — what follows is a location or
        # a count ("untuk penempatan area JADETABEK"), not a role.
        if norm.startswith("untuk "):
            return None
        words = [w for w in re.split(r"[^\w]+", norm) if w]
        if not words or all(w in _TITLE_STOPWORDS for w in words):
            return None
        if max(len(w) for w in words) < 3:
            return None
        return cleaned or None

    def extract_job_title(self, text: str) -> Optional[str]:
        lines = [l for l in self._lines(text) if l.strip()]
        if not lines:
            return None

        # 1. An explicit label wins: "Posisi: Admin Gudang".
        for line in lines[:25]:
            m = _LABEL_SPLIT_RE.match(strip_emoji(line).strip())
            if not m:
                continue
            label = normalize(m.group(1), keep_newlines=False)
            value = m.group(2).strip()
            if value and any(label == l or label.startswith(l) for l in self.title_labels):
                title = self._plausible_title(value)
                if title:
                    return title

        # 2. A hiring headline: "WE ARE HIRING — CREATIVE", "Dibutuhkan Barista".
        hiring_re = re.compile(
            r"(?:we\s*(?:are|'re)\s*hiring|now\s*hiring|dibutuhkan|dicari|open\s*recruitment|lowongan(?:\s+kerja)?)"
            r"\s*[:\-–—]?\s*(.{2,80})$",
            re.IGNORECASE,
        )
        for line in lines[:12]:
            bare = strip_emoji(line).strip()
            m = hiring_re.search(bare)
            if m:
                title = self._plausible_title(m.group(1))
                if title:
                    return title

        # 3. An occupation term on a short line near the top.
        for line in lines[:10]:
            bare = strip_emoji(line).strip()
            norm = normalize(bare, keep_newlines=False)
            if not norm or len(norm.split()) > 8:
                continue
            for occ in self.occupations:
                if re.search(rf"(?<!\w){re.escape(occ)}(?!\w)", norm):
                    title = self._plausible_title(bare)
                    if title:
                        return title

        return None

    def extract_company(self, text: str) -> Optional[str]:
        folded = fold_unicode(text)

        for line in self._lines(folded)[:30]:
            m = _LABEL_SPLIT_RE.match(strip_emoji(line).strip())
            if m:
                label = normalize(m.group(1), keep_newlines=False)
                value = m.group(2).strip()
                if value and label in ("perusahaan", "company", "nama perusahaan"):
                    return clean_field(value, max_len=120)

        # "PT Denim Goods Dept", "CV. Maju Jaya" anywhere in the text.
        # The prefix is matched case-insensitively via an inline (?i:…) group,
        # while the name itself stays case-SENSITIVE — otherwise the pattern
        # would run on past the company name into the rest of the sentence.
        prefix_alt = "|".join(re.escape(p) for p in self.entity_prefixes)
        m = re.search(
            rf"(?<!\w)((?:(?i:{prefix_alt}))\.?\s+[A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){{0,4}})",
            folded,
        )
        if m:
            return clean_field(m.group(1), max_len=120)
        return None

    def extract_employment_type(self, text: str) -> Optional[str]:
        haystack = normalize(text, keep_newlines=False)
        if not haystack:
            return None
        for entry in self.employment:
            for term in entry.get("terms", []):
                if re.search(rf"(?<!\w){re.escape(term.lower())}(?!\w)", haystack):
                    return entry.get("label")
        return None

    def extract_salary(self, text: str) -> Optional[str]:
        folded = fold_unicode(text)
        for pattern in self.salary_res:
            m = pattern.search(folded)
            if m:
                value = m.group(1) if m.groups() else m.group(0)
                cleaned = clean_field(value, max_len=120)
                if cleaned:
                    return cleaned
        return None

    # -- top level -----------------------------------------------------------
    @staticmethod
    def _trim_salary_section(raw: str | None) -> Optional[str]:
        """Keep only the leading run of lines that actually describe pay."""
        if not raw:
            return None
        kept: list[str] = []
        for line in raw.split("\n"):
            stripped = line.strip()
            if not stripped:
                break
            if _NOT_SALARY_RE.search(stripped) or not _SALARY_HINT_RE.search(stripped):
                break
            kept.append(stripped)
        return "\n".join(kept) if kept else None

    def extract(self, text: str | None) -> ExtractedFields:
        if not text or not text.strip():
            return ExtractedFields()

        sections = self.split_sections(text)
        salary = (
            clean_field(self._trim_salary_section(sections.get("salary")), max_len=400)
            or self.extract_salary(text)
        )

        return ExtractedFields(
            job_title=self.extract_job_title(text),
            company_name=self.extract_company(text),
            employment_type=self.extract_employment_type(text),
            salary=salary,
            description=clean_field(sections.get("description"), max_len=4000),
            requirements=clean_field(sections.get("requirements"), max_len=4000),
            application_method=clean_field(sections.get("application_method"), max_len=1000),
            sections=sections,
        )
