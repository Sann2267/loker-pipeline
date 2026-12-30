"""The Deskripsi markup, and the section boundaries it depends on.

``section_lines`` decides where one section ends by looking the next line up
in ``TEMPLATE_HEADINGS``. A heading missing from that tuple is therefore not
a boundary at all: its items are silently counted as part of the section
above it. This module used to have a second, byte-identical copy of that
tuple in ``src/mapping.py``, which is exactly how such a mismatch happens.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.mapping import _has_section  # noqa: E402
from src.richtext import (  # noqa: E402
    TEMPLATE_HEADINGS, build_description_html, build_requirements_html, section_lines,
)

FULL = "\n".join([
    "WE ARE HIRING!", "Guru Bahasa Indonesia", "",
    "Benefit", "Gaji pokok", "",
    "Deskripsi Pekerjaan / Tugas Utama", "-", "",
    "Berkas", "Surat lamaran", "Ijazah terakhir", "",
    "Lokasi / Penempatan", "Sintang", "",
    "Informasi Tambahan", "Kirim lamaran dengan subjek Lamaran Guru", "",
    "Contact Person", "08123456789",
])


def test_every_section_stops_at_the_next_heading():
    assert section_lines(FULL, "Benefit") == ["Gaji pokok"]
    assert section_lines(FULL, "Berkas") == ["Surat lamaran", "Ijazah terakhir"]
    assert section_lines(FULL, "Lokasi / Penempatan") == ["Sintang"]
    assert section_lines(FULL, "Contact Person") == ["08123456789"]


def test_a_new_heading_does_not_leak_into_the_section_above_it():
    """Berkas follows Deskripsi Pekerjaan and precedes Lokasi. If either
    heading were unknown to TEMPLATE_HEADINGS its items would be absorbed."""
    assert "Surat lamaran" not in section_lines(FULL, "Benefit")
    assert "Sintang" not in section_lines(FULL, "Berkas")


def test_mapping_and_richtext_agree_on_the_headings():
    """One definition, not two. ``mapping`` imports the tuple rather than
    restating it, so this can only fail if the import is undone."""
    assert _has_section(FULL, "Berkas")
    assert not _has_section(FULL, "Deskripsi Pekerjaan / Tugas Utama")


def test_contact_person_is_rendered_last():
    html = build_description_html(FULL, "Guru Bahasa Indonesia")
    assert html.rindex("Contact Person") > html.rindex("Informasi Tambahan")
    assert html.rindex("Contact Person") > html.rindex("Berkas")
    assert TEMPLATE_HEADINGS[-1] == "Contact Person"


def test_an_empty_section_is_omitted_rather_than_rendered_as_a_dash():
    html = build_description_html(FULL, "Guru Bahasa Indonesia")
    assert "Deskripsi Pekerjaan / Tugas Utama" not in html
    assert "<li>-</li>" not in html


def test_requirements_become_one_list():
    assert build_requirements_html("Jujur\nRajin") == "<ul><li>Jujur</li><li>Rajin</li></ul>"
    assert build_requirements_html("") == ""
    assert build_requirements_html("-") == ""


def test_markup_is_escaped():
    html = build_requirements_html("Bisa <script>alert(1)</script>")
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_flyer_numbering_is_stripped_from_list_items():
    from src.richtext import build_requirements_html, _ul
    reqs = chr(10).join(["1.Pendidikan minimal S1", "2) Jujur", "a. Wanita", "10. Siap shift"])
    assert build_requirements_html(reqs) == (
        "<ul><li>Pendidikan minimal S1</li><li>Jujur</li><li>Wanita</li><li>Siap shift</li></ul>")
    # Not numbering: a year, a salary, a code, a decimal.
    assert _ul(["2026 target", "1.800.000 gaji", "S1 Akuntansi", "3.5 IPK"]) == (
        "<ul><li>2026 target</li><li>1.800.000 gaji</li><li>S1 Akuntansi</li><li>3.5 IPK</li></ul>")
