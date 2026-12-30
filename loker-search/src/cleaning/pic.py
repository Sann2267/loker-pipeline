"""The contact person's name, when the post actually gives one.

The downstream entry form has a required "Nama PIC" field, but a flyer very
often prints only a number. So this looks for the three shapes that do carry
a name and returns ``None`` rather than guessing when none of them is present
-- the caller decides what to put in the form instead.

Recognised shapes, all seen in real posts:

* an honorific and a name -- "Hubungi Ibu Sari", "CP Pak Joko"
* a name in brackets beside a number -- "0812xxxx (Budi)"
* an account-holder marker -- "0812xxxx a.n. Andi Wijaya"

Deliberately NOT recognised: a bare capitalised word near a phone number.
On a flyer that is far more often the company, the street or the city than a
person, and a wrong name is worse than no name.
"""

from __future__ import annotations

import re
from typing import Optional

from ..utils.text import fold_unicode, strip_emoji

#: Indonesian honorifics. "Sdr"/"Sdri" appear on formal postings, "Mba"/"Mas"
#: on informal ones.
_HONORIFICS = (
    "bapak", "bpk", "pak", "ibu", "bu", "mbak", "mba", "mas",
    "sdr", "sdri", "kak", "ka",
)

#: A plausible given name: capitalised, no digits, 2-20 characters. Up to
#: three of them, so "Andi Wijaya Kusuma" survives but a sentence does not.
_NAME = r"[A-Z][a-z'’.-]{1,19}(?:\s+[A-Z][a-z'’.-]{1,19}){0,2}"

# The case-insensitive flag is scoped to the marker words ONLY. Applying it to
# the whole pattern also makes _NAME's [A-Z] match lower case, which turned
# "@lokerbandung" into the name "Dung" (the "an" of "bandung" read as the
# a.n. marker) and "Jl. Antasari" into "Tasari".
_HONORIFIC_RE = re.compile(
    r"(?<!\w)(?i:" + "|".join(_HONORIFICS) + r")\.?\s+(" + _NAME + r")"
)
_BRACKET_RE = re.compile(r"\d{6,}\s*[\(\[]\s*(" + _NAME + r")\s*[\)\]]")
# Both guards matter: (?<!\w) stops the marker matching the "an" inside
# another word, (?!\w) stops it running into one.
_ACCOUNT_NAME_RE = re.compile(
    r"(?<!\w)(?i:a[./]?n[./]?|atas\s+nama)(?!\w)\s*[:\-]?\s*(" + _NAME + r")"
)

#: Words that match the name shape but are never a person. Mostly flyer
#: furniture that sits right where a name would.
_NOT_A_NAME = {
    "hrd", "admin", "kami", "sini", "sekarang", "segera", "langsung",
    "melalui", "via", "ke", "di", "dan", "atau", "no", "nomor", "wa",
    "whatsapp", "telepon", "telp", "hp", "kontak", "contact", "person",
    "cp", "info", "informasi", "lamaran", "cv", "berkas", "email",
    "lowongan", "loker", "kerja", "gaji", "alamat", "lokasi", "jalan",
    "toko", "cabang", "kantor", "perusahaan", "bagian", "staff", "staf",
    "recruitment", "rekrutmen", "hubungi", "daftar", "apply",
    "senin", "selasa", "rabu", "kamis", "jumat", "sabtu", "minggu",
    # "(chat only)" sits in brackets right where a name would.
    "chat", "only", "chatonly", "call", "sms", "telp", "aktif", "jam",
    "online", "offline", "fast", "respon", "response", "bisa", "hanya",
}


def _clean(candidate: str | None) -> Optional[str]:
    if not candidate:
        return None
    name = " ".join(candidate.split()).strip(" .,-")
    if not name or any(ch.isdigit() for ch in name):
        return None
    words = name.split()
    if not words or len(name) < 3:
        return None
    # Reject if ANY word is furniture: "Hubungi Kami" and "Kirim Lamaran"
    # both match the shape otherwise.
    if any(w.lower().strip(".") in _NOT_A_NAME for w in words):
        return None
    return name.title()


def extract_pic_name(*texts: str | None) -> Optional[str]:
    """The contact person's name, or ``None`` if the post never names one."""
    for text in texts:
        if not text:
            continue
        cleaned = strip_emoji(fold_unicode(text))
        # Brackets beside a number are the least ambiguous, so try them first,
        # then the account-holder marker, then a bare honorific.
        for pattern in (_BRACKET_RE, _ACCOUNT_NAME_RE, _HONORIFIC_RE):
            for match in pattern.finditer(cleaned):
                name = _clean(match.group(1))
                if name:
                    return name
    return None
