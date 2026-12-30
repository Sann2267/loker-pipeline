"""Application email addresses → the one string the entry form accepts.

``src/extraction/contact.py`` already harvests every email it can see into
``contact_information["emails"]`` (266 of 775 records in the 2026-08-17 run).
This module does the two things that layer deliberately does not: pick *which*
address to enter when a flyer prints several, and repair the ones OCR broke.

The repairs are not guesswork — each pattern below was taken from an address
that actually appears in ``data/processed/``. Measured there: 17 of 362
addresses (4.7%) carried a damaged domain. An email is a single point of
failure for an applicant, so a wrong character costs more than a missing field;
anything still implausible after repair is dropped rather than entered.
"""

from __future__ import annotations

import re
from typing import Optional

from ..utils.text import fold_unicode

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# Words that introduce the address you are meant to write to. The closest one
# before a match wins, mirroring how src/cleaning/phone.py ranks numbers.
_CONTACT_CUES = (
    "kirim lamaran", "kirim cv", "kirim berkas", "lamaran", "email", "e-mail",
    "send cv", "send your cv", "apply", "hubungi", "cv ke", "berkas ke",
)
_CUE_WINDOW = 80

# Domain damage seen verbatim in this project's own OCR output.
_DOMAIN_FIXES = (
    (re.compile(r"@gm[ao]l[il]\.com$", re.I), "@gmail.com"),   # gmali / gmoli
    (re.compile(r"@gmoll?\.com$", re.I), "@gmail.com"),        # gmoll
    (re.compile(r"\.con$", re.I), ".com"),                     # n/m confusion
    (re.compile(r"@gmail\.co$", re.I), "@gmail.com"),
    (re.compile(r"\.co\.ld$", re.I), ".co.id"),                # l/i confusion
    (re.compile(r"\.ld$", re.I), ".id"),
    (re.compile(r"\.corn$", re.I), ".com"),                    # rn -> m
)

# A trailing Indonesian word glued to the address by a missing space —
# "KANTOR.CONTOH@GMAIL.COMATAU" appeared 6 times in one run.
_GLUED_TAIL_RE = re.compile(
    r"((?:\.com|\.co\.id|\.id|\.net|\.org))"
    r"(atau|dan|or|utk|untuk|paling|sebelum|maks|max|cp|wa|telp|hp)\b",
    re.I,
)

_VALID_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def normalize_email(raw: str | None) -> Optional[str]:
    """Lower-case, de-glue and repair one address. ``None`` if implausible."""
    if not raw:
        return None
    out = fold_unicode(raw).strip().strip(".,;:()[]<>\"'").lower()
    out = _GLUED_TAIL_RE.sub(r"\1", out)
    for pattern, replacement in _DOMAIN_FIXES:
        out = pattern.sub(replacement, out)
    if not _VALID_RE.match(out):
        return None
    local, _, domain = out.partition("@")
    # An Instagram handle misread as an address ("...@FamilyMart") has no dot
    # in its domain; _VALID_RE already requires one, but a single-letter TLD
    # or a domain with no letters is still junk.
    if len(local) < 2 or len(domain) < 4 or not any(c.isalpha() for c in domain):
        return None
    return out


def find_emails(*texts: str | None) -> list[str]:
    """Every repairable address across the texts, best candidate first."""
    scored: list[tuple[int, int, str]] = []
    seen: set[str] = set()
    for text in texts:
        if not text:
            continue
        body = fold_unicode(text)
        lowered = body.lower()
        for match in _EMAIL_RE.finditer(body):
            cleaned = normalize_email(match.group(0))
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            window = lowered[max(0, match.start() - _CUE_WINDOW): match.start()]
            # 0 = a contact cue introduces it, 1 = it just appears somewhere.
            rank = 0 if any(cue in window for cue in _CONTACT_CUES) else 1
            scored.append((rank, len(scored), cleaned))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [email for _rank, _order, email in scored]


def pick_email(*texts: str | None) -> tuple[Optional[str], list[str]]:
    """``(primary, spares)`` — the address to enter, and the rest for the audit."""
    found = find_emails(*texts)
    if not found:
        return None, []
    return found[0], found[1:]
