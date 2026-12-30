"""Caption / OCR structured extraction and contact harvesting."""

from __future__ import annotations

import pytest

from src.extraction.caption import CaptionExtractor
from src.extraction.contact import ContactExtractor
from src.extraction import hashtags as hashtag_utils
from src.ocr.parser import OCRTextParser, merge_caption_and_ocr
from src.utils.text import repair_ocr_spacing, split_hashtag


@pytest.fixture()
def extractor(keywords):
    return CaptionExtractor(keywords)


@pytest.fixture()
def contacts(keywords):
    return ContactExtractor(keywords)


class TestJobTitle:
    def test_explicit_label(self, extractor):
        assert "Admin Gudang" in (extractor.extract_job_title("Posisi: Admin Gudang\nGaji: UMR") or "")

    def test_hiring_headline(self, extractor):
        title = extractor.extract_job_title("WE ARE HIRING — CREATIVE\n\nDenim Goods Dept.")
        assert title and "CREATIVE" in title.upper()

    def test_dibutuhkan_headline(self, extractor):
        title = extractor.extract_job_title("Dibutuhkan Barista untuk cafe kami")
        assert title and "barista" in title.lower()

    def test_no_title_returns_none_not_a_guess(self, extractor):
        assert extractor.extract_job_title("Selamat pagi semuanya") is None

    @pytest.mark.parametrize("text", [
        "Dibuka lowongan kerja berikut ini",     # would capture "ini"
        "DIBUTUHKAN SEGERA!!",                   # would capture "SEGERA!!"
        "Dicari untuk posisi sbb",               # would capture "sbb"
        "Lowongan kerja terbaru",                # would capture "terbaru"
    ])
    def test_filler_is_rejected_rather_than_stored(self, extractor, text):
        """Regression: headline patterns captured connector words as titles."""
        assert extractor.extract_job_title(text) is None

    def test_connector_prefix_is_stripped(self, extractor):
        title = extractor.extract_job_title("Dicari untuk posisi Admin AR Mitra")
        assert title and title.lower().startswith("admin")

    def test_empty_input(self, extractor):
        assert extractor.extract_job_title("") is None


class TestCompany:
    @pytest.mark.parametrize("text,expected", [
        ("PT Maju Bersama membuka lowongan", "PT Maju"),
        ("Perusahaan: Toko Sinar Jaya", "Toko Sinar Jaya"),
    ])
    def test_extracts_company(self, extractor, text, expected):
        got = extractor.extract_company(text)
        assert got and expected.split()[0].lower() in got.lower()

    def test_absent_company_is_none(self, extractor):
        assert extractor.extract_company("Dibutuhkan kasir, hubungi kami") is None


class TestEmploymentType:
    @pytest.mark.parametrize("text,label", [
        ("Status: Full Time", "Full Time"),
        ("Part time, 4 jam sehari", "Part Time"),
        ("Program magang 6 bulan", "Magang/Internship"),
        ("Karyawan kontrak PKWT", "Kontrak"),
    ])
    def test_detects_type(self, extractor, text, label):
        assert extractor.extract_employment_type(text) == label

    def test_unstated_is_none(self, extractor):
        assert extractor.extract_employment_type("Dibutuhkan kasir") is None


class TestSalary:
    @pytest.mark.parametrize("text", [
        "Gaji: Rp 3.000.000",
        "Gaji Rp 3.500.000 - Rp 5.000.000",
        "Salary: Rp 4jt",
        "Gaji sesuai UMR",
    ])
    def test_finds_salary(self, extractor, text):
        assert extractor.extract_salary(text) is not None

    def test_raw_text_is_preserved_not_reformatted(self, extractor):
        got = extractor.extract_salary("Gaji: Rp 3.000.000")
        assert "3.000.000" in got

    def test_absent_salary_is_none(self, extractor):
        assert extractor.extract_salary("Dibutuhkan kasir segera") is None


class TestSections:
    CAPTION = """WE ARE HIRING — ADMIN

KUALIFIKASI
- Pria/Wanita maks 27 tahun
- Minimal SMA/SMK

JOBDESC
- Input data harian
- Membuat laporan

CARA MELAMAR
Kirim CV ke hrd@example.com
"""

    def test_requirements_section(self, extractor):
        fields = extractor.extract(self.CAPTION)
        assert fields.requirements and "27 tahun" in fields.requirements

    def test_description_section(self, extractor):
        fields = extractor.extract(self.CAPTION)
        assert fields.description and "Input data" in fields.description

    def test_application_section(self, extractor):
        fields = extractor.extract(self.CAPTION)
        assert fields.application_method and "hrd@example.com" in fields.application_method

    def test_sections_do_not_bleed_into_each_other(self, extractor):
        fields = extractor.extract(self.CAPTION)
        assert "Input data" not in (fields.requirements or "")

    def test_inline_labelled_field_does_not_swallow_the_rest(self, extractor):
        """Regression: '💼 Benefit: Gaji Pokok' absorbed every following line
        on a real caption, dragging in the email and hashtags.

        The value now lands in `benefits` rather than `salary`: 'benefit',
        'fasilitas' and 'tunjangan' were moved out of the salary markers so a
        benefit block stops being truncated by the 3-line salary cap. What this
        test actually guards — that an inline heading does not swallow the rest
        of the post — is unchanged, and is asserted against whichever field the
        heading legitimately fills.
        """
        caption = (
            "WE ARE HIRING — CREATIVE\n\n"
            "📍 Melong, Cimahi Selatan\n"
            "⏰ Full-time\n"
            "💼 Benefit: Gaji Pokok\n\n"
            "Bagi kandidat yang memenuhi kualifikasi, silakan kirim CV melalui:\n\n"
            "📩 tokocontohjaya@gmail.com\n"
            "#WeAreHiring #LokerCimahi\n"
        )
        fields = extractor.extract(caption)
        captured = fields.sections.get("benefits")
        assert captured == "Gaji Pokok"
        assert "gmail.com" not in (captured or "")
        assert "#" not in (captured or "")
        assert "gmail.com" not in (fields.salary or "")

    def test_salary_section_is_line_capped(self, extractor):
        """Regression: OCR of a two-column flyer has no blank lines, so a 'GAJI'
        heading absorbed the address and phone number from the next column."""
        ocr_like = ("GAJI\n"
                    "Rp.1.500.000-2.000.000\n"
                    "Jl. M.Asih, Mekarwangi, Bandung\n"
                    "Kirim lamaran ke WA: 081118576229\n"
                    "@infolokerbandung\n")
        salary = extractor.extract(ocr_like).salary
        assert salary and "1.500.000" in salary
        assert "@" not in salary and salary.count("\n") <= 2

    def test_heading_ending_in_a_colon_opens_a_section(self, extractor):
        """Regression: 'silakan kirim CV melalui:' was matched as a complete
        one-line value, so the address on the next line was lost."""
        caption = ("Dibutuhkan admin.\n\n"
                   "Silakan kirim CV melalui:\n"
                   "hrd@example.com\n")
        fields = extractor.extract(caption)
        assert fields.application_method and "hrd@example.com" in fields.application_method

    def test_all_caps_flyer_still_produces_sections(self, extractor):
        """Regression, and the single largest source of silent data loss.

        Indonesian job flyers are usually typeset entirely in capitals. The
        old rule treated any short ALL-CAPS line as an unmapped heading, so on
        those flyers every body line closed the section it belonged to and
        split_sections returned {} -- 65 of 667 real posts produced literally
        nothing, and 71% of all caption/OCR lines reached no bucket at all.
        """
        flyer = ("KUALIFIKASI" + chr(10) +
                 "WANITA" + chr(10) +
                 "USIA MAX 25 TAHUN" + chr(10) +
                 "PENDIDIKAN MIN SMA" + chr(10) +
                 "BENEFIT" + chr(10) +
                 "GAJI POKOK" + chr(10) +
                 "BPJS" + chr(10))
        sections = extractor.split_sections(flyer)
        assert sections, "an all-caps flyer must not come back empty"
        assert "WANITA" in sections.get("requirements", "")
        assert "USIA MAX 25 TAHUN" in sections.get("requirements", "")
        # "GAJI POKOK" is itself a salary heading, so BPJS lands under
        # salary rather than benefits. Both feed the template's Benefit
        # block, so either is correct -- what matters is that neither the
        # heading nor the line under it was thrown away.
        pay = sections.get("benefits", "") + sections.get("salary", "")
        assert "BPJS" in pay

    def test_unmatched_text_is_kept_not_discarded(self, extractor):
        """Text before the first heading used to vanish with no record."""
        from src.extraction.caption import UNCLASSIFIED

        caption = ("DIBUTUHKAN SEGERA" + chr(10) +
                   "Toko Sembako Makmur" + chr(10) +
                   "KUALIFIKASI:" + chr(10) +
                   "Jujur dan rajin" + chr(10))
        sections = extractor.split_sections(caption)
        assert "Jujur dan rajin" in sections.get("requirements", "")
        assert "Toko Sembako Makmur" in sections.get(UNCLASSIFIED, "")

    def test_compound_heading_with_separator_is_recognised(self, extractor):
        """'SYARAT/KUALIFIKASI:' is one heading written as two and matched
        nothing before, taking a whole requirements block down with it."""
        caption = ("SYARAT/KUALIFIKASI:" + chr(10) +
                   "Minimal SMA" + chr(10) +
                   "Bisa komputer" + chr(10))
        sections = extractor.split_sections(caption)
        assert "Minimal SMA" in sections.get("requirements", "")

    def test_jobdesk_spelling_is_recognised(self, extractor):
        """'jobdesk' outnumbers 'jobdesc' on real flyers but was unmapped."""
        caption = ("JOBDESK" + chr(10) + "Melayani pelanggan" + chr(10))
        sections = extractor.split_sections(caption)
        assert "Melayani pelanggan" in sections.get("description", "")

    def test_real_captions_extract_something(self, extractor, sample_captions):
        """Across 12 real vacancy captions, most should yield ≥1 structured field."""
        hits = 0
        for text in sample_captions.values():
            fields = extractor.extract(text)
            if any([fields.job_title, fields.requirements, fields.description,
                    fields.salary, fields.employment_type, fields.application_method]):
                hits += 1
        assert hits >= len(sample_captions) * 0.7


class TestContacts:
    def test_email(self, contacts):
        got = contacts.extract("Kirim CV ke tokocontohjaya@gmail.com")
        assert got["emails"] == ["tokocontohjaya@gmail.com"]

    @pytest.mark.parametrize("raw,normalized", [
        ("0822-8850-5756", "+6282288505756"),
        ("+62 822 8850 5756", "+6282288505756"),
        ("082288505756", "+6282288505756"),
    ])
    def test_phone_normalisation(self, contacts, raw, normalized):
        assert contacts.normalize_phone(raw) == normalized

    def test_raw_phone_is_preserved(self, contacts):
        got = contacts.extract("WA: 0822-8850-5756")
        assert "0822-8850-5756" in got["raw_phones"]
        assert "+6282288505756" in got["phones"]

    def test_whatsapp_link(self, contacts):
        got = contacts.extract("Daftar: https://wa.me/6281234567890")
        assert got["whatsapp"] == ["https://wa.me/6281234567890"]

    def test_wa_link_is_not_duplicated_as_a_url(self, contacts):
        got = contacts.extract("https://wa.me/6281234567890")
        assert "urls" not in got

    def test_no_contact_returns_none(self, contacts):
        assert contacts.extract("Dibutuhkan kasir") is None

    def test_harvests_from_ocr_too(self, contacts, ocr_sample):
        got = contacts.extract(None, ocr_sample)
        assert got and got.get("emails")


class TestHashtags:
    def test_extracted_and_deduplicated(self):
        tags, _ = hashtag_utils.parse("#Loker #LokerBandung #Loker info")
        assert tags == ["Loker", "LokerBandung"]

    @pytest.mark.parametrize("tag,expected", [
        ("LokerCimahi", "loker cimahi"),
        ("loker_bandung", "loker bandung"),
        ("LokerBandung2026", "loker bandung 2026"),
    ])
    def test_splitting(self, tag, expected):
        assert split_hashtag(tag) == expected

    def test_mentions(self):
        _, mentions = hashtag_utils.parse("Info dari @infolokerbandung dan @loker.bdg")
        assert "infolokerbandung" in mentions and "loker.bdg" in mentions

    def test_email_domain_is_not_a_mention(self):
        """Regression: 'hrd@gmail.com' produced a mention of 'gmail.com'."""
        _, mentions = hashtag_utils.parse("Kirim ke tokocontohjaya@gmail.com atau DM @lokerbdg")
        assert "gmail.com" not in mentions
        assert "lokerbdg" in mentions


class TestOCRParsing:
    @pytest.mark.parametrize("raw,expected", [
        # case boundary — the signal we can trust
        ("kontenkreatifuntukMediaSosial", "untuk Media Sosial"),
        # letter/digit boundary
        ("maks27tahun", "maks 27 tahun"),
        # after punctuation
        ("video(pre,production)", "video (pre, production)"),
    ])
    def test_spacing_repair_at_confident_boundaries(self, raw, expected):
        assert expected in repair_ocr_spacing(raw)

    def test_spacing_repair_splits_glued_lowercase_words_via_vocabulary(self):
        """'membuatkonsep' has no case/digit/punctuation boundary to split on,
        but every piece is a known word (src/utils/wordsplit.py), so the
        vocabulary pass — not the shape rules — recovers the spacing.

        This is the fix for the dominant real-world failure mode: ~88% of OCR'd
        flyers in the diagnosed corpus had this exact kind of glued run (see
        recon/README.md OCR section).
        """
        assert repair_ocr_spacing("membuatkonsep dan") == "membuat konsep dan"

    def test_spacing_repair_leaves_unrecognisable_runs_alone(self):
        """A run that does NOT fully segment into known words is left untouched
        — guessing would corrupt a company name, a street, or a genuine OCR
        character error into plausible-looking nonsense. See MIN_KNOWN_COVERAGE
        in src/utils/wordsplit.py for exactly how much of a run must resolve to
        known words before a split is trusted at all.
        """
        assert repair_ocr_spacing("xqzflorpwibblegonk") == "xqzflorpwibblegonk"

    @pytest.mark.parametrize("intact", ["D3", "S1", "SMA/SMK", "S2", "D4"])
    def test_spacing_repair_preserves_qualification_codes(self, intact):
        """Regression: 'Minimal SMA/SMK (D3/S1)' came out as 'SMA/s MK (D 3/S 1)'.

        Short letter runs (<3) before a digit are left alone; that is exactly
        the shape Indonesian education codes take.
        """
        assert repair_ocr_spacing(intact) == intact

    def test_spacing_repair_still_splits_longer_letter_runs(self):
        """The 3-letter guard is a trade-off, not a blanket exemption: a real
        word glued to a number must still separate."""
        assert repair_ocr_spacing("maks27tahun") == "maks 27 tahun"

    def test_raw_text_is_never_mutated(self, keywords, ocr_sample):
        parser = OCRTextParser(keywords)
        before = ocr_sample
        parser.parse(ocr_sample)
        assert ocr_sample == before

    def test_real_ocr_yields_fields(self, keywords, ocr_sample):
        fields = OCRTextParser(keywords).parse(ocr_sample)
        assert any([fields.job_title, fields.requirements, fields.description,
                    fields.employment_type, fields.salary])

    def test_ocr_finds_what_the_caption_lacks(self, keywords, ocr_sample):
        """The flyer states 'Fulltime'; a bare caption does not."""
        assert OCRTextParser(keywords).parse(ocr_sample).employment_type is not None

    def test_empty_ocr_is_safe(self, keywords):
        fields = OCRTextParser(keywords).parse(None)
        assert fields.job_title is None


class TestMerge:
    def test_caption_wins_over_ocr(self, keywords):
        cap = CaptionExtractor(keywords).extract("Posisi: Admin Gudang")
        ocr = OCRTextParser(keywords).parse("POSISI: Kasir")
        merged, source = merge_caption_and_ocr(cap, ocr)
        assert "Admin" in merged.job_title
        assert source in ("caption", "caption+ocr")

    def test_ocr_fills_caption_gaps(self, keywords, ocr_sample):
        cap = CaptionExtractor(keywords).extract("Info lengkap di gambar ya")
        ocr = OCRTextParser(keywords).parse(ocr_sample)
        merged, source = merge_caption_and_ocr(cap, ocr)
        assert source in ("ocr", "caption+ocr")
        assert any([merged.employment_type, merged.requirements, merged.job_title])

    def test_nothing_anywhere_reports_none(self, keywords):
        empty = CaptionExtractor(keywords).extract("")
        merged, source = merge_caption_and_ocr(empty, empty)
        assert source == "none"
