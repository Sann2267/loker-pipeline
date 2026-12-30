"""Job-vacancy classification and confidence scoring."""

from __future__ import annotations

import pytest

from src.extraction.job import JobClassifier


@pytest.fixture()
def clf(keywords):
    return JobClassifier(keywords, {"minimum_confidence": 0.60,
                                    "score_midpoint": 3.0, "score_steepness": 1.6})


class TestPositiveClassification:
    def test_real_vacancy_caption_is_a_job_post(self, clf, sample_captions):
        caption = sample_captions[list(sample_captions)[0]]
        result = clf.classify(caption, [])
        assert result.is_job_post
        assert result.confidence >= 0.60

    def test_all_real_captions_classify_as_jobs(self, clf, sample_captions):
        """Every fixture caption came from a loker account — all should pass."""
        results = {code: clf.classify(text, []) for code, text in sample_captions.items()}
        failed = {c: round(r.confidence, 3) for c, r in results.items() if not r.is_job_post}
        assert not failed, f"real vacancy captions scored below threshold: {failed}"

    @pytest.mark.parametrize("text", [
        "Lowongan Kerja Admin Gudang di Bandung, kirim CV ke hrd@example.com",
        "LOKER TERBARU! Dibutuhkan segera kasir minimal SMA",
        "OPEN RECRUITMENT staff marketing, kualifikasi: usia maks 27 tahun",
        "We are hiring! Barista full time, gaji UMR",
    ])
    def test_obvious_vacancies(self, clf, text):
        assert clf.classify(text, []).is_job_post

    def test_stylised_unicode_still_matches(self, clf):
        """𝙇𝙊𝙒𝙊𝙉𝙂𝘼𝙉 𝙆𝙀𝙍𝙅𝘼 must fold to plain text before matching."""
        styled = "𝙇𝙊𝙒𝙊𝙉𝙂𝘼𝙉 𝙆𝙀𝙍𝙅𝘼 — dibutuhkan admin, kirim CV"
        assert clf.classify(styled, []).is_job_post

    def test_hashtags_alone_can_carry_the_signal(self, clf):
        result = clf.classify("Cek info lengkapnya ya", ["LowonganKerja", "LokerBandung", "Dibutuhkan"])
        assert result.is_job_post

    def test_ocr_text_contributes(self, clf, ocr_sample):
        """A caption-less flyer becomes classifiable only via OCR."""
        without = clf.classify("", [], ocr_text=None)
        with_ocr = clf.classify("", [], ocr_text=ocr_sample)
        assert not without.is_job_post
        assert with_ocr.is_job_post
        assert with_ocr.confidence > without.confidence


class TestNegativeClassification:
    @pytest.mark.parametrize("text", [
        "Selamat pagi semuanya, semoga harimu menyenangkan",
        "Promo diskon 50% khusus hari ini di toko kami!",
        "Foto pemandangan indah di puncak gunung",
        "",
    ])
    def test_unrelated_content_is_not_a_job_post(self, clf, text):
        assert not clf.classify(text, []).is_job_post

    def test_scam_and_ad_content_is_penalised(self, clf):
        """'Loker' appears, but so do negative markers — must not classify."""
        scam = ("LOWONGAN KERJA?? Jangan tertipu! Kami menyediakan jasa pembuatan cv "
                "profesional dan kelas online tips interview. Giveaway juga!")
        result = clf.classify(scam, [])
        assert result.negatives
        assert not result.is_job_post

    def test_occupation_word_alone_is_not_enough(self, clf):
        """'admin' in passing must not create a vacancy."""
        assert not clf.classify("Hubungi admin untuk info produk ya", []).is_job_post

    def test_layoff_news_is_not_a_vacancy(self, clf):
        text = "Berita: gelombang PHK melanda industri tekstil, ribuan karyawan kena PHK"
        assert not clf.classify(text, []).is_job_post


class TestScoring:
    def test_repetition_does_not_inflate_the_score(self, clf):
        once = clf.classify("lowongan kerja admin", [])
        many = clf.classify("lowongan kerja " * 20 + "admin", [])
        assert once.raw_score == many.raw_score

    def test_confidence_is_bounded(self, clf, sample_captions):
        for text in sample_captions.values():
            assert 0.0 <= clf.classify(text, []).confidence <= 1.0

    def test_more_signals_means_more_confidence(self, clf):
        weak = clf.classify("loker", [])
        strong = clf.classify(
            "Lowongan kerja dibutuhkan admin, kualifikasi min SMA, "
            "gaji UMR, kirim CV, full time", [])
        assert strong.confidence > weak.confidence

    def test_threshold_is_configurable(self, keywords):
        text = "hiring staff"
        strict = JobClassifier(keywords, {"minimum_confidence": 0.95})
        loose = JobClassifier(keywords, {"minimum_confidence": 0.05})
        assert not strict.classify(text, []).is_job_post
        assert loose.classify(text, []).is_job_post

    def test_signals_are_reported_for_auditing(self, clf):
        result = clf.classify("Lowongan kerja: dibutuhkan kasir", [])
        assert any(s.startswith("strong:") for s in result.signals)
