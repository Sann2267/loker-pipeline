"""Timestamp normalisation and date-range filtering.

Timezone policy for the whole project:

* **Input** — `start_date` / `end_date` are ABSOLUTE calendar dates interpreted in
  the configured zone (default ``Asia/Jakarta``). ``"2026-08-07"`` means
  ``2026-08-07 00:00:00+07:00``, and ``end_date`` is INCLUSIVE of the whole day
  (``2026-08-07`` → up to ``2026-08-07 23:59:59+07:00``). It never means
  "N days ago"; re-running a month later starts at the same instant.
* **Internal** — everything is a timezone-aware ``datetime`` in UTC.
* **Output** — ``published_at`` is UTC ISO-8601 with a ``Z`` suffix (per
  ``.ai/conventions/dataset-envelope.md``); ``published_at_local`` carries the
  same instant rendered in the configured zone for human readers.
"""

from __future__ import annotations

import datetime as _dt
from typing import Optional
from zoneinfo import ZoneInfo

UTC = _dt.timezone.utc

# Formats accepted for start_date / end_date, in order of preference.
_ACCEPTED_FORMATS = (
    "%Y-%m-%d",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d",
    "%d-%m-%Y",
    "%d/%m/%Y",
)


class InvalidDateError(ValueError):
    """A configured date could not be parsed. Fail loud — never silently default."""


def get_zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except Exception as exc:  # unknown zone name is a config bug, not a data issue
        raise InvalidDateError(f"Unknown timezone {tz_name!r}: {exc}") from exc


def parse_date(
    value: str | _dt.date | _dt.datetime | None,
    tz_name: str = "Asia/Jakarta",
    *,
    end_of_day: bool = False,
) -> Optional[_dt.datetime]:
    """Parse a configured date into an aware UTC datetime.

    ``None``, ``""``, ``"now"`` and ``"today"`` resolve to *now* in ``tz_name``.
    ``end_of_day`` pushes a bare date to 23:59:59.999999 of that day, which is
    what makes ``end_date`` inclusive.
    """
    if value is None:
        return _now_utc()

    if isinstance(value, _dt.datetime):
        aware = value if value.tzinfo else value.replace(tzinfo=get_zone(tz_name))
        return aware.astimezone(UTC)

    if isinstance(value, _dt.date):
        t = _dt.time(23, 59, 59, 999999) if end_of_day else _dt.time(0, 0, 0)
        return _dt.datetime.combine(value, t, tzinfo=get_zone(tz_name)).astimezone(UTC)

    text = str(value).strip()
    if text.lower() in {"", "now", "today", "null", "none"}:
        return _now_utc()

    zone = get_zone(tz_name)
    for fmt in _ACCEPTED_FORMATS:
        try:
            naive = _dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
        # A bare date carries no time component -> apply the day boundary.
        if fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%d/%m/%Y") and end_of_day:
            naive = naive.replace(hour=23, minute=59, second=59, microsecond=999999)
        return naive.replace(tzinfo=zone).astimezone(UTC)

    # Last resort: ISO-8601 with offset, e.g. "2026-08-07T00:00:00+07:00"
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise InvalidDateError(
            f"Cannot parse date {value!r}. Accepted: {', '.join(_ACCEPTED_FORMATS)} or ISO-8601."
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(UTC)


def _now_utc() -> _dt.datetime:
    return _dt.datetime.now(UTC)


def from_unix(ts: int | float | None) -> Optional[_dt.datetime]:
    """Instagram's ``taken_at`` is a Unix second-precision UTC timestamp."""
    if ts is None:
        return None
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return None
    # Guard against millisecond timestamps and obvious garbage.
    if value > 1e12:
        value /= 1000.0
    if not (0 < value < 4e9):
        return None
    return _dt.datetime.fromtimestamp(value, UTC)


def to_utc_iso(dt: Optional[_dt.datetime]) -> Optional[str]:
    """UTC ISO-8601 with a ``Z`` suffix — the canonical output format."""
    if dt is None:
        return None
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_local_iso(dt: Optional[_dt.datetime], tz_name: str = "Asia/Jakarta") -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(get_zone(tz_name)).strftime("%Y-%m-%dT%H:%M:%S%z")


def utc_now_iso() -> str:
    return to_utc_iso(_now_utc())  # type: ignore[return-value]


class DateWindow:
    """An inclusive ``[start, end]`` instant range used for filtering.

    Kept as a tiny object rather than a tuple so the pagination loop can ask
    ``window.is_before_start(dt)`` and stop early without re-deriving bounds.
    """

    __slots__ = ("start", "end", "tz_name")

    def __init__(self, start: _dt.datetime, end: _dt.datetime, tz_name: str = "Asia/Jakarta"):
        if start > end:
            raise InvalidDateError(
                f"start_date ({to_utc_iso(start)}) is after end_date ({to_utc_iso(end)})"
            )
        self.start = start
        self.end = end
        self.tz_name = tz_name

    @classmethod
    def from_config(
        cls,
        start: str | None,
        end: str | None,
        tz_name: str = "Asia/Jakarta",
    ) -> "DateWindow":
        if start is None or str(start).strip() == "":
            raise InvalidDateError("start_date is required — set it in config/settings.yaml or pass --start-date")
        start_dt = parse_date(start, tz_name, end_of_day=False)
        end_dt = parse_date(end, tz_name, end_of_day=True)
        assert start_dt is not None and end_dt is not None
        return cls(start_dt, end_dt, tz_name)

    def contains(self, dt: Optional[_dt.datetime]) -> bool:
        if dt is None:
            return False
        return self.start <= dt <= self.end

    def is_before_start(self, dt: Optional[_dt.datetime]) -> bool:
        """True when ``dt`` is older than the window.

        The feed endpoint returns posts strictly newest-first (verified over 8
        pages in recon/README.md §3.3), so the first page whose *newest* post answers
        True here means every later page is older — pagination can stop.
        """
        return dt is not None and dt < self.start

    def is_after_end(self, dt: Optional[_dt.datetime]) -> bool:
        return dt is not None and dt > self.end

    def __repr__(self) -> str:
        return (
            f"DateWindow({to_local_iso(self.start, self.tz_name)} → "
            f"{to_local_iso(self.end, self.tz_name)} [{self.tz_name}])"
        )

    def describe(self) -> str:
        z = get_zone(self.tz_name)
        return (
            f"{self.start.astimezone(z):%Y-%m-%d %H:%M} → "
            f"{self.end.astimezone(z):%Y-%m-%d %H:%M} ({self.tz_name})"
        )
