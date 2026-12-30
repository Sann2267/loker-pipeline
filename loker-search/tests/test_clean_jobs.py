"""Locks down the tricky behaviour of the ``python -m src.cleaning.main`` data cleaner.

Uses the ``locations``/``keywords`` fixtures already defined in
``tests/conftest.py``, plus real records from
``data/processed/2026-08-13/Lampung.json`` — especially the ``MIE KOMAK``
post, which is the canonical case this whole cleaner exists for: every
structured field the scraper produced is empty or wrong, and the real
vacancy (company, position, deadline) lives only in ``image_ocr_text``.
"""

from __future__ import annotations

import datetime as _dt
import json

import pytest

from src.cleaning.cleaner import CleanerResources, clean_payload
from src.cleaning.dates_id import add_months, find_explicit_deadline, parse_first_date, resolve_deadline
from src.cleaning.fields import extract_company, extract_titles
from src.cleaning.phone import normalize_phone, pick_phone
from src.cleaning.taxonomy import TaxonomyMatcher
from src.extraction.caption import CaptionExtractor

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"
LAMPUNG_JSON = ROOT / "data" / "processed" / "2026-08-13" / "Lampung.json"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def categories() -> dict:
    return json.loads((CONFIG / "categories.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def category_keywords() -> dict:
    return json.loads((CONFIG / "category_keywords.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def caption_extractor(keywords) -> CaptionExtractor:
    return CaptionExtractor(keywords)


@pytest.fixture(scope="session")
def taxonomy(categories, category_keywords) -> TaxonomyMatcher:
    return TaxonomyMatcher(categories, category_keywords)


@pytest.fixture(scope="session")
def resources(keywords, locations, categories, category_keywords) -> CleanerResources:
    return CleanerResources(keywords, locations, categories, category_keywords)


@pytest.fixture(scope="session")
def lampung_payload() -> dict:
    if not LAMPUNG_JSON.is_file():
        pytest.skip(f"real fixture not present: {LAMPUNG_JSON}")
    return json.loads(LAMPUNG_JSON.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def mie_komak_record(lampung_payload) -> dict:
    for record in lampung_payload["records"]:
        if "MIE KOMAK" in (record.get("image_ocr_text") or "").upper():
            return record
    pytest.skip("MIE KOMAK fixture record not found in Lampung.json")


# ---------------------------------------------------------------------------
# phone normalisation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw", [
    "+6281234567890",
    "0812-3456-7890",
    "62 812 3456 7890",
    "O81234567890",
    "081-2345-67890",
    "+62 812 3456 7890",
])
def test_normalize_phone_variants_converge(raw):
    assert normalize_phone(raw) == "081234567890"


def test_normalize_phone_rejects_non_mobile():
    assert normalize_phone("0721-3735008") is None  # landline, not 08-prefixed after normalising
    assert normalize_phone("2026") is None
    assert normalize_phone(None) is None


def test_pick_phone_prefers_contact_cue_over_address():
    text = "Alamat: Jl. Merdeka No. 5, telp kantor 021-5551234\nHubungi kami: 0812-3456-7890"
    primary, spares = pick_phone(text)
    assert primary == "081234567890"


def test_pick_phone_none_when_absent():
    primary, spares = pick_phone("Kirim lamaran ke hrd@example.com, tidak ada nomor telepon di sini")
    assert primary is None
    assert spares == []


# ---------------------------------------------------------------------------
# Indonesian dates + deadline resolution
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("Batas pengiriman 20 Agustus 2026", _dt.date(2026, 8, 20)),
    ("Deadline: 20 Agt 2026", _dt.date(2026, 8, 20)),
    ("Ditutup pada 20/08/2026", _dt.date(2026, 8, 20)),
])
def test_parse_indonesian_date_formats(text, expected):
    found = parse_first_date(text, reference=_dt.date(2026, 8, 1))
    assert found == expected


def test_add_months_end_of_month_clamp():
    assert add_months(_dt.date(2026, 1, 31), 1) == _dt.date(2026, 2, 28)
    assert add_months(_dt.date(2028, 1, 31), 1) == _dt.date(2028, 2, 29)  # 2028 is a leap year
    assert add_months(_dt.date(2026, 8, 12), 1) == _dt.date(2026, 9, 12)


def test_resolve_deadline_prefers_explicit_over_fallback():
    published = _dt.date(2026, 8, 12)
    deadline, source = resolve_deadline(("Batas pengiriman 20 Agustus 2026",), published)
    assert deadline == _dt.date(2026, 8, 20)
    assert source.startswith("explicit:")


def test_resolve_deadline_falls_back_to_publish_plus_one_month():
    published = _dt.date(2026, 8, 12)
    deadline, source = resolve_deadline(("tidak ada tanggal di sini",), published)
    assert deadline == _dt.date(2026, 9, 12)
    assert source == "publish+1m"


def test_find_explicit_deadline_handles_glued_ocr_marker():
    # "BatasPengiriman" with no space, as RapidOCR frequently emits it.
    hit = find_explicit_deadline("BatasPengiriman:\n20 Agustus 2026", reference=_dt.date(2026, 8, 1))
    assert hit is not None
    deadline, marker = hit
    assert deadline == _dt.date(2026, 8, 20)


# ---------------------------------------------------------------------------
# taxonomy
# ---------------------------------------------------------------------------

def test_every_subcategory_is_a_child_of_its_returned_category(taxonomy):
    for sub in taxonomy.subcategories:
        match = taxonomy.match(sub)
        assert match.subcategory == sub
        assert match.category == taxonomy.parent(sub)


def test_taxonomy_keyword_match(taxonomy):
    match = taxonomy.match("Cook Helper")
    assert match.subcategory == "Chef Koki"
    assert match.category == "Perhotelan & Pariwisata"
    assert match.method in ("exact", "keyword")


def test_taxonomy_unrelated_title_falls_back(taxonomy):
    match = taxonomy.match("Xyzzy Plugh Frobnicate")
    assert match.category == "Lainnya"
    assert match.subcategory == "Lainnya"
    assert match.method == "fallback"


def test_category_keywords_only_reference_real_subcategories(categories, category_keywords):
    # TaxonomyMatcher already raises on construction if this is violated;
    # this test exists to name the failure clearly if the JSON drifts.
    valid = {sub for cat in categories["categories"] for sub in cat["subcategories"]}
    for sub in category_keywords["subcategories"]:
        assert sub in valid, f"{sub!r} in category_keywords.json has no matching subcategory in categories.json"


# ---------------------------------------------------------------------------
# multi-position split
# ---------------------------------------------------------------------------

def test_multi_position_caption_splits_into_separate_titles(caption_extractor):
    caption = (
        "Mustika Property membuka kesempatan bergabung untuk posisi:\n\n"
        "Creative Content Specialist\n"
        "Marketing Perumahan\n\n"
        "Penempatan: Jl. Bung Tomo No. 34A\n"
    )
    titles = extract_titles(caption, None, caption_extractor)
    assert titles == ["Creative Content Specialist", "Marketing Perumahan"]


def test_single_position_caption_yields_one_title(caption_extractor):
    caption = "Dibutuhkan segera\nKasir Angkringan\nKualifikasi:\nJujur"
    titles = extract_titles(caption, None, caption_extractor)
    assert titles == ["Kasir Angkringan"]


# ---------------------------------------------------------------------------
# aggregator names never become the company
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("username,display_name", [
    ("lokeryai", "Info Loker Lampung"),
    ("jasasuruh.lampung", "Jasa Suruh Lampung"),
    ("infoloker_lampungg", "Info Loker Lampung"),
])
def test_aggregator_account_never_becomes_company(caption_extractor, username, display_name):
    caption = f"Info lowongan kerja terbaru & terpercaya cuma di @{username}"
    company = extract_company(
        caption, None,
        structured_company_name=display_name,
        account_username=username,
        account_display_name=display_name,
        mentions=[username],
        extractor=caption_extractor,
        occupations=set(),
    )
    assert company is None


# ---------------------------------------------------------------------------
# MIE KOMAK end to end — the case this cleaner was built for
# ---------------------------------------------------------------------------

def test_mie_komak_structured_fields_are_unreliable(mie_komak_record):
    """Documents *why* re-extraction is necessary: the scraper's own fields
    are empty or wrong on this exact record."""
    assert mie_komak_record.get("company_name") in (None, "")
    assert "lokeryai" in (mie_komak_record.get("job_title") or "").lower() \
        or mie_komak_record.get("job_title") in (None, "")


def test_mie_komak_end_to_end(resources, mie_komak_record):
    payload = {"province": "Lampung", "records": [mie_komak_record]}
    result = clean_payload(payload, "test-fixture", resources, today=_dt.date(2026, 8, 13))

    assert result.job_posts == 1
    assert len(result.clean) + len(result.review) == 1
    row = (result.clean or result.review)[0]

    assert row.judul_pekerjaan == "Cook Helper"
    assert row.perusahaan == "Mie Komak"
    assert row.deadline == "20-08-2026"
    assert row.kategori == "Perhotelan & Pariwisata"
    assert row.subkategori == "Chef Koki"
    assert row.sumber_url == mie_komak_record["post_url"]


# ---------------------------------------------------------------------------
# clean_payload: routing, dedup, drop-junk
# ---------------------------------------------------------------------------

def test_clean_payload_routes_missing_fields_to_review(resources):
    record = {
        "is_job_post": True,
        "post_url": "https://www.instagram.com/p/TESTONLY/",
        "post_id": "1",
        "account_username": "testaccount",
        "published_at_local": "2026-08-13T08:00:00+0700",
        "province": "Lampung",
        "city": None,
        "caption": "Dibutuhkan Admin Gudang segera, kirim CV ke kantor kami langsung.",
        "image_ocr_text": None,
        "hashtags": [],
        "mentions": [],
    }
    payload = {"province": "Lampung", "records": [record]}
    result = clean_payload(payload, "test-fixture", resources, today=_dt.date(2026, 8, 13))
    assert len(result.clean) == 0
    assert len(result.review) == 1
    assert result.review[0].review_reasons  # something explains why


def test_clean_payload_dedups_same_company_title_phone(resources):
    base = {
        "is_job_post": True,
        "post_id": "1",
        "province": "Lampung",
        "city": "Bandar Lampung",
        "caption": "Dibutuhkan segera\nKasir Toko\nHubungi: 0812-3456-7890",
        "image_ocr_text": None,
        "hashtags": [],
        "mentions": [],
    }
    r1 = {**base, "post_url": "https://www.instagram.com/p/AAA/", "account_username": "acc1",
          "published_at_local": "2026-08-10T08:00:00+0700"}
    r2 = {**base, "post_url": "https://www.instagram.com/p/BBB/", "account_username": "acc2",
          "published_at_local": "2026-08-12T08:00:00+0700"}
    payload = {"province": "Lampung", "records": [r1, r2]}
    result = clean_payload(payload, "test-fixture", resources, today=_dt.date(2026, 8, 13))
    assert result.duplicates_removed == 1
    kept = result.clean + result.review
    assert len(kept) == 1
    assert kept[0].sumber_url == "https://www.instagram.com/p/AAA/"  # earliest wins


def test_clean_payload_drops_pure_aggregator_filler(resources):
    record = {
        "is_job_post": True,
        "post_url": "https://www.instagram.com/p/FILLER/",
        "post_id": "1",
        "account_username": "lokeryai",
        "published_at_local": "2026-08-13T08:00:00+0700",
        "province": "Lampung",
        "city": None,
        "caption": (
            "Info lowongan kerja terbaru & terpercaya cuma di @lokeryai\n"
            "WAJIBLAPOR kalau nemu loker mencurigakan\n"
            "Yuk bantu sesama dengan DM ke @lokeryai\n"
            "Jangan lupa share ke teman-temanmu"
        ),
        "image_ocr_text": None,
        "hashtags": ["lokeryai", "Lampung"],
        "mentions": ["lokeryai"],
    }
    payload = {"province": "Lampung", "records": [record]}
    result = clean_payload(payload, "test-fixture", resources, today=_dt.date(2026, 8, 13))
    assert result.dropped_junk == 1
    assert len(result.clean) + len(result.review) == 0


# ---------------------------------------------------------------------------
# multi-slide carousel positions
# ---------------------------------------------------------------------------

def test_clean_payload_splits_distinct_position_from_second_slide(resources):
    """A carousel's 2nd slide naming its own role becomes its own row, with
    its own deskripsi/persyaratan/kategori, while contact info stays shared."""
    slide1 = "Dibutuhkan segera\nKASIR TOKO\nKualifikasi:\nJujur, teliti, rapi"
    slide2 = "Dibutuhkan segera\nOFFICE BOY\nKualifikasi:\nRajin, disiplin, mau bekerja keras"
    record = {
        "is_job_post": True,
        "post_url": "https://www.instagram.com/p/CAROUSEL1/",
        "post_id": "1",
        "account_username": "testaccount",
        "published_at_local": "2026-08-13T08:00:00+0700",
        "province": "Lampung",
        "city": "Bandar Lampung",
        "caption": "Dibutuhkan segera\nKasir Toko\nHubungi: 0812-3456-7890",
        "image_ocr_text": slide1 + "\n\n--- image 2 ---\n" + slide2,
        "image_ocr_slides": [slide1, slide2],
        "hashtags": [],
        "mentions": [],
    }
    payload = {"province": "Lampung", "records": [record]}
    result = clean_payload(payload, "test-fixture", resources, today=_dt.date(2026, 8, 13))

    rows = result.clean + result.review
    assert len(rows) == 2
    by_title = {r.judul_pekerjaan: r for r in rows}
    assert set(by_title) == {"Kasir Toko", "Office Boy"}
    # Deskripsi/persyaratan come from that position's own slide only.
    assert any("Jujur" in p for p in by_title["Kasir Toko"].persyaratan)
    assert any("Rajin" in p for p in by_title["Office Boy"].persyaratan)
    assert not any("Rajin" in p for p in by_title["Kasir Toko"].persyaratan)
    # Contact info is shared across both positions from the same post.
    assert by_title["Kasir Toko"].no_telepon == by_title["Office Boy"].no_telepon == "081234567890"


def test_clean_payload_skips_slide_with_no_distinct_position(resources):
    """A 2nd slide that names no role of its own (a QR code, a thank-you
    banner, …) does not become a phantom extra position."""
    slide1 = "KASIR TOKO\nKualifikasi:\nJujur, teliti, rapi"
    slide2 = "Scan QR di bawah ini untuk info lebih lanjut\nTerima kasih"
    record = {
        "is_job_post": True,
        "post_url": "https://www.instagram.com/p/CAROUSEL2/",
        "post_id": "2",
        "account_username": "testaccount",
        "published_at_local": "2026-08-13T08:00:00+0700",
        "province": "Lampung",
        "city": "Bandar Lampung",
        "caption": "Dibutuhkan segera\nKasir Toko\nHubungi: 0812-3456-7890",
        "image_ocr_text": slide1 + "\n\n--- image 2 ---\n" + slide2,
        "image_ocr_slides": [slide1, slide2],
        "hashtags": [],
        "mentions": [],
    }
    payload = {"province": "Lampung", "records": [record]}
    result = clean_payload(payload, "test-fixture", resources, today=_dt.date(2026, 8, 13))

    rows = result.clean + result.review
    assert len(rows) == 1
    assert rows[0].judul_pekerjaan == "Kasir Toko"


def test_clean_payload_skips_slide_repeating_same_position(resources):
    """A 2nd slide restating the same role (a repeated flyer photo) does not
    duplicate the position."""
    slide1 = "Dibutuhkan segera\nKasir Toko\nKualifikasi:\nJujur, teliti, rapi"
    slide2 = "Dibutuhkan segera\nKasir Toko\nKualifikasi:\nJujur, teliti, rapi"
    record = {
        "is_job_post": True,
        "post_url": "https://www.instagram.com/p/CAROUSEL3/",
        "post_id": "3",
        "account_username": "testaccount",
        "published_at_local": "2026-08-13T08:00:00+0700",
        "province": "Lampung",
        "city": "Bandar Lampung",
        "caption": "Dibutuhkan segera\nKasir Toko\nHubungi: 0812-3456-7890",
        "image_ocr_text": slide1 + "\n\n--- image 2 ---\n" + slide2,
        "image_ocr_slides": [slide1, slide2],
        "hashtags": [],
        "mentions": [],
    }
    payload = {"province": "Lampung", "records": [record]}
    result = clean_payload(payload, "test-fixture", resources, today=_dt.date(2026, 8, 13))

    rows = result.clean + result.review
    assert len(rows) == 1


def test_clean_payload_skips_non_job_posts(resources):
    record = {"is_job_post": False, "post_url": "x", "caption": "not a job", "province": "Lampung"}
    payload = {"province": "Lampung", "records": [record]}
    result = clean_payload(payload, "test-fixture", resources, today=_dt.date(2026, 8, 13))
    assert result.job_posts == 0
    assert len(result.clean) == 0
    assert len(result.review) == 0


# ---------------------------------------------------------------------------
# junk titles and the Deskripsi template
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("junk", [
    "Update: Kamis, 20 Agustus 2026",   # aggregator date header, 8x in one run
    "Seluruh Papua",                    # a coverage area, 11x
    "Bergabunglah Bersama Kami",        # call to action
    "PT Golqi Sukses Mulia",            # the employer
    "Galesong Group",
    "Open Position",
    "Dibutuhkan Segera",
    "Image 3",
    "Yang Profesional dan Dinamis",
])
def test_junk_never_becomes_a_job_title(junk):
    from src.cleaning.title_filter import hard_rejection_reason

    assert hard_rejection_reason(junk), f"{junk!r} should be rejected"


@pytest.mark.parametrize("title", [
    "Kasir", "Barista", "Crew Kitchen", "Staff Gudang", "Staf Administrasi",
    "Supervisor Produksi", "Sales Promoter", "Admin Online", "Kepala Toko",
])
def test_real_titles_survive_the_junk_filter(title):
    from src.cleaning.title_filter import hard_rejection_reason

    assert hard_rejection_reason(title) is None, f"{title!r} was wrongly rejected"


def test_deskripsi_template_always_has_every_section(resources):
    """Empty sections render as "-" rather than disappearing: the operator
    pastes this straight into the form, and a missing heading is harder to
    notice than an obviously empty one (docs/DESKRIPSI.MD)."""
    record = {
        "is_job_post": True,
        "post_url": "https://www.instagram.com/p/TEMPLATE1/",
        "post_id": "1",
        "account_username": "testaccount",
        "published_at_local": "2026-08-24T08:00:00+0700",
        "province": "Lampung",
        "city": "Bandar Lampung",
        "caption": "Dibutuhkan segera" + chr(10) + "Kasir Toko" + chr(10) + "Hubungi: 0812-3456-7890",
        "image_ocr_text": None,
        "hashtags": [],
        "mentions": [],
    }
    result = clean_payload({"province": "Lampung", "records": [record]},
                           "test-fixture", resources, today=_dt.date(2026, 8, 24))
    row = (result.clean + result.review)[0]
    body = row.deskripsi_template()

    assert body.startswith("WE ARE HIRING!")
    for heading in ("Benefit", "Deskripsi Pekerjaan / Tugas Utama",
                    "Lokasi / Penempatan", "Contact Person"):
        assert heading in body, f"template lost the {heading!r} section"
    assert "0812" in body or "081234567890" in body
    # Contact Person is what a reader scrolls to the bottom for; every
    # section added later goes above it, never below.
    assert body.rstrip().splitlines()[-2].strip() == "Contact Person"
    # The two optional sections are omitted, not printed as "-": this flyer
    # names no documents and leaves nothing unclassified.
    assert "Berkas" not in body
    assert "Informasi Tambahan" not in body


def test_documents_and_stray_text_leave_the_requirements_block(resources):
    """Regression for the bimbel flyer (2026-08-26 Kalimantan Barat).

    Its requirements list came back with 30 entries: the paperwork list, the
    street address, the brand, a slogan, OCR debris, a second position's
    heading, and three lines the caption and the OCR each contributed a
    slightly different reading of. Every class below was observed in that one
    record.
    """
    caption = chr(10).join([
        "Dibutuhkan Guru Bahasa Indonesia",
        "Kualifikasi:",
        "Pria dan Wanita",
        "S1, D3, D4 Pendidikan atau",
        "sesuai bidang terkait",
        "Paham Software Microsoft",
        "Surat lamaran",
        "Cv. Terbaru",
        "ijazah terakhir",
        "Pasfoto 4x6",
        "Sungai Ana, BTN Mata Bola, No.7C",
        "Smart Learning Center",
        "GURU MTK",
        "Hubungi: 0812-3456-7890",
    ])
    record = {
        "is_job_post": True,
        "post_url": "https://www.instagram.com/p/BIMBEL01/",
        "post_id": "2",
        "account_username": "testaccount",
        "published_at_local": "2026-08-26T08:00:00+0700",
        "province": "Kalimantan Barat",
        "city": "Sintang",
        "caption": caption,
        "company_name": "Smart Learning",
    }
    result = clean_payload({"province": "Kalimantan Barat", "records": [record]},
                           "test-fixture", resources, today=_dt.date(2026, 8, 26))
    row = (result.clean + result.review)[0]
    syarat = " | ".join(row.persyaratan)

    # Paperwork moved to its own section rather than posing as a criterion.
    assert any("lamaran" in b.lower() for b in row.berkas)
    assert any("ijazah" in b.lower() for b in row.berkas)
    assert "Surat lamaran" not in syarat
    assert "ijazah terakhir" not in syarat

    # The street address belongs under Lokasi, and is moved there, not lost.
    assert "BTN Mata Bola" not in syarat
    assert any("Mata Bola" in line for line in row.lokasi)

    # The employer's own name and another position's heading are not criteria.
    assert "Smart Learning Center" not in syarat
    assert "GURU MTK" not in syarat

    # A requirement the flyer's column layout cut in half is rejoined.
    assert any("sesuai bidang terkait" in line for line in row.persyaratan)
    assert "sesuai bidang terkait" not in row.persyaratan

    # ...and the real criteria are all still there.
    assert any("Pria dan Wanita" in line for line in row.persyaratan)
    assert any("Software Microsoft" in line for line in row.persyaratan)


def test_contact_person_lists_every_number_not_just_the_first(resources):
    """docs/DESKRIPSI.MD: "kalau nomor whatsapp nya ada 2 taruh aja 2 2 nya".
    Spares were being extracted and stored but never rendered."""
    record = {
        "is_job_post": True,
        "post_url": "https://www.instagram.com/p/TEMPLATE2/",
        "post_id": "2",
        "account_username": "testaccount",
        "published_at_local": "2026-08-24T08:00:00+0700",
        "province": "Lampung",
        "city": "Bandar Lampung",
        "caption": ("Dibutuhkan segera" + chr(10) + "Kasir Toko" + chr(10) +
                    "Hubungi: 0812-3456-7890 atau WA 0857-1111-2222"),
        "image_ocr_text": None,
        "hashtags": [],
        "mentions": [],
    }
    result = clean_payload({"province": "Lampung", "records": [record]},
                           "test-fixture", resources, today=_dt.date(2026, 8, 24))
    row = (result.clean + result.review)[0]
    assert len(row.kontak) >= 2, f"only got {row.kontak}"
    joined = " ".join(row.kontak)
    assert "081234567890" in joined and "085711112222" in joined


def test_placement_block_keeps_places_and_drops_flyer_chrome():
    """A published listing carried "Hati-Hati Penipuan", "SCAN", "image 2" and
    a slogan under Lokasi / Penempatan (2026-09-15): whatever sits under a
    flyer's location heading is the least predictable text in the post, so a
    line has to name a place to stay."""
    from src.cleaning.description import Noise, keeps_as_placement

    noise = Noise(chrome=frozenset({"pekalongan", "batang", "sleman", "kediri", "nganjuk", "bandung",
                                    "depok", "solo", "klaten", "jabodetabek", "parepare"}),
                  company="Warung Seafood 86", title="Account Executive (Ae)",
                  vocab=frozenset({"jujur", "rajin"}), occupations=frozenset({"kasir", "sales"}))
    for junk in ("BARU!", "Mint Z", "Bit.ly/Form ABCJTB", "SCAN", "Scan di sini", "image 2",
                 "Hati-Hati Penipuan", "Hati - hati penipuan scaming", "Go Beyond,", "OT Always On",
                 "Partner of", "sa! u", "WE A", "PT", "ACCOUNT EXECUTIVE (AE)", "Warung Seafood 86",
                 "Hingga 14 September 2026", "Pelatihan Online via ZOOM",
                 "Usia maksimal 40 Tahun", "Pendidikan minimal SMA/SMK Sederajat", "Khusus Pria",
                 "Jangan tergiur insentif yg tidak masuk akal", "BATCH 1: 10.00 WIB", "WALK-IN",
                 "bersama tim kami!", "UNTUK ANDA!", "(Varian rasa)", "Minuman Tea", "Lebih dari",
                 "Keselurhan proses rekrutment tidak memungut biaya apapun"):
        assert not keeps_as_placement(junk, noise), junk

    # The price of the accept-list, paid knowingly: a village no gazetteer
    # holds goes with the junk. Nine such lines out of 471 on the live
    # listings, and those listings still carry their city in the city column.
    for lost in ("Jabodetabekkar", "Cinambo DC", "Kuala Dua"):
        assert not keeps_as_placement(lost, noise), lost
    # Villages, districts and informal areas: no gazetteer holds them and no
    # dictionary knows them, so the rule has to let them through.
    for place in ("Jl. Insinyur H. Juanda No.84-86", "Kec. Depok, Kabupaten Sleman",
                  "Pekalongan Batang", "Penempatan: Solo dan Klaten", "Area Jabodetabek",
                  "KEDIRI & NGANJUK", "Sawangan, Kota Depok (Samping Hotel Savero)", "Bandung Raya",
                  "Patokan: sebelah deler Honda TDM Antasari", "(SEBELAH PDAM TIRTA MOEDAL)",
                  "JI. Panglima Batur (Depan Hotel Aeris)",
                  # A shop's name next to its city keeps the city: throwing the
                  # whole line out would take the only placement with it.
                  "Apotek Wayhalim, Kota Bandar Lampung", "SD Hafizh Al Qurbah Nganjuk",
                  "JI.P.Sumba No.08, dari Adipura ke selatan"):
        assert keeps_as_placement(place, noise), place


def test_the_models_address_is_preferred_over_the_regex_leftovers():
    """When a model read the post it returns one address it can point to."""
    from src.cleaning.cleaner import _placement_lines
    from src.cleaning.llm import LLMExtraction

    llm = LLMExtraction(model="m", address="Jl. Raya Solo KM 8, Klaten")
    assert _placement_lines(["Sleman"], llm) == ["Jl. Raya Solo KM 8, Klaten"]
    assert _placement_lines(["Sleman"], LLMExtraction(model="m")) == ["Sleman"]
    assert _placement_lines(["Sleman"], None) == ["Sleman"]


def test_placement_taxonomy_says_which_entry_decided():
    """Like the category taxonomy, a verdict names the stage and the entry, so
    a wrong call is traced to the JSON line responsible rather than guessed at."""
    from src.cleaning.placement import PlacementMatcher

    m = PlacementMatcher.load(places={"bandar lampung", "kediri", "banjarbaru"})
    assert m.verdict("Jl. Pendidikan No. 12").method == "alamat"
    assert m.verdict("Apotek Wayhalim, Kota Bandar Lampung").keep
    assert m.verdict("KEDIRI").method == "tempat"
    assert m.verdict("Patokan: sebelah deler Honda").method == "penempatan"
    # "never" overrules the rest: this one says lokasi and means a form.
    v = m.verdict("Lokasi pendaftaran: bit.ly/xyz")
    assert not v.keep and v.method == "never" and "bit" in v.matched
    assert m.verdict("Usia maksimal 40 Tahun").method == "syarat"
    # The boundary that stage names depend on: "Gg." the alley must not be
    # found inside "bertanggung jawab", which published a duty as a placement.
    assert m.verdict("Gg. Mawar No. 12").method == "alamat"
    assert m.verdict("Bertanggung jawab terhadap penanganan barang").method == "syarat"


def test_placement_taxonomy_refuses_a_broken_config():
    """A typo in the taxonomy should fail loudly, as categories.json does."""
    import pytest

    from src.cleaning.placement import PlacementMatcher

    with pytest.raises(ValueError, match="no 'alamat' section"):
        PlacementMatcher({"never": {}, "penempatan": {}})
    with pytest.raises(ValueError, match="not a list"):
        PlacementMatcher({"never": {"x": "bukan daftar"}, "alamat": {}, "penempatan": {}})
    with pytest.raises(ValueError, match="not a pattern"):
        PlacementMatcher({"never": {"x": ["(belum ditutup"]}, "alamat": {}, "penempatan": {}})


def test_contact_person_writes_a_wa_link_as_its_number_once():
    """2026-12-08: Kingwash Laundry showed 081985281435 and https://wa.me/6281985281435."""
    from src.cleaning.cleaner import _contact_lines
    lines = _contact_lines("081985281435", [], None, [], {
        "whatsapp": ["https://wa.me/6281985281435", "wa.me/6285711112222?text=Halo 123",
                     "https://chat.whatsapp.com/AbCdEf"],
        "urls": ["https://bit.ly/loker-kingwash", "https://api.whatsapp.com/send?phone=6281985281435"]})
    assert lines == ["081985281435", "085711112222", "https://chat.whatsapp.com/AbCdEf",
                     "https://bit.ly/loker-kingwash"]
