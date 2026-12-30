"""Date parsing, timezone handling, and the window filter."""

from __future__ import annotations

import datetime as _dt

import pytest

from src.utils.dates import (
    DateWindow,
    InvalidDateError,
    from_unix,
    parse_date,
    to_local_iso,
    to_utc_iso,
)

JKT = _dt.timezone(_dt.timedelta(hours=7))


class TestParseDate:
    def test_bare_date_is_midnight_jakarta(self):
        got = parse_date("2026-08-07", "Asia/Jakarta")
        # 2026-08-07 00:00 +07:00 == 2026-08-06 17:00 UTC
        assert got == _dt.datetime(2026, 8, 6, 17, 0, tzinfo=_dt.timezone.utc)

    def test_end_of_day_makes_end_date_inclusive(self):
        got = parse_date("2026-08-07", "Asia/Jakarta", end_of_day=True)
        assert got.astimezone(JKT).hour == 23
        assert got.astimezone(JKT).minute == 59

    def test_accepts_alternate_formats(self):
        target = parse_date("2026-08-07", "Asia/Jakarta")
        assert parse_date("2026/08/07", "Asia/Jakarta") == target
        assert parse_date("07-08-2026", "Asia/Jakarta") == target

    def test_accepts_iso_with_offset(self):
        got = parse_date("2026-08-07T09:30:00+07:00", "Asia/Jakarta")
        assert got == _dt.datetime(2026, 8, 7, 2, 30, tzinfo=_dt.timezone.utc)

    @pytest.mark.parametrize("value", ["now", "today", "", None])
    def test_now_aliases_resolve_to_current_time(self, value):
        got = parse_date(value, "Asia/Jakarta")
        assert abs((got - _dt.datetime.now(_dt.timezone.utc)).total_seconds()) < 5

    def test_garbage_raises_rather_than_defaulting(self):
        with pytest.raises(InvalidDateError):
            parse_date("last tuesday", "Asia/Jakarta")

    def test_unknown_timezone_raises(self):
        with pytest.raises(InvalidDateError):
            parse_date("2026-08-07", "Mars/Olympus_Mons")

    def test_timezone_actually_changes_the_instant(self):
        jkt = parse_date("2026-08-07", "Asia/Jakarta")
        utc = parse_date("2026-08-07", "UTC")
        assert (utc - jkt).total_seconds() == 7 * 3600


class TestFromUnix:
    def test_seconds(self):
        assert from_unix(1786368755) == _dt.datetime(2026, 8, 10, 13, 32, 35, tzinfo=_dt.timezone.utc)

    def test_milliseconds_are_detected(self):
        assert from_unix(1786368755000) == from_unix(1786368755)

    @pytest.mark.parametrize("bad", [None, 0, -1, "abc", 9e12])
    def test_implausible_values_return_none(self, bad):
        assert from_unix(bad) is None


class TestOutputFormats:
    def test_utc_iso_has_z_suffix(self):
        dt = _dt.datetime(2026, 8, 10, 13, 32, 35, tzinfo=_dt.timezone.utc)
        assert to_utc_iso(dt) == "2026-08-10T13:32:35Z"

    def test_local_iso_keeps_the_offset(self):
        dt = _dt.datetime(2026, 8, 10, 13, 32, 35, tzinfo=_dt.timezone.utc)
        assert to_local_iso(dt, "Asia/Jakarta") == "2026-08-10T20:32:35+0700"

    def test_none_passes_through(self):
        assert to_utc_iso(None) is None and to_local_iso(None) is None


class TestDateWindow:
    @pytest.fixture()
    def window(self):
        return DateWindow.from_config("2026-08-07", "2026-08-10", "Asia/Jakarta")

    def test_absolute_not_relative(self, window):
        """'2026-08-07' must always mean that date, never 'N days ago'."""
        assert window.start == _dt.datetime(2026, 8, 6, 17, 0, tzinfo=_dt.timezone.utc)

    def test_contains_inside_range(self, window):
        assert window.contains(_dt.datetime(2026, 8, 8, 3, 0, tzinfo=_dt.timezone.utc))

    def test_start_boundary_is_inclusive(self, window):
        assert window.contains(window.start)

    def test_end_boundary_covers_the_whole_last_day(self, window):
        # 2026-08-10 23:30 Jakarta is inside a window ending "2026-08-10"
        assert window.contains(_dt.datetime(2026, 8, 10, 16, 30, tzinfo=_dt.timezone.utc))

    def test_excludes_older(self, window):
        older = _dt.datetime(2026, 8, 5, 0, 0, tzinfo=_dt.timezone.utc)
        assert not window.contains(older)
        assert window.is_before_start(older)

    def test_excludes_future(self, window):
        future = _dt.datetime(2026, 8, 20, 0, 0, tzinfo=_dt.timezone.utc)
        assert not window.contains(future)
        assert window.is_after_end(future)

    def test_none_is_never_in_range(self, window):
        assert not window.contains(None)
        assert not window.is_before_start(None)

    def test_omitted_end_date_means_now(self):
        w = DateWindow.from_config("2026-08-07", None, "Asia/Jakarta")
        assert abs((w.end - _dt.datetime.now(_dt.timezone.utc)).total_seconds()) < 5

    def test_missing_start_date_raises(self):
        with pytest.raises(InvalidDateError):
            DateWindow.from_config(None, "now", "Asia/Jakarta")

    def test_start_after_end_raises(self):
        with pytest.raises(InvalidDateError):
            DateWindow.from_config("2026-08-20", "2026-08-10", "Asia/Jakarta")

    def test_describe_is_human_readable(self, window):
        text = window.describe()
        assert "2026-08-07" in text and "Asia/Jakarta" in text
