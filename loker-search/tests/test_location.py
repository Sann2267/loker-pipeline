"""Province and city detection."""

from __future__ import annotations

import pytest

from src.extraction.location import LocationDetector


@pytest.fixture()
def detector(locations):
    return LocationDetector(locations, {
        "weights": {"caption_province": 3.0, "caption_city": 2.5,
                    "hashtag_province": 2.5, "hashtag_city": 2.0,
                    "ocr_province": 2.0, "ocr_city": 1.75,
                    "ig_geotag": 1.5, "account_province": 1.0},
        "ambiguous_penalty": 0.35,
        "min_province_score": 1.0,
    })


class TestProvinceMatching:
    @pytest.mark.parametrize("text,province", [
        ("Lowongan kerja di Jawa Barat", "Jawa Barat"),
        ("Loker area Jabar", "Jawa Barat"),
        ("Dibutuhkan staff di DKI Jakarta", "DKI Jakarta"),
        ("Penempatan Sumatera Utara", "Sumatera Utara"),
        ("Lokasi kerja: Nusa Tenggara Timur", "Nusa Tenggara Timur"),
        ("Loker Papua Barat Daya", "Papua Barat Daya"),
    ])
    def test_explicit_province_name(self, detector, text, province):
        assert detector.detect(caption=text).province == province

    def test_all_38_provinces_are_indexed(self, detector, locations):
        names = {p["name"] for p in locations["provinces"]}
        assert len(names) == 38
        indexed = {a.province for a in detector.aliases}
        assert names == indexed


class TestCityMatching:
    @pytest.mark.parametrize("text,province,city", [
        ("Loker Bandung", "Jawa Barat", "Bandung"),
        ("Dibutuhkan di Cikarang", "Jawa Barat", "Kabupaten Bekasi"),
        ("Lokasi: Surabaya", "Jawa Timur", "Surabaya"),
        ("Penempatan Denpasar", "Bali", "Denpasar"),
        ("Loker Makassar", "Sulawesi Selatan", "Makassar"),
        ("area Batam", "Kepulauan Riau", "Batam"),
    ])
    def test_city_resolves_to_its_province(self, detector, text, province, city):
        result = detector.detect(caption=text)
        assert result.province == province
        assert result.city == city

    def test_longest_alias_wins(self, detector):
        """'Bandung Barat' must not be scored as plain 'Bandung'."""
        result = detector.detect(caption="Lowongan di Bandung Barat, Padalarang")
        assert result.province == "Jawa Barat"
        assert result.city == "Bandung Barat"

    def test_jakarta_subdistricts_resolve(self, detector):
        result = detector.detect(caption="Loker daerah Kelapa Gading")
        assert result.province == "DKI Jakarta"
        assert result.city == "Jakarta Utara"


class TestAmbiguity:
    def test_ambiguous_word_alone_does_not_win(self, detector):
        """'batu' as a common noun must not label the post Jawa Timur."""
        result = detector.detect(caption="Kirim lamaran, jangan sampai kena batu sandungan")
        assert result.province != "Jawa Timur" or result.confidence < 0.5

    def test_geo_prefix_restores_full_weight(self, detector):
        result = detector.detect(caption="Lowongan di Kota Batu")
        assert result.province == "Jawa Timur"

    def test_hashtag_treats_ambiguous_as_certain(self, detector):
        """Inside #LokerBatu, 'batu' is a place, not a stone."""
        result = detector.detect(caption="Info lengkap di bio", hashtags=["LokerBatu"])
        assert result.province == "Jawa Timur"

    def test_kuningan_jakarta_vs_kuningan_jabar(self, detector):
        jakarta = detector.detect(caption="Lowongan di Kuningan Jakarta Selatan")
        assert jakarta.province == "DKI Jakarta"


class TestMultiSourceVoting:
    def test_hashtags_are_split_before_matching(self, detector):
        result = detector.detect(caption="Info loker", hashtags=["LokerCimahiSelatan"])
        assert result.province == "Jawa Barat"
        assert result.city == "Cimahi"

    def test_ocr_text_supplies_the_location(self, detector, ocr_sample):
        """The caption may omit what the flyer states — here 'Melong, Cimahi Selatan'."""
        result = detector.detect(caption="Info lengkap di gambar", ocr_text=ocr_sample)
        assert result.province == "Jawa Barat"

    def test_ig_geotag_contributes(self, detector):
        result = detector.detect(caption="Dibutuhkan segera",
                                 ig_location_name="Kota Bandung Jawa Barat Indonesia")
        assert result.province == "Jawa Barat"

    def test_account_province_is_the_weakest_signal(self, detector):
        """Explicit text must beat the crawling account's own province."""
        result = detector.detect(caption="Lowongan kerja di Surabaya",
                                 account_province="Jawa Barat")
        assert result.province == "Jawa Timur"

    def test_signals_combine(self, detector):
        result = detector.detect(
            caption="Loker Bandung", hashtags=["LokerBandung"],
            ig_location_name="Kota Bandung Jawa Barat Indonesia",
            account_province="Jawa Barat",
        )
        assert result.province == "Jawa Barat"
        assert result.confidence > 0.8


class TestNoGuessing:
    def test_no_location_signal_yields_null(self, detector):
        result = detector.detect(caption="Dibutuhkan segera karyawan baru")
        assert result.province is None
        assert result.city is None

    def test_empty_input_yields_null(self, detector):
        result = detector.detect()
        assert result.province is None
        assert result.confidence == 0.0

    def test_evidence_is_recorded(self, detector):
        result = detector.detect(caption="Loker Bandung")
        assert result.evidence
        assert any("bandung" in e for e in result.evidence)
