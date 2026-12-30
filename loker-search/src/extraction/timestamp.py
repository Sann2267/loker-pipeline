"""Post timestamp normalisation.

Instagram gives us ``taken_at`` — a Unix second-precision UTC integer — on both
surfaces we use. There is no string parsing to do and no relative-time
("2 hari lalu") rendering exposed on the public JSON, so this module is small
on purpose: it exists so the pipeline has one obvious place to change if
Instagram ever starts returning something else.
"""

from __future__ import annotations

import datetime as _dt
from typing import Optional

from ..utils.dates import DateWindow, from_unix, to_local_iso, to_utc_iso


def normalize(taken_at: int | float | None) -> Optional[_dt.datetime]:
    """Unix seconds → aware UTC datetime. ``None`` for missing/implausible values."""
    return from_unix(taken_at)


def render(dt: Optional[_dt.datetime], tz_name: str = "Asia/Jakarta") -> dict[str, Optional[str]]:
    """Both output representations of one instant."""
    return {
        "published_at": to_utc_iso(dt),
        "published_at_local": to_local_iso(dt, tz_name),
    }


def in_window(dt: Optional[_dt.datetime], window: DateWindow) -> bool:
    return window.contains(dt)


__all__ = ["normalize", "render", "in_window", "to_utc_iso", "to_local_iso"]
