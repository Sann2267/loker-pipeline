"""Mapping rules, especially the ones that decide NOT to submit.

Nothing here touches the network. The reference snapshot is real, so the ids
asserted below are the ids the live form actually uses.
"""

from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.mapping import (  # noqa: E402
    DEFAULT_EDUCATION, DEFAULT_EXPERIENCE, DEFAULT_JOB_TYPE, DEFAULT_PIC_NAME,
    REQUIRED, _match_experience, _split_domisili, _to_iso_date, map_all, map_record,
)
from src.reference import Reference  # noqa: E402

TODAY = _dt.date(2026, 8, 24)


@pytest.fixture(scope="session")
def ref() -> Reference:
    path = ROOT / "data" / "portal-reference.json"
    if not path.is_file():
        pytest.skip("run `make reference` first")
    return Reference.load(path)


def a_record(**kw) -> dict:
    base = {
        "sumber_url": "https://www.instagram.com/p/TESTONLY/",
        "perusahaan": "PT Contoh Sejahtera",
        "no_telepon": "081234567890",
        "email": "hrd@contoh.co.id",
        "judul_pekerjaan": "Kasir",
        "pic_name": None,
        "pengalaman": None,
        "domisili": "Bandar Lampung, Lampung",
        "deadline": "20-09-2026",
        "expired": False,
        "kategori": "Retail & Perdagangan",
        "subkategori": "Kasir",
        "deskripsi": "WE ARE HIRING!",
        "persyaratan": ["Jujur", "Rajin"],
        "account_username": "lokerlampung",
    }
    base.update(kw)
    return base


class TestRefusals:
    def test_no_phone_is_not_submitted(self, ref):
        result = map_record(a_record(no_telepon=None), ref, today=TODAY)
        assert not result.ok
        assert any("nomor telepon" in r for r in result.skipped)

    def test_expired_deadline_is_not_submitted(self, ref):
        result = map_record(a_record(deadline="15-08-2026"), ref, today=TODAY)
        assert not result.ok
        assert any("deadline" in r for r in result.skipped)

    def test_deadline_passed_since_the_scrape_is_caught(self, ref):
        """The cleaner's ``expired`` flag is computed on the day it scraped.

        A deadline that lapses between the scrape and the submit run still
        arrives flagged ``False``; only comparing the date to today catches
        it. This let a 2026-08-26 deadline through on the 2026-08-31 run.
        """
        result = map_record(
            a_record(deadline="26-08-2026", expired=False), ref,
            today=_dt.date(2026, 8, 31),
        )
        assert not result.ok
        assert any("deadline" in r for r in result.skipped)

    def test_stale_expired_flag_does_not_veto_a_live_deadline(self, ref):
        """The date is authoritative, not the flag it was derived from."""
        result = map_record(a_record(expired=True), ref, today=TODAY)
        assert result.ok

    def test_missing_company_is_not_submitted(self, ref):
        result = map_record(a_record(perusahaan=None), ref, today=TODAY)
        assert not result.ok
        assert any("perusahaan" in r for r in result.skipped)

    def test_bare_entity_prefix_is_not_a_company(self, ref):
        """The upstream extractor sometimes returns just "CV" when OCR splits
        the prefix from the name."""
        result = map_record(a_record(perusahaan="CV"), ref, today=TODAY)
        assert not result.ok
        assert any("tidak lengkap" in r for r in result.skipped)

    def test_missing_title_is_not_submitted(self, ref):
        result = map_record(a_record(judul_pekerjaan="-"), ref, today=TODAY)
        assert not result.ok

    def test_every_required_field_is_present_when_ok(self, ref):
        result = map_record(a_record(), ref, today=TODAY)
        assert result.ok, result.skipped
        for field in REQUIRED:
            assert result.payload.get(field), f"{field} is empty"


class TestLookups:
    def test_known_category_and_subcategory_resolve(self, ref):
        result = map_record(a_record(), ref, today=TODAY)
        assert result.ok
        assert result.payload["category_id"] == ref.category_id("Retail & Perdagangan")
        assert result.payload["subcategory_id"] == ref.subcategory_id(
            result.payload["category_id"], "Kasir")

    def test_province_and_regency_resolve(self, ref):
        result = map_record(a_record(), ref, today=TODAY)
        assert result.payload["province_id"] == ref.province_id("Lampung")
        assert result.payload["regency_id"] == ref.regency_id(
            result.payload["province_id"], "Bandar Lampung")

    @pytest.mark.parametrize("province,parent", [
        ("Papua Selatan", "Papua"),
        ("Papua Tengah", "Papua"),
        ("Papua Pegunungan", "Papua"),
        ("Papua Barat Daya", "Papua Barat"),
    ])
    def test_new_papua_provinces_fall_back_to_their_parent(self, ref, province, parent):
        """portal lists 34 provinces; these four were created after that list
        and would otherwise make every vacancy from those regions
        unsubmittable."""
        assert ref.province_id(province) == ref.province_id(parent)

    def test_unknown_province_is_refused_not_guessed(self, ref):
        result = map_record(a_record(domisili="Wakanda"), ref, today=TODAY)
        assert not result.ok


class TestDefaults:
    def test_defaults_are_real_options_on_the_form(self, ref):
        assert DEFAULT_JOB_TYPE in ref.job_types
        assert DEFAULT_EDUCATION in ref.educations
        assert DEFAULT_EXPERIENCE in ref.experiences

    def test_pic_name_falls_back_and_says_so(self, ref):
        result = map_record(a_record(pic_name=None), ref, today=TODAY)
        assert result.payload["pic_name"] == DEFAULT_PIC_NAME
        assert any("PIC" in n for n in result.notes)

    def test_real_pic_name_is_used_when_present(self, ref):
        result = map_record(a_record(pic_name="Wahyudi"), ref, today=TODAY)
        assert result.payload["pic_name"] == "Wahyudi"
        assert not any("PIC" in n for n in result.notes)

    def test_education_is_read_from_the_requirements(self, ref):
        result = map_record(
            a_record(persyaratan=["Minimal S1 semua jurusan"]), ref, today=TODAY)
        assert result.payload["min_education"] == "S1"

    @pytest.mark.parametrize("text,expected", [
        ("Fresh Graduate", "Fresh Graduate"),
        ("Min. 2 tahun", "1-3 Tahun"),
        ("Min. 4 tahun", "3-5 Tahun"),
        ("Min. 7 tahun", "Lebih dari 5 Tahun"),
        ("Berpengalaman di bidang serupa", "1-3 Tahun"),
        (None, None),
    ])
    def test_experience_maps_to_a_bucket(self, text, expected):
        assert _match_experience(text) == expected


class TestPrimitives:
    def test_deadline_is_converted_for_a_date_input(self):
        assert _to_iso_date("20-09-2026") == "2026-09-20"
        assert _to_iso_date("2026-09-20") == "2026-09-20"
        assert _to_iso_date("bukan tanggal") is None

    def test_domisili_splits_city_from_province(self):
        assert _split_domisili("Bandar Lampung, Lampung") == ("Lampung", "Bandar Lampung")
        assert _split_domisili("Lampung") == ("Lampung", None)
        assert _split_domisili(None) == (None, None)


class TestBatch:
    def test_the_same_vacancy_is_only_sent_once(self, ref):
        records = [a_record(), a_record()]
        ready, skipped = map_all(records, ref, today=TODAY)
        assert len(ready) == 1
        assert any("duplikat" in r for r in skipped[0].skipped)

    def test_two_positions_from_one_post_are_both_sent(self, ref):
        """One Instagram post advertising several roles becomes several
        listings -- that is the whole point of the upstream split."""
        records = [a_record(judul_pekerjaan="Kasir"),
                   a_record(judul_pekerjaan="Pramuniaga")]
        ready, _ = map_all(records, ref, today=TODAY)
        assert {m.title for m in ready} == {"Kasir", "Pramuniaga"}


class TestLooseMatchesThatMislabelledRealVacancies:
    """Each case below is a row from the 2026-09-04..06 previews."""

    def test_an_age_is_not_years_of_experience(self):
        # "Pria/Wanita, min. 18 thn" reached the cleaner's pengalaman slot.
        assert _match_experience("Min. 18 tahun") is None
        assert _match_experience("Min. 35 tahun") is None
        assert _match_experience("Min. 6 tahun") == "Lebih dari 5 Tahun"

    @pytest.mark.parametrize("text, expected", [
        ("Melaksanakan audit internal kredit sesuai rencana kerja", None),
        ("Berkoordinasi dengan pihak internal maupun eksternal", None),
        ("Program magang 3 bulan", "Magang"),
        ("Internship for students", "Magang"),
        ("Kontraktor sipil, penempatan proyek", None),
        ("Status: karyawan kontrak (PKWT)", "Kontrak"),
        ("Gaji Pokok UMR/UMK, Tunjangan Harian (Makan & Transport), BPJS", None),
        ("Dicari pekerja harian lepas", "Freelance"),
        ("Freelance content creator", "Freleance".replace("le", "el") and "Freelance"),
    ])
    def test_job_type_needs_the_whole_word(self, text, expected):
        from src.mapping import _match_job_type
        assert _match_job_type(text) == expected

    def test_professional_degree_maps_to_s1(self):
        from src.mapping import _match_education
        assert _match_education("Pendidikan Profesi Apoteker, memiliki STRA") == "S1"
        assert _match_education("Pendidikan minimal D3 Keperawatan Gigi") == "D3"


def test_salary_range_with_one_unit_reads_the_low_end():
    from src.mapping import extract_salary_min
    assert extract_salary_min("Gaji 5-15 juta (menyesuaikan pengalaman)") == "5000000"
    assert extract_salary_min("Gaji 3 - 4,5 jt / bulan") == "3000000"
    assert extract_salary_min("Gaji pokok min. 2 juta") == "2000000"


def test_structured_values_from_the_llm_path_win(ref):
    from src.mapping import map_record

    base = {
        "sumber_url": "https://www.instagram.com/p/X/", "perusahaan": "PT Contoh Jaya", "no_telepon": "081234567890",
        "judul_pekerjaan": "Kasir", "domisili": "Bandung, Jawa Barat", "deadline": "30-09-2026", "kategori": "Retail & Perdagangan",
        "subkategori": "Kasir", "deskripsi": "Gaji 2 juta", "persyaratan": ["Pendidikan min. SMA/SMK", "Kontrak 1 tahun"],
        "benefit": ["Gaji 2 juta"], "pengalaman": None,
    }
    regex_only = map_record(dict(base), ref, today=_dt.date(2026, 9, 7))
    assert regex_only.payload["job_type"] == "Kontrak" and regex_only.payload["min_education"] == "SMA/SMK"
    assert regex_only.payload["salary_min"] == "2000000"
    structured = map_record(dict(base, tipe_pekerjaan="Penuh Waktu", pendidikan="D3", gaji_min=3500000), ref,
                            today=_dt.date(2026, 9, 7))
    assert structured.payload["job_type"] == "Penuh Waktu"
    assert structured.payload["min_education"] == "D3"
    assert structured.payload["salary_min"] == "3500000"
    # A value portal does not know falls back to the pattern guess, never crashes.
    odd = map_record(dict(base, tipe_pekerjaan="Harian Lepas"), ref, today=_dt.date(2026, 9, 7))
    assert odd.payload["job_type"] == "Kontrak"


def test_roles_sharing_one_duties_block_are_held_back(ref):
    """2026-09-07: a multi-role flyer gave Barista the security guard's patrol
    duties. Identical duties under two titles cannot both be right."""
    from src.mapping import map_all

    base = {
        "sumber_url": "https://www.instagram.com/p/SHARED/", "perusahaan": "PT Contoh Jaya",
        "no_telepon": "081234567890", "domisili": "Bandung, Jawa Barat", "deadline": "30-09-2026",
        "kategori": "Retail & Perdagangan", "subkategori": "Kasir",
        "benefit": ["Gaji UMR"], "persyaratan": ["Pendidikan min. SMA"], "pengalaman": None,
    }

    def described(title, duties):
        # The five-section template the cleaner writes into `deskripsi`.
        body = chr(10).join(["WE ARE HIRING!", title, "", "Benefit", "Gaji UMR", "",
                          "Deskripsi Pekerjaan / Tugas Utama", *duties, "",
                          "Lokasi / Penempatan", "-", "", "Contact Person", "081234567890"])
        return dict(base, judul_pekerjaan=title, deskripsi=body)

    patrol = ["Menjaga keamanan", "Melakukan patroli rutin"]
    shared = [described("Security", patrol), described("Barista", patrol)]
    ready, skipped = map_all(shared, ref, today=_dt.date(2026, 9, 7))
    assert ready == [], "neither role goes out with duties that belong to one of them"
    assert all(any("tugas identik" in r for r in m.skipped) for m in skipped)

    # Two roles from one post that describe their own work are untouched.
    own = [described("Security", ["Melakukan patroli rutin"]),
           described("Barista", ["Menyeduh kopi sesuai standar resep"])]
    ready, _ = map_all(own, ref, today=_dt.date(2026, 9, 7))
    assert sorted(m.title for m in ready) == ["Barista", "Security"]

    # A single role is never affected, however short its duties.
    ready, _ = map_all([described("Kasir", patrol)], ref, today=_dt.date(2026, 9, 7))
    assert [m.title for m in ready] == ["Kasir"]
