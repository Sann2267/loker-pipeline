"""Indonesian date reading, and the deadline rule the entry form needs.

Two jobs:

1. **Read a date the way a flyer writes it** — ``20 Agustus 2026``, ``20 Agt
   2026``, ``20/08/2026``, ``11-14 Agustus`` (a range: the *last* day is the
   deadline), sometimes with the year left off, sometimes in English because the
   hotel chains write their flyers that way.

2. **Decide the deadline.** An explicit "Batas pengiriman" wins. When there is
   none — the common case — the deadline is *publish date + 1 month*, clamped at
   the end of the month so ``31 Januari`` yields ``28/29 Februari`` rather than
   overflowing into March.

``dateutil.relativedelta`` would give the clamp for free, but it is not a
dependency of this project and this is the only place that needs it, so
:func:`add_months` implements the clamp directly.
"""

from __future__ import annotations

import calendar
import datetime as _dt
import re
from typing import Iterable, Optional

from ..utils.dates import get_zone, parse_date
from ..utils.text import repair_ocr_spacing

_MONTHS: dict[str, int] = {
    "januari": 1, "jan": 1, "january": 1,
    "februari": 2, "pebruari": 2, "feb": 2, "febr": 2, "february": 2,
    "maret": 3, "mar": 3, "mrt": 3, "march": 3,
    "april": 4, "apr": 4,
    "mei": 5, "may": 5,
    "juni": 6, "jun": 6, "june": 6,
    "juli": 7, "jul": 7, "july": 7,
    "agustus": 8, "agust": 8, "agst": 8, "agt": 8, "ags": 8, "agu": 8,
    "aug": 8, "august": 8,
    "september": 9, "sept": 9, "sep": 9,
    "oktober": 10, "okt": 10, "october": 10, "oct": 10,
    "november": 11, "nov": 11, "nop": 11, "nopember": 11,
    "desember": 12, "des": 12, "december": 12, "dec": 12,
}
# Longest first so "agustus" is tried before "agu" — otherwise the short alias
# wins and leaves "stus" behind.
_MONTH_ALT = "|".join(sorted((re.escape(m) for m in _MONTHS), key=len, reverse=True))

# A date range: "11-14 Agustus 2026". The deadline is the END of the range.
_RANGE_RE = re.compile(
    rf"(\d{{1,2}})\s*[-–—]\s*(\d{{1,2}})\s*({_MONTH_ALT})\.?\s*(\d{{4}})?", re.IGNORECASE
)
_DAY_MONTH_RE = re.compile(
    rf"(\d{{1,2}})\s*({_MONTH_ALT})\.?\s*(\d{{4}})?", re.IGNORECASE
)
_MONTH_DAY_RE = re.compile(
    rf"({_MONTH_ALT})\.?\s*(\d{{1,2}})(?:st|nd|rd|th)?,?\s*(\d{{4}})", re.IGNORECASE
)
_NUMERIC_RE = re.compile(r"(\d{1,2})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{4}|\d{2})(?!\d)")

# Phrases that introduce a closing date, most specific first. Matched as plain
# substrings, NOT word-bounded: OCR routinely glues them
# ("BATASPENDAFTARAN", "LAMARANSEBELUM") and a word boundary would miss those.
_DEADLINE_MARKERS: tuple[str, ...] = (
    "batas pengiriman", "batas kirim lamaran", "batas kirim", "batas lamaran",
    "batas pendaftaran", "batas pengumpulan", "batas akhir", "batas waktu",
    "batas pemberkasan", "bataspengiriman", "batas",
    "submission deadline", "deadline", "closing date",
    "terakhir pendaftaran", "pendaftaran terakhir", "terakhir pengumpulan",
    "pendaftaran ditutup", "ditutup tanggal", "ditutup pada", "ditutup",
    "paling lambat", "selambat lambatnya", "selambat-lambatnya",
    "lamar sebelum", "kirim lamaran sebelum", "apply before", "sebelum tanggal",
    "berlaku sampai", "sampai dengan", "sampai tanggal", "hingga tanggal", "s/d",
    "sebelum",
)
_MARKER_WINDOW = 90


class DateReadError(ValueError):
    """A record carried a publish timestamp that cannot be read. Fail loud."""


def add_months(day: _dt.date, months: int = 1) -> _dt.date:
    """Shift by whole months, clamping to the last valid day of the target month.

    ``2026-01-31 + 1`` → ``2026-02-28``; on a leap year, ``2028-02-29``. The
    clamp is the point: a naive ``day=31`` would raise, and rolling over into
    March would quietly move a deadline by three days.
    """
    total = day.month - 1 + months
    year = day.year + total // 12
    month = total % 12 + 1
    return _dt.date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def publish_date(record: dict, tz_name: str = "Asia/Jakarta") -> _dt.date:
    """Local calendar date of ``published_at_local`` (falling back to ``published_at``)."""
    for field in ("published_at_local", "published_at"):
        raw = record.get(field)
        if not raw:
            continue
        parsed = parse_date(raw, tz_name)
        if parsed is not None:
            return parsed.astimezone(get_zone(tz_name)).date()
    raise DateReadError(
        f"record {record.get('post_url') or record.get('post_id')!r} has no readable publish time"
    )


def _build(day: int, month: int, year: Optional[int], reference: _dt.date) -> Optional[_dt.date]:
    """Assemble a date, inferring a missing year and rejecting implausible ones."""
    if not (1 <= month <= 12):
        return None
    if year is None:
        # No year printed: assume the nearest sensible one. A flyer published in
        # December that says "5 Januari" means next January.
        for candidate_year in (reference.year, reference.year + 1):
            try:
                candidate = _dt.date(candidate_year, month, day)
            except ValueError:
                return None
            if candidate >= reference - _dt.timedelta(days=45):
                return candidate
        return None
    if year < 100:
        year += 2000
    # A deadline far outside the posting year is OCR noise, not a date.
    if not (reference.year - 1 <= year <= reference.year + 2):
        return None
    try:
        return _dt.date(year, month, day)
    except ValueError:
        return None


def _match_range(m: re.Match[str], reference: _dt.date) -> Optional[_dt.date]:
    month = _MONTHS[m.group(3).lower()]
    year = int(m.group(4)) if m.group(4) else None
    # The end of the range is the last day you may apply.
    return _build(int(m.group(2)), month, year, reference)


def _match_day_month(m: re.Match[str], reference: _dt.date) -> Optional[_dt.date]:
    month = _MONTHS[m.group(2).lower()]
    year = int(m.group(3)) if m.group(3) else None
    return _build(int(m.group(1)), month, year, reference)


def _match_month_day(m: re.Match[str], reference: _dt.date) -> Optional[_dt.date]:
    month = _MONTHS[m.group(1).lower()]
    return _build(int(m.group(2)), month, int(m.group(3)), reference)


def _match_numeric(m: re.Match[str], reference: _dt.date) -> Optional[_dt.date]:
    day, month = int(m.group(1)), int(m.group(2))
    if month > 12 and day <= 12:
        day, month = month, day  # someone wrote it US-style
    return _build(day, month, int(m.group(3)), reference)


_PATTERNS = (
    (_RANGE_RE, _match_range),
    (_DAY_MONTH_RE, _match_day_month),
    (_MONTH_DAY_RE, _match_month_day),
    (_NUMERIC_RE, _match_numeric),
)


def parse_first_date(text: str | None, reference: _dt.date) -> Optional[_dt.date]:
    """First readable date in ``text``.

    ``reference`` supplies the year when the text omits it and bounds what counts
    as plausible. Patterns compete on position, so ``11-14 Agustus`` is read as
    the range it is rather than as the bare ``14 Agustus`` inside it.
    """
    if not text:
        return None
    best: Optional[tuple[int, int, _dt.date]] = None
    for rank, (pattern, builder) in enumerate(_PATTERNS):
        for match in pattern.finditer(text):
            try:
                value = builder(match, reference)
            except (KeyError, ValueError):
                continue
            if value is None:
                continue
            key = (match.start(), rank, value)
            if best is None or key[:2] < best[:2]:
                best = key
            break  # first valid hit per pattern is enough; position decides
    return best[2] if best else None


def find_explicit_deadline(
    text: str | None, reference: _dt.date
) -> Optional[tuple[_dt.date, str]]:
    """``(deadline, marker)`` for the first closing-date phrase followed by a date."""
    if not text:
        return None
    lowered = repair_ocr_spacing(text).lower()
    best: Optional[tuple[int, int, _dt.date, str]] = None
    for priority, marker in enumerate(_DEADLINE_MARKERS):
        start = lowered.find(marker)
        while start >= 0:
            window = lowered[start + len(marker): start + len(marker) + _MARKER_WINDOW]
            found = parse_first_date(window, reference)
            if found is not None:
                candidate = (priority, start, found, marker)
                if best is None or candidate[:2] < best[:2]:
                    best = candidate
                break
            start = lowered.find(marker, start + 1)
    if best is None:
        return None
    return best[2], best[3]


def resolve_deadline(
    texts: Iterable[str | None], published: _dt.date
) -> tuple[_dt.date, str]:
    """``(deadline, source)`` where source is ``explicit:<marker>`` or ``publish+1m``."""
    for text in texts:
        hit = find_explicit_deadline(text, published)
        if hit is not None:
            return hit[0], f"explicit:{hit[1]}"
    return add_months(published, 1), "publish+1m"


def format_date(day: _dt.date | None) -> Optional[str]:
    """``DD-MM-YYYY`` — the shape the entry form expects."""
    return day.strftime("%d-%m-%Y") if day else None
