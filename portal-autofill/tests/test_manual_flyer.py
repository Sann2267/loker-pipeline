"""The strict duplicate rule for flyers sent to the bot by hand (scripts/manual_flyer.py)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("manual_flyer", ROOT / "scripts" / "manual_flyer.py")
mf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mf)


def test_company_names_match_without_legal_form_and_punctuation():
    assert mf.same_company("PT. Maju Jaya Abadi", "Maju Jaya Abadi")
    assert mf.same_company("CV Sumber Rejeki", "cv. sumber rejeki")
    assert mf.same_company("Indomaret", "PT Indomarco Prismatama (Indomaret)")
    assert not mf.same_company("PT Maju Jaya", "PT Sinar Jaya")
    assert not mf.same_company("Jaya Group", "PT Abadi Jaya Group Indonesia")   # only generic words in common


def test_titles_match_without_staff_and_on_a_contained_title():
    assert mf.same_title("Staff Admin", "Admin")
    assert mf.same_title("Admin Gudang", "admin gudang")
    assert mf.same_title("Admin", "Admin Gudang")          # strict: asked about, not posted twice
    assert not mf.same_title("Driver", "Admin Gudang")


def test_verdict_separates_the_same_listing_from_the_same_company():
    record = {"position_index": 1, "judul_pekerjaan": "Staff Packing", "perusahaan": "PT Maju Jaya",
              "sumber_url": ""}
    rows = [{"title": "Packing", "company": "Maju Jaya", "status": "Menunggu Review", "uuid": "u1",
             "source_url": "https://www.instagram.com/p/AAA/"},
            {"title": "Driver", "company": "PT. Maju Jaya", "source_url": "https://www.instagram.com/p/BBB/"},
            {"title": "Staff Packing", "company": "PT Lain Sekali", "source_url": "https://www.instagram.com/p/CCC/"}]
    v = mf.verdict(record, rows)
    assert [d["uuid"] for d in v["dup"]] == ["u1"]
    assert [s["title"] for s in v["same_company"]] == ["Driver"]


def test_the_same_link_and_title_is_a_duplicate_whatever_the_company_reads():
    record = {"position_index": 1, "judul_pekerjaan": "Kasir", "perusahaan": "Toko ABC",
              "sumber_url": "https://www.instagram.com/p/XYZ/?igsh=1"}
    rows = [{"title": "Kasir", "company": "ABC Mart", "source_url": "https://instagram.com/p/XYZ/"}]
    assert mf.verdict(record, rows)["dup"][0]["why"] == "link sumber dan judul sama"
