"""Re-extraction of the eight entry-ready fields from ``caption`` + ``image_ocr_text``.

This is the module the whole cleaner exists for. The scraper's own structured
fields (``job_title``, ``company_name``, ``contact_information``, …) are
untrustworthy in a specific, repeatable way: on an aggregator repost, the
caption is marketing copy about the aggregator's account, and the real
vacancy — title, company, deadline, contact — lives only in the flyer image,
i.e. in ``image_ocr_text``. So every function here reads from the raw text
again and treats the scraper's structured fields as a fallback / cross-check,
never as the source.

``src/extraction/caption.py``'s ``CaptionExtractor`` already implements a good
chunk of this (section splitting, salary/employment regexes, an entity-prefix
company matcher, a label-and-headline title matcher). It is reused wherever it
fits. What it gets *wrong* on this dataset is line-crossing: its regexes run
over the whole multi-line text, so on a two-column flyer a heading on one line
swallows a value on an unrelated line. The fixes here are mostly "run the same
matcher per line instead of over the whole blob".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field as dc_field
from typing import Optional

from ..extraction.caption import CaptionExtractor
from ..utils.text import alpha_only, clean_field, fold_unicode, normalize, repair_ocr_spacing, strip_emoji
from .phone import pick_phone
from .title_filter import has_occupation_signal, hard_rejection_reason, rejection_reason

# ---------------------------------------------------------------------------
# Company
# ---------------------------------------------------------------------------

# Legal-entity prefixes the spec calls out explicitly, beyond what
# config/keywords.json's company_markers.entity_prefixes carries (that file
# drives the *scraper's* extractor and is deliberately left alone; RS/Klinik
# are added here rather than there so this module's behaviour cannot change
# scraper output).
_EXTRA_ENTITY_PREFIXES = ("rs", "klinik")

# Section/flyer chrome that must never be mistaken for a brand name, even
# though it is often the most visually prominent (all-caps, top-of-flyer)
# text on the image.
_COMPANY_STOPWORDS = {
    "dibutuhkan", "dibutuhkan segera", "segera", "lowongan", "lowongan kerja",
    "loker", "hiring", "we are hiring", "were hiring", "open hiring",
    "open recruitment", "kualifikasi", "requirement", "requirements",
    "qualifications", "qualification", "persyaratan", "syarat", "kriteria",
    "benefit", "gaji", "penempatan", "posisi", "jabatan", "kirim lamaran",
    "kirim cv", "walk in interview", "tugas", "jobdesc", "deskripsi",
    "info", "informasi", "dicari", "wearehiring", "apply now", "applyn",
    "scan me", "gabung sekarang", "join now",
}

# A candidate is rejected if ANY of its words is one of these — catches
# recycled flyer headlines ("KAMI SEDANG MEREKRUT", "POSISI YANG DIBUTUHKAN")
# that _COMPANY_STOPWORDS' exact-phrase check would miss because the wording
# varies flyer to flyer even though the individual words don't.
_CHROME_WORDS = {
    "dibutuhkan", "merekrut", "rekrut", "recruitment", "recruiting", "hiring",
    "kualifikasi", "persyaratan", "syarat", "kriteria", "requirement",
    "requirements", "qualification", "qualifications", "benefit", "gaji",
    "salary", "penempatan", "posisi", "position", "jabatan", "jobdesc",
    "deskripsi", "tugas", "informasi", "info", "dicari", "segera", "lowongan",
    "loker", "kerja", "walk", "interview", "apply", "scan", "terbaru",
    "terpercaya", "verified", "terverifikasi",
}

# Instagram-account-style tokens that mark a post as an aggregator repost, not
# a direct employer. Checked as substrings of the SQUASHED (no separators)
# candidate — "lokeryai" must not slip through as "loker yai" either.
_AGGREGATOR_MARKERS = ("loker", "infoloker", "lowongankerja", "karirid", "jobinfo", "infokerja")

# A dense OCR flyer is *usually* set entirely in caps for style, not because
# every short word is an acronym ("HEAD CHEF" is not "HEAD" + the acronym
# "CHEF"). So acronym-ness is judged against an explicit whitelist rather
# than "is this word short and upper-case" — that guess is wrong far more
# often than it's right on this dataset.
_KNOWN_ACRONYMS = {
    "pt", "cv", "ud", "pd", "rs", "tbk", "bpjs", "sim", "ktp", "nik", "npwp",
    "sma", "smk", "smp", "sd", "d3", "d4", "s1", "s2", "s3", "spg", "spb",
    "cs", "hr", "hrd", "it", "qc", "qa", "ob", "og", "cv.", "wa", "cp", "sop",
    "soa", "sac", "gm", "fnb", "f&b", "k3", "hse", "mep", "seo", "sem",
}


def _squash(text: str) -> str:
    """Alnum-only, lower-cased, no separators — for repeat/identity comparisons."""
    return re.sub(r"[^a-z0-9]", "", alpha_only(text))


def _titlecase_company(raw: str) -> str:
    """Title Case, but legal-entity prefixes and known acronyms stay uppercase."""
    words = raw.split()
    out = []
    for w in words:
        bare = w.strip(".")
        if bare.lower() in _KNOWN_ACRONYMS:
            out.append(bare.upper() + ("." if w.endswith(".") else ""))
        elif w.upper() == w and len(w) > 1 and w.isalpha():
            out.append(w.capitalize())
        else:
            out.append(w[:1].upper() + w[1:] if w else w)
    return " ".join(out)


def _looks_like_aggregator(candidate: str, account_username: str | None,
                            account_display_name: str | None, mentions: list[str] | None) -> bool:
    squashed = _squash(candidate)
    if not squashed:
        return True
    if any(marker in squashed for marker in _AGGREGATOR_MARKERS):
        return True
    for handle in [account_username, account_display_name, *(mentions or [])]:
        handle_sq = _squash(handle or "")
        if handle_sq and (squashed == handle_sq or squashed in handle_sq or handle_sq in squashed):
            return True
    return False


#: In Indonesian job posts "CV" is the applicant's curriculum vitae far more
#: often than it is the legal entity Commanditaire Vennootschap, and the two
#: are spelled identically. Whatever follows tells them apart: a company is
#: named after the prefix, an instruction continues into a pronoun, a
#: preposition or the document itself. Without this, "kirim CV Anda ke..."
#: became the employer "CV Anda" -- 9 times in one day's run, plus "CV Kamu",
#: "CV Ke WA", "CV Bro" and "CV Dan Lamaran Terbaikmu Sekarang".
_NOT_A_COMPANY_AFTER_PREFIX = {
    "anda", "kamu", "mu", "bro", "sis", "kakak", "kak",
    "ke", "kepada", "via", "melalui", "lewat", "di", "dari", "dengan", "to",
    "dan", "atau", "serta", "beserta",
    "lamaran", "surat", "berkas", "dokumen", "portofolio", "portfolio",
    "terbaik", "terbaikmu", "terbaru", "lengkap", "sekarang", "segera",
    "dapat", "bisa", "harap", "silahkan", "silakan", "mohon",
    "kirim", "kirimkan", "dikirim", "dikirimkan", "hubungi", "wa", "whatsapp",
    "email", "e-mail", "paling", "maksimal", "beserta",
}


#: A kind of business, not the name of one. A vacancy from a small restaurant
#: or clinic should carry that word AND the brand -- "Klinik Sehat Sentosa",
#: "Kedai Kopi Senja". The bare category on its own is too general to identify
#: an employer and gets rejected on submission, so it is better treated as
#: "not found" and sent for manual entry than posted as-is.
_GENERIC_BUSINESS = {
    "coffee", "coffee shop", "coffeeshop", "cafe", "kafe", "kedai", "kedai kopi",
    "rumah makan", "warung", "warung makan", "warteg", "resto", "restoran",
    "restaurant", "catering", "bakery", "toko", "minimarket", "swalayan",
    "klinik", "apotek", "apotik", "rumah sakit", "puskesmas", "lab",
    "salon", "barbershop", "barber", "spa", "laundry", "bengkel", "cuci mobil",
    "hotel", "penginapan", "kost", "butik", "optik", "distributor", "agen",
    "pabrik", "gudang", "ekspedisi", "travel", "sekolah", "bimbel", "kursus",
    "koperasi", "perusahaan", "usaha", "umkm", "toko online", "olshop",
    "online shop", "depot", "counter", "konter", "studio", "gym", "fitness",
}


#: Openings of a requirement line. A company name never starts this way.
_REQUIREMENT_PHRASE_RE = re.compile(
    r"^(?:mampu|bisa|dapat|siap|bersedia|memiliki|punya|menguasai|terbiasa"
    r"|laki[\s-]*laki|perempuan|wanita|pria|usia|umur|min|minimal|maks|maksimal"
    r"|pendidikan|lulusan|berpengalaman|pengalaman|jujur|rajin|disiplin"
    r"|domisili|berdomisili|diutamakan|sehat|rapi|ramah)\b",
    re.IGNORECASE,
)

#: Ordinary words that turn up as a "company" when the extractor lands on a
#: stray line of the flyer. None of them names a business.
_NOT_A_BRAND = {
    # Banner lines sitting immediately above the real brand on a flyer. The
    # extractor reaches for the most prominent text, and on "WE'RE / HIRING! /
    # KRUPRODUKSI / BRAVERYLAUNDRY" that is the banner, not the employer.
    "hiring", "were", "we re", "urgently", "require", "urgently require",
    "now hiring", "open", "vacancy", "job vacancy", "career", "karir",
    "pribadi", "serabutan", "pribadi dan serabutan", "malam", "malam jaga",
    "jaga malam", "otomotif", "administrasi", "manajemen", "pemasaran",
    "pekerjaan", "tempat", "live", "content", "affiliate", "gerah", "waktu",
    "lokasi", "alamat", "bagian", "posisi", "jabatan", "karyawan", "karyawati",
    "pelamar", "pendaftaran", "penempatan", "wilayah", "area", "cabang",
    "good looking", "fresh graduate", "part time", "full time", "walk in",
    "open", "update", "terbaru", "baru", "resmi", "official", "indonesia",
}


#: Banner and slogan words. A "company" made of these is the flyer's
#: heading that the extractor landed on ("WE ARE HIRING!", "Join Our Team",
#: "Open Recruitment", "Mampubekerja Dengan Target", "Sosial Media" from
#: "Admin Sosial Media"). Real names that contain one of them nearly always
#: carry an entity prefix (PT/CV), which is checked before this fires.
_HEADING_COMPANY_RE = re.compile(
    r"\b(?:we\s*are|we\s*re|weare|hiring|join\s*our|open\s*recruitment|recruitment|"
    r"lowongan|loker|dibutuhkan|segera|urgent(?:ly)?|vacanc(?:y|ies)|walk\s*in|now\s*hiring|"
    r"membuka|bergabung|target|sosial\s*media|social\s*media|media\s*sosial|kualifikasi|"
    r"persyaratan|syarat|benefit|fasilitas|gaji|lamaran|kirim|hubungi|info\s*lebih|"
    r"mampu|bersedia|berpengalaman|diutamakan|penempatan|dengan|untuk)\b"
)


def is_usable_company_name(candidate: str | None) -> bool:
    """Would this identify the employer to a human reading the listing?"""
    if not candidate:
        return False
    # normalize() keeps punctuation, so "HIRING!" and "WE'RE" did not match
    # the banner list until it was stripped here.
    norm = normalize(candidate, keep_newlines=False).strip(" .,-!?:;'\"")
    norm = norm.replace("'", "").replace("’", "")
    if not norm or len(norm) < 3:
        return False
    if norm in _GENERIC_BUSINESS or norm in _NOT_A_BRAND:
        return False
    # OCR debris: a column separator that survived, or no letters at all.
    if "|" in candidate or not any(c.isalpha() for c in candidate):
        return False
    # A requirement line that the extractor landed on. These read as plausible
    # names until you notice they describe the applicant, not the employer:
    # "Mampu Mengoperasikan", "Laki-laki", "Usia Max 25".
    if _REQUIREMENT_PHRASE_RE.match(norm):
        return False
    # "CV Anda" is the applicant's document, not the employer. This has to hold
    # wherever the name came from, including the scraper's own structured
    # field, which is where it kept slipping through.
    if norm.split()[0] in {"cv", "pt", "ud", "pd"} and not _entity_prefix_is_real(norm):
        return False
    # A heading or slogan is not a name. Entity-prefixed names are exempt
    # (a fake prefix was already rejected just above): "PT Kirim Cepat
    # Nusantara" contains "kirim" and is still a company.
    if _HEADING_COMPANY_RE.search(norm) and norm.split()[0] not in {"cv", "pt", "ud", "pd"}:
        return False
    # "Coffee Shop" and "Rumah Makan" are two words and still nameless: strip
    # every generic word and see whether anything identifying is left.
    remaining = [w for w in norm.split() if w not in _GENERIC_BUSINESS
                 and w not in {"dan", "&", "the"}]
    if not remaining:
        return False
    # Only the legal-entity prefix left ("PT", "CV") is not a name either.
    if all(w in _KNOWN_ACRONYMS for w in remaining):
        return False
    return True


def _entity_prefix_is_real(candidate: str) -> bool:
    """Is this ``CV ...``/``PT ...`` match actually a company name?"""
    parts = candidate.split()
    if len(parts) < 2:
        return False
    following = parts[1].strip(".,:;").lower()
    if following in _NOT_A_COMPANY_AFTER_PREFIX:
        return False
    # OCR often runs the whole instruction together, so the same test has to
    # work on a prefix as well as a whole word: "CVANDAKE" splits to
    # "CV ANDAKE", and "CVATAUBERKASLAMARAN..." to "CV ATAUBERKAS...".
    return not any(following.startswith(word) for word in _NOT_A_COMPANY_AFTER_PREFIX
                   if len(word) >= 3)


#: The flyer sets the legal prefix and the name in one unbroken run, which is
#: how OCR returns "PTINDOMARCOPRISMATAMA" and "CV.MANDIRIJAYAPERKASA". The
#: spaced pattern misses every one of those -- 16 of one day's 286 nameless
#: records had their employer sitting right there in this form.
#: The name may continue past the first run: "PT.SINAR HARAPAN JAYA" was
#: coming back as just "PT Sinar" because only one run was captured.
_GLUED_ENTITY_RE = re.compile(
    r"(?<![A-Za-z])(PT|CV|UD|PD)[.\s]?([A-Z]{4,}(?:\s+[A-Z]{3,}){0,3})"
)


def _glued_entity_company(text: str) -> Optional[str]:
    """Recover ``PT``/``CV`` + name when OCR left no space between them."""
    for raw_line in fold_unicode(text or "").splitlines():
        for match in _GLUED_ENTITY_RE.finditer(raw_line.strip()):
            prefix, tail = match.group(1), match.group(2)
            candidate = f"{prefix} {tail}"
            if not _entity_prefix_is_real(candidate):
                continue
            # Split the run back into words where the vocabulary allows it, so
            # "INDOMARCOPRISMATAMA" reads as a name rather than one long token.
            spaced = repair_ocr_spacing(tail.title())
            return _titlecase_company(f"{prefix} {spaced}")
    return None


def _entity_prefix_company(text: str, extractor: CaptionExtractor) -> Optional[str]:
    """``extractor.extract_company`` run per line, so a match cannot swallow
    the unrelated line that follows it in the source blob."""
    for raw_line in fold_unicode(text or "").splitlines():
        line = repair_ocr_spacing(raw_line).strip()
        if not line:
            continue
        hit = extractor.extract_company(line)
        if hit and _entity_prefix_is_real(hit):
            return hit
        # extract_company only knows the prefixes from keywords.json; try the
        # spec's extra ones (RS, Klinik) with the same shape of pattern.
        prefix_alt = "|".join(re.escape(p) for p in _EXTRA_ENTITY_PREFIXES)
        m = re.search(
            rf"(?<!\w)((?:(?i:{prefix_alt}))\.?\s+[A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){{0,4}})",
            line,
        )
        if m:
            found = clean_field(m.group(1), max_len=120)
            if found and _entity_prefix_is_real(found):
                return found
    return None


def _repeated_brand(ocr_text: str | None, occupations: set[str],
                     account_username: str | None, account_display_name: str | None,
                     mentions: list[str] | None, location_names: set[str]) -> Optional[str]:
    """A short, cleanly-cased token from near the top of the flyer that recurs
    verbatim later on (typically in the address block).

    This is the fallback the spec asks for by name: no PT/CV pattern, but the
    brand is visually dominant and repeats. ``MIE KOMAK`` is the canonical
    case — split across two OCR lines both times it appears.
    """
    if not ocr_text:
        return None
    raw_lines = [ln.strip() for ln in fold_unicode(ocr_text).splitlines()]
    raw_lines = [strip_emoji(ln).strip(" -–—•*·:") for ln in raw_lines if ln.strip()]
    squashed_full = _squash(ocr_text)

    def plausible(line: str) -> bool:
        norm = normalize(line, keep_newlines=False)
        words = norm.split()
        if not (2 <= len(line) <= 30) or len(words) > 3:
            return False
        if not any(c.isalpha() for c in line):
            return False
        if norm in _COMPANY_STOPWORDS or norm in occupations:
            return False
        # Split on camelCase too ("LowonganKerja" -> "lowongan kerja") so a
        # glued OCR heading can't dodge the word-level chrome check just
        # because the flyer never put a space in it.
        repaired_words = normalize(repair_ocr_spacing(line), keep_newlines=False).split()
        if any(w in _CHROME_WORDS for w in repaired_words):
            return False
        if any(ch.isdigit() for ch in line) or "@" in line or "/" in line:
            return False
        if _looks_like_aggregator(line, account_username, account_display_name, mentions):
            return False
        # A bare city/province name ("METRO", "BANDAR LAMPUNG") recurs on
        # every flyer's address block — that repetition is location signal,
        # not brand signal.
        if _squash(line) in location_names:
            return False
        return True

    # Earliest qualifying line wins — a flyer's brand is virtually always its
    # topmost content, and ranking by raw repeat count instead is unreliable:
    # a name's SECOND word can independently repeat more often than the full
    # two-word name does ("KOMAK" alone recurs 3x on the MIE KOMAK flyer,
    # "MIE KOMAK" together only 2x, but the compound is the real name). Each
    # position tries the two-word reading before the one-word reading, since
    # real names are more often "brand + business type" than the second word
    # is an incidental neighbour.
    top = raw_lines[:8]
    for i, line in enumerate(top):
        if not plausible(line):
            continue
        for window in (2, 1):
            if i + window > len(top):
                continue
            joined = " ".join(top[i:i + window])
            if window == 2 and not plausible(top[i + 1]):
                continue
            sq = _squash(joined)
            if len(sq) < 4:
                continue
            if squashed_full.count(sq) >= 2:
                return _titlecase_company(joined)
    return None


def extract_company(
    caption: str | None,
    ocr_text: str | None,
    *,
    structured_company_name: str | None,
    account_username: str | None,
    account_display_name: str | None,
    mentions: list[str] | None,
    extractor: CaptionExtractor,
    occupations: set[str],
    location_names: set[str] = frozenset(),
) -> Optional[str]:
    """``perusahaan`` — see module docstring for source priority.

    ``location_names`` is a set of squashed (alnum-only, lower-cased) city and
    province names/aliases, used to stop the repeated-brand heuristic from
    picking a bare place name off the address block — see ``_repeated_brand``.
    """
    for text in (caption, ocr_text):
        hit = _entity_prefix_company(text or "", extractor)
        if hit and not _looks_like_aggregator(hit, account_username, account_display_name, mentions):
            named = _titlecase_company(clean_field(hit) or hit)
            if is_usable_company_name(named):
                return named

    # Before falling back to the repeated-brand guess, try the same legal
    # prefix again without requiring the space OCR did not give us.
    for text in (caption, ocr_text):
        glued = _glued_entity_company(text or "")
        if (glued
                and not _looks_like_aggregator(glued, account_username,
                                                account_display_name, mentions)
                and is_usable_company_name(glued)):
            return glued

    brand = _repeated_brand(ocr_text, occupations, account_username, account_display_name,
                             mentions, location_names)
    if brand and is_usable_company_name(brand):
        return brand

    # Structured field, last resort: only its first line, and only if it
    # survives the same aggregator/plausibility checks.
    if structured_company_name:
        first_line = clean_field(structured_company_name.splitlines()[0], max_len=120)
        if (
            first_line
            and len(first_line) <= 80
            and not _looks_like_aggregator(first_line, account_username, account_display_name, mentions)
            and normalize(first_line, keep_newlines=False) not in _COMPANY_STOPWORDS
        ):
            named = _titlecase_company(first_line)
            if is_usable_company_name(named):
                return named

    return None


# ---------------------------------------------------------------------------
# Job title(s) — one caption/OCR pair can yield more than one position
# ---------------------------------------------------------------------------

_TITLE_LIST_HEADING_RE = re.compile(
    r"(?:untuk\s+)?posisi(?:\s+yang\s+(?:dibuka|dicari|dibutuhkan))?\s*:\s*$"
    r"|^posisi\s*:\s*$"
    r"|^position\s*:\s*$",
    re.IGNORECASE,
)
_STANDALONE_MARKER_RE = re.compile(
    r"^(?:dibutuhkan(?:\s+segera)?!?|dicari(?:\s+segera)?!?|lowongan(?:\s+kerja)?!?|"
    r"lowongan\s*pekerjaan!?|loker!?|kami\s+mencari!?|open\s*recruitment!?|"
    r"we'?re\s*hiring!?|we\s+are\s+hiring!?|now\s*hiring!?|hiring!?|dicari\s+segera!?|"
    r"posisi\s+dibutuhkan!?)\s*$",
    re.IGNORECASE,
)
_NEXT_SECTION_RE = re.compile(
    r"kualifikasi|persyaratan|syarat|requirement|qualification|kriteria|benefit|"
    r"gaji|salary|penempatan|deskripsi|jobdesc|tugas|fasilitas|jam\s*kerja|"
    r"lokasi\b",
    re.IGNORECASE,
)
_JUNK_TITLE_RE = re.compile(
    r"terbaru|terpercaya|cuma\s*di|info\s*loker|wajib\s*lapor|@\w|follow|share\s*ke|"
    r"dm\s*ke|jangan\s*lupa|kesempatan\s*ngga?k|bantu\s*sesama",
    re.IGNORECASE,
)
_BULLET_STRIP_RE = re.compile(r"^\s*[-•·*▪◦●○➤➢‣»>–—]+\s*")


def _clean_lines(text: str) -> list[str]:
    return [
        _BULLET_STRIP_RE.sub("", strip_emoji(ln)).strip()
        for ln in fold_unicode(text or "").replace("\r\n", "\n").split("\n")
    ]


def _is_junk_title(text: str | None) -> bool:
    return bool(text) and bool(_JUNK_TITLE_RE.search(text))


_LEADING_NUMBERING_RE = re.compile(r"^\d+\s*[.)]\s*")
_SMALL_ROLE_WORDS = {"dan", "di", "ke", "untuk", "atau", "&", "the", "of", "in", "at"}


def _case_word(bare: str, keep_small: bool) -> str:
    if bare.lower() in _KNOWN_ACRONYMS:
        return bare.upper()
    if keep_small and bare.lower() in _SMALL_ROLE_WORDS:
        return bare.lower()
    return bare[:1].upper() + bare[1:].lower() if len(bare) > 1 else bare.upper()


def _titlecase_role(raw: str) -> str:
    raw = _LEADING_NUMBERING_RE.sub("", raw)
    words = raw.split()
    out = []
    for i, w in enumerate(words):
        prefix = "(" if w.startswith("(") else ""
        suffix = ")" if w.endswith(")") else ""
        bare = w[len(prefix): len(w) - len(suffix)] if suffix else w[len(prefix):]
        bare = bare.strip(".")
        # A flyer's numbered-list style glues "BARISTA/KASIR" with no spaces
        # around the slash — split on it too, or the whole token is judged
        # (and cased) as a single opaque word.
        if "/" in bare:
            cased = "/".join(_case_word(part, i > 0) for part in bare.split("/"))
        else:
            cased = _case_word(bare, i > 0)
        out.append(f"{prefix}{cased}{suffix}")
    return " ".join(out)


class TitleGate:
    """Decides whether a finalized candidate is really a job title.

    Built once per run from the same config the taxonomy uses, then handed to
    :func:`extract_titles`. Optional everywhere: with no gate the old
    (permissive) behaviour is unchanged, which is what keeps the existing
    extractor tests meaningful.
    """

    def __init__(self, occupations=(), taxonomy_terms=(), location_names=(), known_words=()):
        self.occupations = tuple(occupations)
        self.taxonomy_terms = tuple(taxonomy_terms)
        self.location_names = tuple(location_names)
        self.known_words = frozenset(known_words)

    def verdict(self, title: str, strict: bool = False):
        """``None`` to accept, otherwise the reason it was rejected.

        ``strict`` additionally REQUIRES the positive signal. Used by the
        line-scanning passes, which pick "the line after the banner" and so
        stand a good chance of landing on a requirement or a stray fragment.
        When nothing on those lines names a recognised role, returning a
        rejection lets the caller fall through to ``extract_job_title``, which
        reads the whole text instead of guessing by position.
        """
        # Some rejections outrank a positive signal - an education line can
        # contain "staff" and still not be a vacancy.
        hard = hard_rejection_reason(title)
        if hard:
            return hard
        positive = has_occupation_signal(title, self.occupations, self.taxonomy_terms)
        if positive:
            return None
        reason = rejection_reason(
            title, location_names=self.location_names, known_words=self.known_words
        )
        if reason:
            return reason
        if strict:
            return "tidak mengandung istilah jabatan yang dikenali"
        return None


def _finalize_title(
    raw: str,
    extractor: CaptionExtractor,
    gate=None,
    rejected: list[str] | None = None,
    strict: bool = False,
) -> Optional[str]:
    plausible = extractor._plausible_title(raw)  # reuse the shared filler/garbage rejector
    if not plausible or _is_junk_title(plausible):
        return None
    # A trailing conjunction or separator is where the flyer's next line was
    # cut off, not part of the role: "Konten Kreator&", "Crew, Leader,&".
    cased = _titlecase_role(plausible)[:60].rstrip().rstrip("&,/+-·•").rstrip()
    if gate is not None:
        reason = gate.verdict(cased, strict=strict)
        if reason:
            if rejected is not None:
                rejected.append(f"{cased} ({reason})")
            return None
    return cased


def _looks_like_list_item(stripped: str, extractor: CaptionExtractor) -> bool:
    """Stricter gate for the "posisi:" list-splitter only.

    A dense OCR flyer sometimes wraps ONE role name across several short
    lines with no separator ("TEAMP" / "PRODUKSI" / "(CETAKID CARD)" — really
    one line, "Team Produksi (Cetak ID Card)", split by the OCR engine). Left
    unchecked, ``_titles_after_list_heading`` would emit each fragment as its
    own position. A single word is only accepted here when it is a real,
    recognised occupation term — a two-or-more-word line is far less likely to
    be an accidental OCR fragment, so it is let through on its own.
    """
    if stripped.startswith(("(", "（")):
        return False
    words = stripped.split()
    if len(words) >= 2:
        return True
    return normalize(stripped, keep_newlines=False) in extractor.occupations


def _titles_after_list_heading(
    lines: list[str],
    extractor: CaptionExtractor,
    gate=None,
    rejected: list[str] | None = None,
) -> list[str]:
    """Bulleted/line-per-role list following a "posisi:" heading, e.g.

        untuk posisi:
        - Creative Content Specialist
        - Marketing Perumahan
    """
    for i, line in enumerate(lines):
        if not _TITLE_LIST_HEADING_RE.search(line.strip()):
            continue
        titles: list[str] = []
        for follow in lines[i + 1: i + 8]:
            stripped = follow.strip()
            if not stripped:
                if titles:
                    break
                continue
            if "@" in stripped or re.search(r"https?://|www\.", stripped) or any(c.isdigit() for c in stripped[:3]):
                break
            if _NEXT_SECTION_RE.search(stripped) or len(stripped.split()) > 8:
                break
            if not _looks_like_list_item(stripped, extractor):
                break
            title = _finalize_title(stripped, extractor, gate, rejected)
            if title:
                titles.append(title)
            else:
                break
        if len(titles) >= 2:
            return titles
    return []


def _title_after_standalone_marker(
    lines: list[str],
    extractor: CaptionExtractor,
    gate=None,
    rejected: list[str] | None = None,
) -> Optional[str]:
    """A hiring marker sits alone on its own line; the next line that actually
    names a role is the title.

    The dominant shape in this dataset's flyers (``MIE KOMAK``: "Dibutuhkan
    segera" / "Cook Helper"), and one ``CaptionExtractor.extract_job_title``
    cannot see because its headline regex only looks for content on the SAME
    line as the marker.

    This used to return the first non-marker line unconditionally, which is how
    ``APPLYNOW!`` and ``JOINTHEALUMBRADINE&LOUNGETEAM`` became job titles: both
    sat one line above the real role, and returning early meant the correct
    answer (``Tim Produksi (Part Time)``, ``WAITRESS``) was never reached — not
    by this pass, and not by the ``extract_job_title`` pass that runs after it.
    So a rejected candidate now advances to the next line instead of ending the
    search, and the window is widened to match.
    """
    for i, line in enumerate(lines):
        if not _STANDALONE_MARKER_RE.match(line.strip()):
            continue

        window: list[str] = []
        for follow in lines[i + 1: i + 7]:
            stripped = follow.strip()
            if not stripped or _STANDALONE_MARKER_RE.match(stripped):
                continue  # e.g. "DIBUTUHKAN" / "SEGERA!" split across two lines
            if _NEXT_SECTION_RE.search(stripped):
                break  # reached the next section: this marker has no role under it
            window.append(stripped)

        # Two tiers. Tier 1 wants a line that names a role we recognise, which
        # is what stops the scan settling on the requirement line that so often
        # sits directly under the banner ("APPLYNOW!" then "Pria"). Tier 2 then
        # accepts any line that is not positively junk, so a genuine title the
        # taxonomy has never seen ("Jaga Konter Shif Malam", "Host Live") is
        # still recovered rather than thrown away for being unfamiliar.
        for strict in (True, False):
            for stripped in window:
                title = _finalize_title(stripped, extractor, gate, rejected, strict=strict)
                if title:
                    return title
    return None


def extract_titles(
    caption: str | None,
    ocr_text: str | None,
    extractor: CaptionExtractor,
    gate=None,
    rejected: list[str] | None = None,
) -> list[str]:
    """One or more job titles for this post. Order matters: caption first.

    ``gate`` (a :class:`TitleGate`) decides whether a candidate really names a
    role; without one the old permissive behaviour applies. Reasons for every
    rejected candidate are appended to ``rejected`` when a list is supplied, so
    the caller can explain itself in the review file rather than silently
    emitting a dash.
    """
    caption_lines = _clean_lines(caption or "")
    ocr_lines = [repair_ocr_spacing(ln) for ln in _clean_lines(ocr_text or "")]

    for lines in (caption_lines, ocr_lines):
        multi = _titles_after_list_heading(lines, extractor, gate, rejected)
        if multi:
            return multi

    for lines in (ocr_lines, caption_lines):
        single = _title_after_standalone_marker(lines, extractor, gate, rejected)
        if single:
            return [single]

    for text in (caption, repair_ocr_spacing(ocr_text or "")):
        candidate = extractor.extract_job_title(text or "")
        if candidate and not _is_junk_title(candidate):
            title = _finalize_title(candidate, extractor, gate, rejected)
            if title:
                return [title]

    return []


# ---------------------------------------------------------------------------
# Experience
# ---------------------------------------------------------------------------

# Ages are the trap here. Flyers write "Pria/Wanita, min. 18 thn" and
# "usia maksimal 35 tahun / Berpengalaman minimal 2 tahun", and until
# 2026-09-07 both came out as years of experience ("Min. 18 tahun",
# "Min. 35 tahun"): the "min. N tahun" form did not require an experience
# word after it, and "N tahun ... pengalaman" was allowed to bridge across
# " / Ber" into the next bullet. Now the experience word must follow the
# number directly, an age word just before the number vetoes the match, and
# nobody asks for more than _MAX_EXPERIENCE_YEARS on Instagram.
_EXP_YEARS_RE = re.compile(
    r"(?:min(?:imal|imum)?\.?\s*)?pengalaman\D{0,15}?(\d+)\s*[-–]?\s*(\d+)?\s*(?:th\.?|tahun)"
    r"|(\d+)\s*[-–]?\s*(\d+)?\s*(?:th\.?|tahun)\s*(?:pengalaman|di\s*bidang|berpengalaman|kerja\b|bekerja\b)"
    r"|min(?:imal|imum)?\.?\s*(\d+)\s*[-–]?\s*(\d+)?\s*(?:th\.?|tahun)\s*(?:pengalaman|di\s*bidang|berpengalaman)",
    re.IGNORECASE,
)
_AGE_CONTEXT_RE = re.compile(r"(?:usia|umur|berusia|age)\W{0,12}$", re.IGNORECASE)
_MAX_EXPERIENCE_YEARS = 12
_FRESH_GRAD_RE = re.compile(r"fresh\s*graduate|freshgraduate|lulusan\s*baru|tanpa\s*pengalaman", re.IGNORECASE)
_EXPERIENCED_RE = re.compile(
    r"(?:diutamakan\s+)?(?:sudah\s+)?berpengalaman(?:\s+di\s+bidang(?:\s+yang)?\s+(?:sama|serupa|terkait))?",
    re.IGNORECASE,
)


def extract_experience(*texts: str | None) -> Optional[str]:
    """``pengalaman`` — optional. ``None`` means the post simply did not say."""
    for text in texts:
        if not text:
            continue
        repaired = repair_ocr_spacing(text)
        for m in _EXP_YEARS_RE.finditer(repaired):
            if _AGE_CONTEXT_RE.search(repaired[max(0, m.start() - 24):m.start()]):
                continue
            nums = [g for g in m.groups() if g]
            lo = nums[0] if nums else None
            hi = nums[1] if len(nums) > 1 and nums[1] and nums[1] != lo else None
            if not lo or int(lo) > _MAX_EXPERIENCE_YEARS:
                continue
            return f"Min. {lo}-{hi} tahun" if hi else f"Min. {lo} tahun"
    for text in texts:
        if text and _FRESH_GRAD_RE.search(text):
            return "Fresh Graduate"
    for text in texts:
        if text and _EXPERIENCED_RE.search(text):
            return "Berpengalaman di bidang serupa"
    return None


# ---------------------------------------------------------------------------
# Domicile
# ---------------------------------------------------------------------------

def format_domisili(province: str | None, city: str | None) -> Optional[str]:
    if not province:
        return None
    return f"{city}, {province}" if city else province


# ---------------------------------------------------------------------------
# Multi-position record shape
# ---------------------------------------------------------------------------

@dataclass
class PositionFields:
    job_title: str
    company: Optional[str]
    phone: Optional[str]
    phone_spares: list[str] = dc_field(default_factory=list)
    experience: Optional[str] = None
