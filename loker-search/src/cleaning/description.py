"""The free-text blocks a data-entry form needs, as tidy plain-text lists.

The entry form has one Deskripsi field and one Persyaratan field, but the
Deskripsi field is filled from a fixed five-section template (see
``docs/DESKRIPSI.MD``), so the pieces have to stay separate all the way
through and get assembled only at render time:

* ``benefit``     -- pay, allowances, facilities        (benefits + salary)
* ``tugas``       -- duties / job description           (description)
* ``lokasi``      -- placement, every branch listed     (location_text)
* ``persyaratan`` -- qualifications, required documents (requirements)
* ``alamat``      -- the single street address, for its own form field

They used to be merged into one ``deskripsi`` list sharing a single 12-item
cap, which made the template impossible to build and, when a flyer's Benefit
block ran long, left Deskripsi Pekerjaan with nothing at all.

Sections are read from caption AND OCR and merged caption-first, the same
precedence ``ExtractedFields.merge()`` uses -- on an aggregator repost the
caption describes the aggregator, but where the caption has a real section it
is cleaner text than OCR of the same block.
"""

from __future__ import annotations

import re
import json
import logging
from pathlib import Path
from dataclasses import dataclass, field as dc_field
from typing import Optional

from ..extraction.caption import UNCLASSIFIED, CaptionExtractor
from .placement import PlacementMatcher
from ..utils.text import (
    alpha_only, clean_field, normalize, repair_ocr_spacing, strip_emoji,
)
from .title_filter import _SCAM_FOOTER_RE, _SECTION_HEADINGS

_BULLET_RE = re.compile(r"^\s*[-•·*▪◦●○➤➢‣»>–—✓✔☑+]+\s*")
_STREET_RE = re.compile(
    r"(?:^|\s)((?:jl\.?|jalan|jln\.?)\s+[^\n,;|]{3,80}"
    r"(?:,\s*[^\n,;|]{2,40}){0,3})",
    re.IGNORECASE,
)

#: Short strings that are real content, not OCR debris. Without this list a
#: 4-character floor throws away the document list ("CV", "KTP"), the
#: education line ("S1", "SMA") and the pay itself ("10K") -- all of which
#: routinely appear on a line of their own on a flyer.
_MEANINGFUL_SHORT = {
    "cv", "ktp", "kk", "sim", "skck", "npwp", "ijazah",
    "sd", "smp", "sma", "smk", "d1", "d2", "d3", "d4", "s1", "s2", "s3",
    "ob", "og", "spg", "spb", "cs", "hrd", "it", "qc", "qa", "mt",
    "wfh", "wfo", "thr", "bpjs", "umr", "ump", "umk", "pkwt", "sop",
    "pria", "wanita", "shift", "fresh", "grad",
    # One-word criteria a flyer really does print on a line of its own. The
    # OCR word-splitter's list does not have most of these, and without them
    # _is_bare_debris deleted 206 genuine requirements -- "Pria/Wanita" alone
    # 108 times.
    "laki", "perempuan", "cowok", "cewek", "jujur", "disiplin", "rajin",
    "ulet", "teliti", "sopan", "ramah", "sehat", "mandiri", "amanah",
    "loyal", "tekun", "sabar", "kreatif", "komunikatif", "menarik",
}

#: A document the applicant must BRING, not a quality they must HAVE. Flyers
#: print "Kualifikasi" and "Berkas Lamaran" as one column, and split_sections
#: only closes a section on the next heading, so the document list lands in
#: the requirements block. docs/DESKRIPSI.MD has always shown these under
#: their own "Berkas" heading; the code never had one.
_DOCUMENT_RE = re.compile(
    r"\b(?:surat\s+lamaran|lamaran(?:\s+kerja)?|daftar\s+riwayat\s+hidup"
    r"|riwayat\s+hidup|curriculum\s+vitae|cv|ijazah|ljazah|transkrip"
    r"|pas\s*foto|pasfoto|foto\s*(?:diri|terbaru|berwarna|copy)|ktp"
    r"|kartu\s+keluarga|skck|npwp|materai|sertifikat|paklaring"
    r"|surat\s+(?:keterangan|pengalaman|sehat)|fotokopi|fotocopy"
    r"|scan\s*(?:asli)?|legalisir|berkas|lbr\b|lembar|rangkap)\b",
    re.IGNORECASE,
)

#: Words that make a line a REQUIREMENT even when it names a document:
#: "Memiliki SIM C" and "Pendidikan minimal SMA" are criteria, not paperwork.
_REQUIREMENT_WORD_RE = re.compile(
    r"\b(?:memiliki|punya|mempunyai|bisa|dapat|mampu|menguasai|bersedia|siap"
    r"|terbiasa|berpengalaman|pengalaman|diutamakan|minimal|maksimal|min|maks"
    r"|usia|umur|berpenampilan|sehat|domisili|berdomisili|pendidikan"
    r"|lulusan|jujur|disiplin|rajin|komunikatif|menyukai)\b",
    re.IGNORECASE,
)

#: Street-address debris. The requirements block on a bimbel flyer came back
#: with "Sungai Ana, BTN Mata Bola, No.7C" appended to it, because the address
#: was printed under the qualification list with no heading of its own.
_ADDRESS_HINT_RE = re.compile(
    r"\b(?:jl\.?|jalan|jln\.?|ji\.|gg\.?|gang|btn|perum(?:ahan)?|komplek(?:s)?|kompleks?"
    r"|blok|no\.?\s*\d+|nomor\s*\d+|rt\s*\d+|rw\s*\d+|kel\.?|kelurahan|ruko|lorong"
    r"|kec\.?|kecamatan|kab\.?|kabupaten|kota|desa|dusun|km\.?\s*\d+)\b|\b\d{5}\b",
    re.IGNORECASE,
)

#: The sentence that INTRODUCES a requirement list is not itself a
#: requirement: "Terbuka bagi kandidat yang memenuhi kualifikasi".
_LEAD_IN_RE = re.compile(
    r"^(?:terbuka\s+(?:bagi|untuk)|bagi\s+(?:yang|kandidat)|untuk\s+kandidat"
    r"|kandidat\s+yang\s+memenuhi|jika\s+(?:anda|kamu)\s+memenuhi"
    r"|silahkan|silakan|adapun|berikut|dengan\s+kriteria|kriteria\s+sebagai"
    r"|persyaratan\s+sebagai|syarat\s+sebagai)\b",
    re.IGNORECASE,
)

#: A bare word that is never a requirement or a benefit on its own, however
#: real an Indonesian word it is.
_BARE_WORD_NOISE = {
    "kerja", "kerjaan", "bekerja", "pekerjaan", "info", "informasi",
    "syarat", "kualifikasi", "persyaratan", "benefit", "gaji", "lokasi",
}

#: Informasi Tambahan is an ALLOWLIST, not a leftovers bin. The unclassified
#: bucket matched no heading at all, and a sample of it is mostly aggregator
#: disclaimers, anti-scam boilerplate, banner fragments and other positions'
#: names -- 6,975 items across 1,717 records when it was taken wholesale.
#: Only text that instructs the applicant or dates the vacancy earns a place
#: on a live listing; everything else is dropped as before.
_USEFUL_EXTRA_RE = re.compile(
    r"\b(?:subjek|subject|format|cantumkan|sertakan|lampirkan|tuliskan"
    r"|kirim(?:kan)?\s+(?:ke|lamaran|cv|berkas)|walk\s*-?\s*in"
    r"|interview|wawancara|seleksi|batas\s+(?:akhir|waktu)|paling\s+lambat"
    r"|deadline|ditutup|jadwal|pukul)\b",
    re.IGNORECASE,
)

#: The aggregator's own liability notice, which rides along on every repost.
_AGGREGATOR_NOTE_RE = re.compile(
    r"admin\s+akun|tidak\s+bertanggung\s*jawab|kelalaian|waspada|penipuan"
    r"|pungutan|dipungut|modus|hati\s*-?\s*hati"
    # "Segala bentuk ... proses seleksi sepenuhnya menjadi tanggung jawab
    # perusahaan" -- the aggregator's own liability notice, which mentions
    # "seleksi" and so passes the allowlist on its own.
    r"|sepenuhnya\s+menjadi|menjadi\s+tanggung\s*jawab|segala\s+bentuk",
    re.IGNORECASE,
)

#: An item ending in one of these is a line the flyer's column layout cut in
#: half: "S1, D3, D4 Pendidikan atau" + "sesuai bidang terkait".
_CONTINUES_RE = re.compile(
    r"\b(?:atau|dan|dengan|serta|untuk|yang|di|ke|dari|pada|sesuai|minimal)\s*$",
    re.IGNORECASE,
)

#: OCR confusions folded away for DEDUP ONLY -- never for display. "ijazah
#: terakhir" and "ljazah terakhir" are one line read twice, and an exact key
#: keeps both.
_OCR_FOLD = str.maketrans({"l": "i", "1": "i", "0": "o", "5": "s"})


def _dedup_key(text: str) -> str:
    """Collapse spacing and OCR letter-confusions to one comparable key."""
    squashed = re.sub(r"[^a-z0-9]", "", normalize(text, keep_newlines=False))
    return squashed.translate(_OCR_FOLD)


#: A bullet shorter than this is OCR debris ("af", "OU", "M") unless it is in
#: _MEANINGFUL_SHORT or looks like an amount.
_MIN_BULLET_CHARS = 4
_MAX_BULLET_LEN = 200

#: Per-section caps. Previously ONE shared cap of 12 covered description +
#: benefits + salary together, which discarded 1,316 bullets across 667 real
#: posts -- one flyer listed 59 requirements and kept 12. Requirements and
#: duties genuinely run long on a dense flyer, so they get room; location and
#: benefit blocks are short by nature, and a long one means the section
#: absorbed its neighbour.
_CAPS = {
    "benefit": 20,
    "tugas": 30,
    "lokasi": 12,
    "persyaratan": 30,
    # The unclassified salvage path is capped well below a real section: it is
    # a guess, and a long guess is a worse guess.
    "unclassified": 12,
    # Paperwork lists are short by nature, and a long one means the section
    # swallowed the qualifications next to it.
    "berkas": 12,
    # A guess by construction -- see _Noise.rejects -- so it is kept small
    # enough that a wrong guess is a short paragraph, not a wall of text.
    "informasi": 6,
}



_NO_ADDRESS_RE = re.compile(
    r"tidak\s+(?:dapat\s+)?di(?:temukan|ketahui)|belum\s+(?:ada|diketahui)|"
    r"not\s+found|tidak\s+tersedia",
    re.IGNORECASE,
)

#: Looks like money or a time -- worth keeping even with no letters in it.
_AMOUNT_RE = re.compile(r"\d{2,}|\d+[.,]\d|\d+\s*[jJkK]\b|rp", re.IGNORECASE)


@dataclass
class Blocks:
    """The template sections, each already tidied and deduplicated."""

    benefit: list[str] = dc_field(default_factory=list)
    tugas: list[str] = dc_field(default_factory=list)
    lokasi: list[str] = dc_field(default_factory=list)
    persyaratan: list[str] = dc_field(default_factory=list)
    berkas: list[str] = dc_field(default_factory=list)
    informasi_tambahan: list[str] = dc_field(default_factory=list)
    alamat: Optional[str] = None
    #: True when ``tugas`` is the heading-less salvage, not a duties section.
    #: The salvage is whatever matched no heading -- banners, addresses,
    #: requirements -- so it stands in for duties only when nothing better
    #: read the post; cleaner.py drops it once the LLM has.
    tugas_from_salvage: bool = False


def _is_standalone_heading(text: str) -> bool:
    """A section heading that leaked into its own body.

    ``split_sections`` keeps the heading line when it opened the section
    inline, so "SYARAT & KETENTUAN" turns up as the first item of the block
    it introduces.

    Only an EXACT heading counts. Matching loosely used to delete real
    content: "Gaji Pokok", "Insentif" and "Bonus" are all heading words and
    all extremely common as benefit list items, so a flyer whose Benefit block
    read "Gaji Pokok / Insentif / Bonus / BPJS" lost three of its four lines.
    """
    norm = normalize(text, keep_newlines=False).strip(" .!?,:;-&/")
    return norm in _SECTION_HEADINGS


def _tidy(line: str, *, allow_amounts: bool = False) -> Optional[str]:
    """One raw line to one presentable item, or ``None`` if it is noise."""
    out = strip_emoji(_BULLET_RE.sub("", line or "")).strip(" \t.-–—•*·:;|")
    out = re.sub(r"\s{2,}", " ", out)
    if not out:
        return None

    norm = normalize(out, keep_newlines=False)
    looks_like_amount = allow_amounts and bool(_AMOUNT_RE.search(out))

    if len(out) < _MIN_BULLET_CHARS and norm not in _MEANINGFUL_SHORT and not looks_like_amount:
        return None
    if not any(c.isalpha() for c in out) and not looks_like_amount:
        # A bare number is the salary or the shift time when it sits under a
        # pay heading, and OCR debris anywhere else.
        return None
    if _is_standalone_heading(out):
        return None
    if len(out) > _MAX_BULLET_LEN:
        out = out[:_MAX_BULLET_LEN].rsplit(" ", 1)[0] + "…"
    return out


#: Banner copy, calls to action, and how-to-apply text. None of it describes
#: the work, and all of it is in the unclassified bucket because it sits under
#: no heading at all.
_NOT_BODY_RE = re.compile(
    r"we.?re\s*hiring|we\s*are\s*hiring|now\s*hiring|hiring!|open\s*(?:recruitment|hiring)"
    r"|lowongan\s*(?:kerja|pekerjaan)|dibutuhkan\s*segera|dicari\s*segera"
    r"|bergabung|gabung\s*(?:bersama|sekarang)|join\s*(?:the|us|now|our)"
    r"|^jadilah\b|jadilah\s+bagian"
    r"|kirim(?:kan)?\s*(?:cv|lamaran|berkas)|subject\s*:|cara\s*melamar"
    r"|follow\s*(?:us|kami)|swipe|klik\s*link|link\s*di\s*bio|scan\s*(?:me|here|qr)"
    r"|save\s*(?:loker|postingan)|share\s*ke|tag\s*teman"
    r"|@[\w.]+|#\w+|https?://|www\.|\.com\b|\d{9,}",
    re.IGNORECASE,
)

#: An unbroken run of capitals this long is a logo or a squashed company name
#: that OCR read without spaces ("DUPRONIAGA", "PTDUPRONIAGAINVESTAMA"), never
#: a sentence about the job.
_GLUED_CAPS_RE = re.compile(r"^[A-Z][A-Z0-9&.',-]{7,}$")


def _is_promotional(text: str) -> bool:
    """Banner copy, a call to action, or how-to-apply text.

    Rejected in EVERY section, not just the unclassified salvage. Now that a
    section only closes on an explicit heading, a genuine Benefit block often
    runs on into the slogan printed beside it -- "TAPI BERGABUNGLAH UNTUK
    MENJADI HEBAT!!!", "KIRIMCVDAN LAMARAN TERBAIKMU". None of that is a
    benefit or a duty in any flyer, so being inside a real section does not
    make it content.
    """
    if _NOT_BODY_RE.search(text):
        return True
    return bool(_GLUED_CAPS_RE.match(text.replace(" ", "")))


def _looks_like_body_content(text: str) -> bool:
    """Is this line plausibly a duty or a benefit?

    The stricter half is applied ONLY to the unclassified bucket. Text under a
    real heading was vouched for by the flyer's own structure; text that
    matched no heading was not, and taking it wholesale put slogans and logo
    fragments into Deskripsi on 23% of records.
    """
    if _is_promotional(text):
        return False
    # A real duty or benefit is a phrase. One word is a heading, a logo, or a
    # fragment of one -- unless it is a recognised short token.
    words = text.split()
    if len(words) < 2 and normalize(text, keep_newlines=False) not in _MEANINGFUL_SHORT:
        return False
    return True


def _is_flyer_chrome(text: str, chrome: frozenset[str]) -> bool:
    """A short item that is really the logo, the brand, or a map label.

    A flyer sets its own name and its address landmarks in large type all
    over the artwork, and OCR reads them in wherever they happen to fall --
    on the Dolphin flyer the requirement list came back with DOLPHIN, MITRA
    10, DELER HONDA and ANTASARI appended to it, all lifted off the little
    map in the corner. None of those is ever a requirement or a duty.

    Only short items are eligible: a real requirement line runs longer than
    a few words, and refusing to touch longer ones keeps a genuine
    "Penempatan Bandar Lampung" safe. The ceiling is four rather than two
    because a brand set on three lines of artwork ("Smart Learning Center")
    reads as three words once OCR joins them up.
    """
    if len(text.split()) > 4:
        return False
    return normalize(text, keep_newlines=False) in chrome


@dataclass(frozen=True)
class Noise:
    """Everything needed to tell content from flyer debris, built once.

    Assembled per record because three of the four signals are the record's
    own: its employer name, its job title, and the place names around it. The
    fourth, ``vocab``, is the OCR word-splitter's Indonesian wordlist, which
    is what separates a real one-word requirement ("Jujur") from an OCR
    fragment ("Cerdai", "ermo", "TINGI").
    """

    chrome: frozenset[str] = frozenset()
    company: str = ""
    title: str = ""
    vocab: frozenset[str] = frozenset()
    occupations: frozenset[str] = frozenset()

    def _is_own_name(self, text: str) -> bool:
        """The employer's own name, printed on the artwork and read back in.

        Containment rather than equality: OCR returns the logo as
        "Smart Learning Center" where the extracted company is
        "Smart Learning", and neither is a requirement.
        """
        if not self.company or len(text.split()) > 5:
            return False
        # "Memiliki motor Suzuki" names the employer and is still a criterion.
        if _REQUIREMENT_WORD_RE.search(text):
            return False
        item, company = alpha_only(text), alpha_only(self.company)
        if not item or not company or len(company) < 5:
            return False
        squashed_item, squashed_company = item.replace(" ", ""), company.replace(" ", "")
        return squashed_company in squashed_item or squashed_item in squashed_company

    def _is_bare_debris(self, text: str) -> bool:
        """A single word that carries no meaning in a list of criteria.

        Kept deliberately narrow: one-word requirements are common and real
        ("Jujur", "Disiplin", "Wanita"), so a word is only dropped when the
        wordlist does not know it at all, or when it is a heading word that
        wandered out of its heading.
        """
        words = text.split()
        if len(words) != 1:
            return False
        word = normalize(text, keep_newlines=False).strip(" .,:;-")
        if word in _BARE_WORD_NOISE:
            return True
        if word in _MEANINGFUL_SHORT or word in self.vocab:
            return False
        # "Pria/Wanita" and "Laki-laki" are one whitespace-delimited word but
        # two real ones. Judged on their parts, or a slash-joined criterion
        # reads as an unknown word and is thrown away.
        parts = [p for p in re.split(r"[^a-z]+", word) if len(p) > 1]
        if not parts:
            return bool(self.vocab)
        known = _MEANINGFUL_SHORT | self.vocab
        return bool(self.vocab) and not any(p in known for p in parts)

    def _is_bare_place(self, text: str) -> bool:
        """A place name standing on its own in a list of criteria.

        "Sungai Ana, Sintang" carries no street marker, so _pull_addresses
        cannot see it; what gives it away is that a known regency is the
        whole of it. A criterion that happens to name a place says something
        about the applicant too ("Berdomisili di Palembang & sekitarnya"),
        which is why a requirement word vetoes this.
        """
        if not self.chrome or len(text.split()) > 4:
            return False
        if _REQUIREMENT_WORD_RE.search(text):
            return False
        # Whole words only: a bare substring test lets the city "Solo" match
        # "konsolidasi" and delete a real line.
        item = f" {alpha_only(text)} "
        return any(place and f" {place} " in item for place in self.chrome)

    def _is_other_position(self, text: str) -> bool:
        """A different job's name, shouted in caps beside this one.

        A multi-position flyer prints "GURU MTK" and "GURU IPA" as headings
        over their own qualification columns; OCR appends them to whichever
        list it read first. Restricted to short ALL-CAPS items so an ordinary
        criterion that mentions a role ("Pengalaman sales menjadi nilai
        tambah") is never touched.
        """
        letters = [c for c in text if c.isalpha()]
        if not letters or not all(c.isupper() for c in letters):
            return False
        words = normalize(text, keep_newlines=False).split()
        if not 1 <= len(words) <= 3:
            return False
        return any(w in self.occupations for w in words)

    def rejects(self, text: str) -> bool:
        """Is this item flyer debris rather than content?"""
        if _is_promotional(text):
            return True
        if self.chrome and _is_flyer_chrome(text, self.chrome):
            return True
        if self._is_own_name(text):
            return True
        if self._is_bare_debris(text):
            return True
        if self.occupations and self._is_other_position(text):
            return True
        if self._is_bare_place(text):
            return True
        if _LEAD_IN_RE.match(text.strip()):
            return True
        return False


#: Marketing English, which is what a flyer's slogans are made of. A place
#: name is Indonesian or a proper noun, so these never belong to one.
_SLOGAN_WORDS = frozenset({
    "go", "beyond", "always", "on", "of", "the", "we", "are", "your", "our", "for", "with", "best",
    "more", "new", "now", "join", "team", "partner", "official", "welcome", "open", "let", "be",
    "part", "grow", "better", "dream", "big", "together", "up", "to", "and", "is", "it", "you",
    "make", "start", "next", "level", "life", "work", "career", "future", "first", "one",
})


#: The placement taxonomy, built on first use with the gazetteer the Noise
#: object already carries. Callers that have their own matcher pass it in.
_PLACEMENT: dict[frozenset, "PlacementMatcher"] = {}


def placement_matcher(places: frozenset[str]) -> "PlacementMatcher":
    """The matcher for this gazetteer, compiled once per distinct set."""
    if places not in _PLACEMENT:
        _PLACEMENT[places] = PlacementMatcher.load(places=places)
    return _PLACEMENT[places]


def keeps_as_placement(text: str, noise: "Noise",
                       matcher: "PlacementMatcher | None" = None) -> bool:
    """Does this line say WHERE the job is? See :mod:`src.cleaning.placement`."""
    return (matcher or placement_matcher(frozenset(noise.chrome))).keeps(text)


def _items(*blocks: str | None, limit: int, allow_amounts: bool = False,
            chrome: frozenset[str] = frozenset(),
            noise: "Noise | None" = None) -> list[str]:
    """Merge section bodies into one deduplicated list, order preserved."""
    seen: set[str] = set()
    out: list[str] = []
    for block in blocks:
        if not block:
            continue
        for raw in str(block).split("\n"):
            tidy = _tidy(raw, allow_amounts=allow_amounts)
            if tidy and _is_promotional(tidy):
                continue
            if chrome and tidy and _is_flyer_chrome(tidy, chrome):
                continue
            if noise and tidy and noise.rejects(tidy):
                continue
            if not tidy:
                continue
            key = _dedup_key(tidy)
            if key in seen:
                continue
            seen.add(key)
            out.append(tidy)
            if len(out) >= limit:
                return out
    return out


def _rejoin_wrapped(items: list[str]) -> list[str]:
    """Repair a line the flyer's column layout cut in half.

    "S1, D3, D4 Pendidikan atau" and "sesuai bidang terkait" are one
    requirement printed across two lines; kept apart they read as two broken
    ones.

    BOTH halves must agree: the line before ends in a conjunction AND the
    line after starts lower-case. Accepting a lower-case start on its own was
    tried and does real damage -- a two-column flyer interleaves its columns,
    so the continuation of one line usually follows a line from the OTHER
    column ("Cv. Terbaru" + "sesuai bidang terkait"). Demanding the
    conjunction costs a few genuine wraps and invents none.
    """
    out: list[str] = []
    for item in items:
        if (out and item[:1].islower()
                and _CONTINUES_RE.search(out[-1])
                and len(out[-1]) + len(item) < _MAX_BULLET_LEN):
            out[-1] = f"{out[-1]} {item}"
            continue
        out.append(item)
    return out


def _split_documents(items: list[str]) -> tuple[list[str], list[str]]:
    """Separate "bring these papers" from "be this kind of person".

    A line naming a document is only paperwork when it says nothing else:
    "Ijazah terakhir" is a berkas, "Pendidikan minimal SMA" and "Memiliki
    SIM C" are criteria that happen to mention one.
    """
    kept: list[str] = []
    docs: list[str] = []
    for item in items:
        if (len(item.split()) <= 6
                and _DOCUMENT_RE.search(item)
                and not _REQUIREMENT_WORD_RE.search(item)):
            docs.append(item)
        else:
            kept.append(item)
    return kept, docs


def _pull_addresses(items: list[str]) -> tuple[list[str], list[str]]:
    """Take street-address debris out of a list of criteria.

    The address belongs under Lokasi / Penempatan, which is where these are
    handed on to -- moved rather than deleted, because on a flyer whose
    location block has no heading this is the only place it was written.
    """
    kept: list[str] = []
    moved: list[str] = []
    for item in items:
        if _ADDRESS_HINT_RE.search(item) and not _REQUIREMENT_WORD_RE.search(item):
            moved.append(item)
        else:
            kept.append(item)
    return kept, moved


def _merge_sections(caption: str | None, ocr_text: str | None,
                     extractor: CaptionExtractor) -> dict[str, str]:
    """``split_sections`` over both sources, caption winning any overlap."""
    from_caption = extractor.split_sections(caption or "")
    # OCR keeps its own re-spacing pass; split_sections expects readable text.
    from_ocr = extractor.split_sections(repair_ocr_spacing(ocr_text or ""))
    merged = dict(from_ocr)
    for key, value in from_caption.items():
        if not value or not value.strip():
            continue
        if key == UNCLASSIFIED and from_ocr.get(key):
            # Neither source's leftovers are authoritative, so keep both
            # rather than letting the caption's hide the flyer's.
            merged[key] = value + "\n" + from_ocr[key]
        else:
            merged[key] = value
    return merged


def extract_blocks(
    caption: str | None,
    ocr_text: str | None,
    extractor: CaptionExtractor,
    *,
    record: dict | None = None,
    chrome: frozenset[str] = frozenset(),
    company: str = "",
    title: str = "",
    vocab: frozenset[str] = frozenset(),
    occupations: frozenset[str] = frozenset(),
) -> Blocks:
    """Every template section for one vacancy.

    ``record`` is the already-scraped row; its ``description`` /
    ``requirements`` / ``salary`` fields fill gaps the section split left
    empty, never overriding it.
    """
    sections = _merge_sections(caption, ocr_text, extractor)
    record = record or {}
    noise = Noise(chrome=chrome, company=company, title=title, vocab=vocab,
                  occupations=occupations)

    benefit = _items(
        sections.get("benefits"), sections.get("salary"),
        limit=_CAPS["benefit"], allow_amounts=True, noise=noise,
    )
    if not benefit:
        benefit = _items(record.get("salary"), limit=_CAPS["benefit"],
                         allow_amounts=True, noise=noise)

    tugas = _items(sections.get("description"), limit=_CAPS["tugas"], noise=noise)
    if not tugas:
        tugas = _items(record.get("description"), limit=_CAPS["tugas"], noise=noise)

    persyaratan = _items(sections.get("requirements"), limit=_CAPS["persyaratan"], noise=noise)
    if not persyaratan:
        persyaratan = _items(record.get("requirements"), limit=_CAPS["persyaratan"], noise=noise)

    # The requirements block is where a heading-less flyer dumps everything
    # that follows it, so it is unpacked in three passes before being kept:
    # wrapped lines rejoined, paperwork moved to Berkas, addresses moved to
    # Lokasi. Moved, never dropped -- each one is real content filed wrong.
    persyaratan = _rejoin_wrapped(persyaratan)
    persyaratan, berkas = _split_documents(persyaratan)
    persyaratan = _rejoin_wrapped(persyaratan)
    persyaratan, address_lines = _pull_addresses(persyaratan)
    berkas = _rejoin_wrapped(berkas)[: _CAPS["berkas"]]

    # Every branch, not just the first line: a multi-placement posting
    # ("Cabang Antasari / Cabang Kedaton / Cabang Panjang") used to keep one.
    lokasi = _items(sections.get("location_text"), limit=_CAPS["lokasi"], noise=noise)
    # Containment, not equality: OCR reads the same address twice and drops a
    # word from one of them ("...No. 7C, Sintang" / "...No.7C").
    def _already_there(candidate: str, existing: list[str]) -> bool:
        key = _dedup_key(candidate)
        return any(key in _dedup_key(line) or _dedup_key(line) in key
                   for line in existing)

    lokasi = [line for i, line in enumerate(lokasi)
              if keeps_as_placement(line, noise) and not _already_there(line, lokasi[:i])]
    for line in address_lines:
        if len(lokasi) >= _CAPS["lokasi"] or _already_there(line, lokasi):
            continue
        lokasi.append(line)

    # Unclassified text matched no heading at all, so it is the noisiest
    # source in the post -- but on a flyer with no headings whatsoever it is
    # also the only source there is. Filtered harder than a real section and
    # capped lower: taking it wholesale filled Deskripsi with banner copy and
    # logo fragments on 23% of records.
    salvaged = [line for line
                in _items(sections.get(UNCLASSIFIED), limit=_CAPS["unclassified"], noise=noise)
                if _looks_like_body_content(line)]
    tugas_from_salvage = False
    if not tugas and not persyaratan:
        # Nothing else survived, so the salvage IS the description.
        tugas, salvaged = salvaged, []
        tugas_from_salvage = bool(tugas)

    # What survives goes under its own heading above Contact Person rather
    # than into a section it does not belong to. An ALLOWLIST, not a
    # leftovers bin -- see _USEFUL_EXTRA_RE for why: the unfiltered bucket is
    # mostly aggregator disclaimers and banner fragments, and putting that on
    # a live listing makes it worse, not better.
    seen = {_dedup_key(line)
            for line in (*benefit, *tugas, *persyaratan, *lokasi, *berkas)}
    informasi_tambahan: list[str] = []
    for line in salvaged:
        key = _dedup_key(line)
        if key in seen or len(informasi_tambahan) >= _CAPS["informasi"]:
            continue
        if len(line.split()) < 3:
            continue
        if _AGGREGATOR_NOTE_RE.search(line) or _SCAM_FOOTER_RE.search(line):
            continue
        if not _USEFUL_EXTRA_RE.search(line):
            continue
        seen.add(key)
        informasi_tambahan.append(line)

    alamat = _address(sections.get("location_text"), caption, ocr_text)
    return Blocks(
        benefit=benefit, tugas=tugas, lokasi=lokasi,
        persyaratan=persyaratan, berkas=berkas,
        informasi_tambahan=informasi_tambahan, alamat=alamat,
        tugas_from_salvage=tugas_from_salvage,
    )


def _address(section_text: str | None, caption: str | None, ocr_text: str | None) -> Optional[str]:
    """The literal street address, from the LOKASI/ALAMAT section if there is
    one, otherwise the first street line anywhere in the post."""
    if section_text:
        for raw in section_text.split("\n"):
            tidy = _tidy(raw)
            if tidy and not _NO_ADDRESS_RE.search(tidy):
                return clean_field(tidy, max_len=160)
    for text in (caption, repair_ocr_spacing(ocr_text or "")):
        if not text:
            continue
        match = _STREET_RE.search(text)
        if match:
            return clean_field(match.group(1).strip(), max_len=160)
    return None
