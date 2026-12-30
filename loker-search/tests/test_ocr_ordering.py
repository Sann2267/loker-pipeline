"""Regression tests for the OCR box-reordering and word-splitting fixes.

These use synthetic boxes/text, not the real RapidOCR engine — the point is to
lock down the geometry and vocabulary logic in isolation, the way
tests/test_extraction.py already does for the shape-based spacing rules. See
recon/README.md's OCR section for the real-flyer evidence that motivated both
modules, and ``python -m src.ocr.main --compare-config`` for validating them
against actual cached images.
"""

from __future__ import annotations

from src.ocr.boxsort import reading_order
from src.utils.wordsplit import split_glued


def _box(x: float, y: float, w: float = 200, h: float = 30) -> list[list[float]]:
    return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]


class TestReadingOrder:
    def test_two_column_flyer_reads_column_by_column(self):
        """The exact shape of the p/Db-0N4pRdKy/ failure from diagnosis: a
        numbered list laid out in two columns, detected top-to-bottom by
        RapidOCR's own sorter and so read '1, 2, 3, 4, 5' -> zippered wrong."""
        labels = ["1.HR Recruitment", "2.HR Training",
                  "3.HR Payroll", "4.HR Attendance",
                  "5.HR PIC BPJS"]
        boxes = [_box(20, 10), _box(320, 10),
                 _box(20, 50), _box(320, 50),
                 _box(20, 90)]
        order = reading_order(boxes)
        assert [labels[i] for i in order] == [
            "1.HR Recruitment", "3.HR Payroll", "5.HR PIC BPJS",
            "2.HR Training", "4.HR Attendance",
        ]

    def test_single_column_is_not_reordered(self):
        """The common case (one column of running text) must be a no-op —
        column detection should never fire on a plain paragraph."""
        labels = ["LOWONGAN KERJA", "Admin Gudang", "Kualifikasi:", "SMA/SMK sederajat"]
        boxes = [_box(20, 10, w=180), _box(20, 50, w=140),
                 _box(20, 90, w=120), _box(20, 130, w=200)]
        assert [labels[i] for i in reading_order(boxes)] == labels

    def test_one_incidental_wide_gap_does_not_trigger_a_column_split(self):
        """A single line like 'Nama:        Budi' has a wide gap but it is not
        a column boundary — it must not be treated as one on its own."""
        labels = ["Nama:", "Budi Santoso", "Kualifikasi:", "SMA sederajat"]
        boxes = [_box(20, 10, w=60), _box(400, 10, w=180),
                 _box(20, 50, w=90), _box(20, 90, w=150)]
        assert [labels[i] for i in reading_order(boxes)] == labels

    def test_zero_and_one_box_are_handled(self):
        assert reading_order([]) == []
        assert reading_order([_box(0, 0)]) == [0]


class TestSplitGlued:
    def test_splits_when_every_piece_is_known(self):
        vocab = frozenset({"admin", "staff", "gudang"})
        assert split_glued("adminstaffgudang", vocab) == ["admin", "staff", "gudang"]

    def test_refuses_a_single_unknown_word(self):
        """No vocabulary is exhaustive; splitting must fail closed, not guess."""
        vocab = frozenset({"admin", "staff"})
        assert split_glued("adminstaff", vocab) == ["admin", "staff"]
        assert split_glued("xyzzyplugh", vocab) is None

    def test_tolerates_exactly_one_unknown_piece_within_a_longer_run(self):
        """One missing dictionary word inside an otherwise-clean run is
        recovered — the diagnosis case was 'penawaran' being absent while
        'melakukan/dan/penjualan/produk' were all known."""
        vocab = frozenset({"melakukan", "dan", "penjualan", "produk"})
        result = split_glued("melakukanpenawarandanpenjualanproduk", vocab)
        assert result is not None
        assert "".join(result) == "melakukanpenawarandanpenjualanproduk"
        assert "melakukan" in result and "dan" in result

    def test_mostly_unknown_run_is_rejected_even_with_one_known_piece(self):
        """A short known word inside a long unknown run must not be enough to
        license a split — that is exactly the over-eager behaviour that would
        corrupt a company name or address."""
        vocab = frozenset({"dan"})
        assert split_glued("xqxdanxqxxqxxqxxqxxqx", vocab) is None
