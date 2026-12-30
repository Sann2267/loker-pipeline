"""Indonesian mobile numbers → the single shape the entry form accepts: ``08…``.

``src/extraction/contact.py`` already harvests phone numbers, but it normalises
to ``+62…`` for dedup and keeps every hit. Data entry needs the opposite: one
number, in local ``08`` form, digits only. This module does that conversion and
— the part that matters on real data — decides *which* number to pick when a
flyer prints three of them.

Two OCR-specific quirks are handled here and nowhere else:

* a leading zero recognised as the letter ``O`` (``O812…``), and
* numbers glued to their label (``TELP:082150865526``), which the candidate
  pattern tolerates because it never requires whitespace.
"""

from __future__ import annotations

import re
from typing import Optional

from ..utils.text import fold_unicode

# Words that introduce the number you are actually meant to call. The closest
# one before a match decides which number wins when a flyer lists several.
_CONTACT_CUES = (
    "kirim lamaran", "kirim cv", "hubungi", "whatsapp", "wa", "telp", "telpon",
    "telepon", "tlp", "hp", "cp", "call", "narahubung", "info", "daftar",
    "admin", "hrd", "contact", "kontak",
)
_CUE_WINDOW = 60

# Leading token: +62 / 62 / 0, plus the OCR misread of that 0 as O.
# Separators are permissive (space, dot, dash, brackets) because flyers write
# 0812-3456-7890, 0812 3456 7890 and 0812.3456.7890 interchangeably. A letter
# always terminates the run, so a number never bleeds into the next line.
_CANDIDATE_RE = re.compile(
    r"(?<![\w+])(?:\+?62|[0Oo])[\s.\-–()]*8(?:[\s.\-–()]*\d){7,12}"
)


# Operator prefixes actually assigned to Indonesian mobiles (national number,
# no leading 0). 0871-, 0800-, 0890- etc. are not phones: WhatsApp answers
# "tidak terdaftar" (seen 2026-11-11 on a caption typo "08715283957").
_MOBILE_PREFIXES = frozenset(
    ["811", "812", "813", "814", "815", "816", "817", "818", "819",
     "821", "822", "823", "828", "831", "832", "833", "838",
     "851", "852", "853", "855", "856", "857", "858", "859", "868",
     "877", "878", "881", "882", "883", "884", "885", "886", "887", "888", "889",
     "895", "896", "897", "898", "899"])
# Words that introduce a sample number in "how to apply" instructions:
# "Contoh : SPG/B Galeria Bali _ Jovita 081234567890_LokerBali".
_EXAMPLE_CUE_RE = re.compile(r"(contoh|misal|example|cth|e\.g)\W", re.I)


def is_mobile(national: str) -> bool:
    """National number without the 0 (``812…``) on a real operator prefix."""
    return national[:3] in _MOBILE_PREFIXES


def normalize_phone(raw: str | None) -> Optional[str]:
    """``+6281234567890`` / ``0812-3456-7890`` / ``O812…`` → ``081234567890``.

    Returns ``None`` for anything that is not a plausible Indonesian mobile —
    a landline (``0721…``), a truncated number, or a date that happened to look
    like one. Silence is the right answer; a wrong number wastes an application.
    """
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw.replace("O", "0").replace("o", "0"))
    if digits.startswith("62"):
        rest = digits[2:]
        # "+620812…" is written often enough to be worth collapsing.
        digits = "0" + (rest[1:] if rest.startswith("0") else rest)
    elif digits.startswith("8"):
        digits = "0" + digits
    if not digits.startswith("08") or not (10 <= len(digits) <= 14):
        return None
    if not is_mobile(digits[1:]):
        return None
    return digits


def _cue_rank(lowered: str, start: int) -> int:
    """Distance from ``start`` back to the nearest contact cue, or a large number."""
    window = lowered[max(0, start - _CUE_WINDOW):start]
    best = 10_000
    for cue in _CONTACT_CUES:
        idx = window.rfind(cue)
        if idx >= 0:
            best = min(best, len(window) - idx)
    return best


def find_phones(*texts: str | None) -> list[str]:
    """Every distinct mobile number in ``texts``, best candidate first.

    Ranking is by proximity to a contact cue, then by order of appearance — the
    number under "Kirim lamaran ke" beats the one in the shop's address line.
    """
    scored: list[tuple[int, int, str]] = []
    seen: set[str] = set()
    order = 0

    for text in texts:
        if not text:
            continue
        # Match the text AS WRITTEN: the OCR space-repair pass splits digit runs
        # and would shred exactly what we are looking for.
        body = fold_unicode(text)
        lowered = body.lower()
        for match in _CANDIDATE_RE.finditer(body):
            number = normalize_phone(match.group(0))
            if not number or number in seen:
                continue
            if _EXAMPLE_CUE_RE.search(lowered[max(0, match.start() - 50):match.start()]):
                continue
            seen.add(number)
            scored.append((_cue_rank(lowered, match.start()), order, number))
            order += 1

    scored.sort(key=lambda item: (item[0], item[1]))
    return [number for _, _, number in scored]


def pick_phone(*texts: str | None) -> tuple[Optional[str], list[str]]:
    """``(primary, spares)`` — the number to enter, and the rest for the audit file."""
    numbers = find_phones(*texts)
    if not numbers:
        return None, []
    return numbers[0], numbers[1:]
