"""Does this candidate string actually name a job, or is it flyer chrome?

``_plausible_title`` in ``src/extraction/caption.py`` only knows how to
**reject** — empty, a stopword, starts with "untuk", every word a stopword. It
has no rule that *accepts*, so anything with a 3-letter word in it gets through.
That is why the entry-ready output carried ``Applynow``, ``Upah``,
``Yuk Bergabung Bersama Kami`` and ``Jointhealumbradine&loungeteam`` as job
titles. The company path next door already has this kind of gate
(``_COMPANY_STOPWORDS``, ``_CHROME_WORDS``, a length cap); the title path never
got one.

The design that keeps this from over-firing: **a positive signal wins outright.**
A candidate containing a known occupation term, or one of the 647 synonyms /
161 subcategory names in ``config/category_keywords.json``, is accepted without
consulting any reject rule. Only candidates with no such signal are put through
the rules below. That ordering is deliberate — over half the real titles in this
dataset fall outside the taxonomy (``Penjaga Kost Putri``, ``Tenaga Cuci
Mobil``, ``Account Executive``), and a filter that discarded those would trade
one kind of wrong output for a worse one.
"""

from __future__ import annotations

import re
from typing import Iterable, Optional

from ..utils.text import alpha_only, normalize

def _terms(block: str) -> frozenset[str]:
    """Split a pipe-and-newline separated vocabulary block into entries.

    Split on line breaks first, then on pipes. Doing it the other way round
    glues the last entry of each line to the first of the next, which is
    exactly the bug that silently disabled 27 of the terms below.
    """
    out: set[str] = set()
    for line in block.strip().splitlines():
        for term in line.split("|"):
            term = term.strip()
            if term:
                out.add(term)
    return frozenset(out)


# Marketing chrome. These are whole-candidate matches after normalisation, not
# substrings: "sales" must never be rejected for containing "ales".
_CTA_PHRASES = _terms("""
apply now|applynow|apply|daftar sekarang|daftar|buruan daftar|buruan|segera daftar
join our team|join the team|join us|joinourteam|join now|join|jointeam
yuk bergabung|yuk bergabung bersama kami|ayo bergabung|bergabung bersama kami
mari bergabung|segera bergabung|gabung sekarang|gabung bersama kami
we are hiring|were hiring|now hiring|hiring|we re hiring
open recruitment|open rekrutmen|rekrutmen terbuka|lowongan terbuka
kesempatan berkarir|kesempatan berkarier|karir bersama kami|raih karirmu
scan me|scan qr|klik link di bio|link di bio|cek bio|info lebih lanjut
send your cv|kirim cv sekarang|swipe|geser|tap|klik disini|klik di sini
""")

# Flyer section headings. A heading is not a vacancy: "Upah" is the pay
# section, not a job called "Upah".
_SECTION_HEADINGS = _terms("""
upah|gaji|gaji pokok|penghasilan|thp|take home pay|salary|benefit|benefits
tunjangan|fasilitas|kompensasi|insentif|bonus
kualifikasi|persyaratan|syarat|syarat dan ketentuan|ketentuan|kriteria
requirement|requirements|qualification|qualifications
deskripsi|deskripsi pekerjaan|job desc|jobdesc|job description|tugas
tanggung jawab|uraian tugas|responsibilities
alamat|lokasi|lokasi kerja|penempatan|area penempatan|domisili
jam kerja|hari kerja|waktu kerja|shift
cara melamar|cara mendaftar|pendaftaran|kirim lamaran|kirim cv|berkas
deadline|batas waktu|batas akhir|informasi|info|catatan|keterangan
pekerjaan|posisi|jabatan|divisi|bagian|departemen
""")

# The anti-scam footer nearly every Indonesian aggregator appends. It contains
# "lowongan kerja", so the headline regex happily captures its tail.
_SCAM_FOOTER_RE = re.compile(
    r"tidak\s+pernah\s+memungut|tidak\s+dipungut|memungut\s+biaya|dipungut\s+biaya|"
    r"hati\s*-?\s*hati\s+penipuan|waspada\s+penipuan|modus\s+penipuan|"
    r"gratis\s+tidak\s+dipungut|no\s+charge|free\s+of\s+charge",
    re.IGNORECASE,
)

# Sentence connectors. A job title is a noun phrase; these signal running prose
# ("Pengalaman Sebagai Sales Menjadi Nilai Plus", "Menarik Yang Siap Diisi").
_PROSE_WORDS = _terms("""
yang|untuk|dengan|adalah|menjadi|siap|ingin|akan|dapat|bisa|harus|wajib|jika
kalau|karena|supaya|agar|serta|atau|dalam|pada|dari|oleh|kepada|bagi|tanpa
sudah|belum|masih|sedang|telah|juga|hanya|saja|lebih|paling|sangat|kami|kamu
anda|kita|mereka|ini|itu|tersebut|berikut|diisi|dibuka|dicari|dibutuhkan
""")

# Applicant attributes, not roles. On a flyer these sit immediately under the
# "WE ARE HIRING" banner as often as the job title does, so the line-scanning
# passes hit them constantly ("APPLYNOW!" rejected -> next line "Pria").
_ATTRIBUTE_WORDS = _terms("""
pria|wanita|perempuan|laki laki|lakilaki|pria wanita|pria/wanita|cowok|cewek
usia|umur|maksimal|minimal|maks|min|tahun|thn|th
jujur|disiplin|rajin|ulet|teliti|sehat|ramah|sopan|amanah|tekun|loyal
berpengalaman|pengalaman|fresh graduate|freshgraduate|lulusan|pendidikan
domisili|berdomisili|penampilan|berpenampilan|menarik|komunikatif
sim a|sim c|kendaraan|motor|mobil|bersedia|mampu|siap kerja|full time|part time
muslim|muslimah|single|belum menikah|sudah menikah
""")

# Education levels, printed on their own on many flyers ("S1 Staff & D3/D4").
_EDUCATION_ONLY_RE = re.compile(
    r"^(?:s[123]|d[1234]|sma|smk|smp|slta|sltp|mts|man|sd|sarjana|diploma|"
    r"sederajat|staff?|semua\s+jurusan|min|minimal|maks|maksimal|umum|"
    r"[/&,.\s\-]|jurusan)+$",
    re.IGNORECASE,
)

#: A single unbroken alphabetic run this long is OCR glue, not a job title
#: ("Jointhealumbradine", "Officialteamwcc"). Real Indonesian job titles top
#: out well below this ("Administrasi" is 12, "Pramuniaga" is 10).
_MAX_GLUED_RUN = 15

#: More words than this and it is a sentence, not a title. The longest genuine
#: title in this dataset is "Asisten Rumah Tangga & Pengasuh Anak" (6 words).
_MAX_TITLE_WORDS = 8


def _phrases(candidate: str) -> set[str]:
    """Normalised whole-string and punctuation-split forms to test against."""
    norm = normalize(candidate, keep_newlines=False).strip(" .!?,:;-")
    out = {norm, alpha_only(candidate)}
    # "APPLYNOW!" and "Apply Now" must both hit the same entry, and a slashed
    # pair ("Waiter/Waitress") must not be judged as one long unknown word.
    for part in re.split(r"[/|,&+–—-]+", norm):
        part = part.strip()
        if part:
            out.add(part)
    return {p for p in out if p}


def has_occupation_signal(
    candidate: str, occupations: Iterable[str], taxonomy_terms: Iterable[str]
) -> bool:
    """True when the candidate names a role we already recognise.

    Checked BEFORE any reject rule — see the module docstring for why.
    """
    haystack = f" {alpha_only(candidate)} "
    for term in list(occupations) + list(taxonomy_terms):
        term = (term or "").strip().lower()
        if len(term) < 3:
            continue
        if f" {term} " in haystack:
            return True
    return False


#: Strings that are never a job title however plausible they look. Every entry
#: below was observed as a real judul_pekerjaan in the 2026-08-24 run, where
#: roughly a third of all "Lainnya/Lainnya" rows turned out not to be a
#: taxonomy gap at all -- the title itself was never a job.
_NOT_A_TITLE_EXACT = {
    "recruitment", "rekrutmen", "open position", "open recruitment", "posisi",
    "lowongan", "loker", "karyawati", "karyawan", "melayani", "sosial",
    "service office", "info loker", "open hiring",
    # Banner text and bare OCR fragments that reached the title slot in the
    # 2026-08-24 run. Bare "crew"/"staff" are here because alone they name no
    # role -- "Crew Kitchen" and "Staff Gudang" still pass, since only the
    # exact one-word string is rejected.
    "dibutuhkan", "dibutuhkan segera", "dicari", "dicari segera", "weare",
    "we are hiring", "wearehiring", "hiring", "tenaga", "outlet", "growth",
    "kami", "tim", "team", "crew", "staff", "staf",
}

#: The same thing in prefix form.
#:   update:/hari  - aggregator date headers reposted daily
#:                   ("Update: Kamis, 20 Agustus 2026" appeared 8 times)
#:   ayo/yuk/...   - calls to action ("Bergabunglah Bersama Kami")
#:   pt/cv/ud      - the employer, which belongs in perusahaan
#:   seluruh       - a coverage area ("Seluruh Papua", 11 times)
#:   pendidikan/.. - a requirement line the title pass landed on
_NOT_A_TITLE_PREFIX_RE = re.compile(
    r"^(?:update\s*[:-]"
    r"|(?:senin|selasa|rabu|kamis|jumat|sabtu|minggu)\s*[,:]"
    r"|ayo\b|yuk\b|mari\b|bergabung|gabung\b|join\s|jointhe"
    r"|punya\s+passion|buatmu\b|kesempatan\b"
    r"|pt[\s.]|cv[\s.]|ud[\s.]"
    r"|seluruh\b|produk\s*:"
    r"|pendidikan\b|laki[\s-]*laki\b|bahasa\s|usia\b|tinggi\s+badan"
    r"|pengalaman\b|berpengalaman\b|min(?:imal)?\s|maks(?:imal)?\s"
    r"|image\s*\d|slide\s*\d"
    r"|yang\s|suka\s|memiliki\s|mampu\s|bersedia\s|siap\s|terbiasa\s"
    # "Dengan subject(Nama Pelamar-Perawat)" is how to label the email, not
    # the job -- the role is inside the brackets, not the line itself.
    r"|dengan\s+subject|subject\s*[:(]|nama\s+pelamar"
    # English marketing copy on a flyer ("Having the perfect timing",
    # "Looking for a new talent"). Never how an Indonesian vacancy is titled.
    r"|having\s|looking\s+for|we\s+are\s+looking|join\s+our|be\s+part)",
    re.IGNORECASE,
)

#: A company suffix at the END means the whole string is the employer.
_COMPANY_SUFFIX_RE = re.compile(
    r"\b(?:group|tbk|persero)\s*\.?$", re.IGNORECASE
)


def hard_rejection_reason(candidate: str) -> Optional[str]:
    """Rejections that hold even when the text contains a known job word.

    "S1 Staff & D3/D4" carries the word "staff" and so produces an occupation
    signal, but it is an education requirement printed as one line. Same for an
    attribute line like "Khusus Perempuan". These are checked BEFORE the
    positive signal, unlike the rules in :func:`rejection_reason`, which only
    apply when nothing recognised was found.
    """
    if not candidate or not candidate.strip():
        return "kosong"
    if "#" in candidate or "@" in candidate:
        return "hashtag/handle, bukan nama jabatan"

    norm = normalize(candidate, keep_newlines=False).strip(" .!?,:;-")
    if _SCAM_FOOTER_RE.search(norm):
        return "boilerplate anti-penipuan"
    if _EDUCATION_ONLY_RE.match(norm.strip()):
        return "syarat pendidikan, bukan nama jabatan"
    stripped = norm.strip()
    if stripped in _NOT_A_TITLE_EXACT:
        return "kata umum/heading, bukan nama jabatan"
    if _NOT_A_TITLE_PREFIX_RE.match(stripped):
        return "tanggal/ajakan/perusahaan/syarat, bukan nama jabatan"
    if _COMPANY_SUFFIX_RE.search(stripped):
        return "nama perusahaan, bukan nama jabatan"

    words = [w for w in re.split(r"[^\w]+", norm) if w]
    # "Khusus Perempuan", "Maksimal 30 Tahun": drop the modifier words and see
    # whether anything but an applicant attribute is left.
    core = [w for w in words if w not in {"khusus", "hanya", "diutamakan", "untuk"}]
    if core and all(w in _ATTRIBUTE_WORDS or w.isdigit() for w in core):
        return "syarat/atribut pelamar, bukan nama jabatan"
    return None


def rejection_reason(
    candidate: str,
    *,
    location_names: Iterable[str] = (),
    known_words: Iterable[str] = (),
) -> Optional[str]:
    """Why this candidate is not a job title, or ``None`` if it might be one.

    Only consulted for candidates that produced no occupation signal.
    """
    if not candidate or not candidate.strip():
        return "kosong"

    norm = normalize(candidate, keep_newlines=False).strip(" .!?,:;-")
    squashed = re.sub(r"[^a-z0-9]", "", alpha_only(candidate))
    forms = _phrases(candidate)

    # A hashtag or @handle is aggregator chrome, never the role.
    if "#" in candidate or "@" in candidate:
        return "hashtag/handle, bukan nama jabatan"
    if forms & _CTA_PHRASES:
        return "ajakan/CTA, bukan nama jabatan"
    if forms & _SECTION_HEADINGS:
        return "judul bagian flyer, bukan nama jabatan"
    if _SCAM_FOOTER_RE.search(norm):
        return "boilerplate anti-penipuan"
    if _EDUCATION_ONLY_RE.match(norm.strip()):
        return "syarat pendidikan, bukan nama jabatan"
    stripped = norm.strip()
    if stripped in _NOT_A_TITLE_EXACT:
        return "kata umum/heading, bukan nama jabatan"
    if _NOT_A_TITLE_PREFIX_RE.match(stripped):
        return "tanggal/ajakan/perusahaan/syarat, bukan nama jabatan"
    if _COMPANY_SUFFIX_RE.search(stripped):
        return "nama perusahaan, bukan nama jabatan"

    if squashed and squashed in {re.sub(r"[^a-z0-9]", "", n) for n in location_names}:
        return "nama tempat, bukan nama jabatan"

    words = [w for w in re.split(r"[^\w]+", norm) if w]
    if not words:
        return "tidak ada kata yang terbaca"

    # Digits-only or near-enough ("000", "2 3 5") - an OCR fragment of a price
    # or phone block, never a role.
    letters = sum(c.isalpha() for c in norm)
    if letters < 3:
        return "tidak ada huruf yang cukup, kemungkinan pecahan OCR"

    if forms & _ATTRIBUTE_WORDS or all(w in _ATTRIBUTE_WORDS for w in words):
        return "syarat/atribut pelamar, bukan nama jabatan"

    if len(words) > _MAX_TITLE_WORDS:
        return f"terlalu panjang ({len(words)} kata), kemungkinan kalimat"
    # Short prose fragments too ("Yang Dicari", "Yang Serius Ingin"): if every
    # word is a connector there is no noun left to be a job title.
    if all(w in _PROSE_WORDS for w in words):
        return "potongan kalimat, bukan nama jabatan"
    if len(words) >= 4 and sum(w in _PROSE_WORDS for w in words) >= 2:
        return "potongan kalimat, bukan nama jabatan"

    # OCR glue: one very long run with no internal space. Checked against the
    # vocabulary so a genuine long compound is not thrown away.
    vocab = set(known_words)
    for word in words:
        if len(word) >= _MAX_GLUED_RUN and word not in vocab:
            return f"kata menempel/OCR rusak ({word[:28]})"

    return None
