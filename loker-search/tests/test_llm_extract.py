"""The LLM extractor: validation against the source, rotation, cache, and how
its answers land in clean rows. No network -- a fake transport answers."""

from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

import pytest

from src.cleaning import llm as llm_mod
from src.cleaning.cleaner import clean_payload
from src.cleaning.llm import LLMExtractor, LLMRateLimited, LLMError, validate
from src.cleaning.main import build_resources

ROOT = Path(__file__).resolve().parents[1]
TODAY = _dt.date(2026, 9, 7)


@pytest.fixture(scope="module")
def resources():
    return build_resources(ROOT / "config")


@pytest.fixture
def categories(resources):
    return resources.taxonomy.categories


RECORD = {
    "post_id": "1",
    "post_url": "https://www.instagram.com/p/AAA/",
    "account_username": "lokerdemak",
    "is_job_post": True,
    "published_at_local": "2026-09-06T08:00:00+07:00",
    "province": "Jawa Tengah",
    "city": None,
    "caption": "WE ARE HIRING - AREA DEMAK\nMakmur Jaya membuka lowongan:\nQuality Control (2 Orang)\n"
               "Staff Warehouse (1 Orang)\nKirim CV ke hrga.contohjaya@gmail.com atau WA 0858-4768-0415 (Dina)",
    "image_ocr_text": "CV.MAKMUR JAYA\nLOWONGAN KERJA\nPOSITION:\n-STAFF WAREHOUSE\nREQUIREMENTS:\n-Usia maks.30 tahun\n"
                      "-Pengalaman min.1 tahun di gudang\nJOB TASKS:\n-Menerima & mencatat barang\n-Stock opname berkala\n"
                      "Alamat: Jl. Demak-Purwodadi KM 8, Kec. Wonosalam, Kab. Demak\nPaling lambat 20 September 2026",
    "image_ocr_slides": [],
    "contact_information": {"phones": ["085847680415"], "emails": ["hrga.contohjaya@gmail.com"]},
}

ANSWER = {
    "company": "CV. Makmur Jaya",
    "positions": [
        {"title": "Staff Warehouse", "category": "Manufaktur & Produksi",
         "duties": ["- Menerima & mencatat barang masuk/keluar", "Stock opname berkala"],
         "requirements": ["Usia maks. 30 tahun", "Pengalaman min. 1 tahun di gudang"],
         "benefits": [], "education": "SMA/SMK", "experience_years_min": 1,
         "job_type": "Penuh Waktu", "salary_min": None, "salary_max": None},
        {"title": "Quality Control", "category": "Manufaktur & Produksi", "duties": [],
         "requirements": [], "benefits": [], "education": None, "experience_years_min": None,
         "job_type": None, "salary_min": 2500000, "salary_max": None},
        {"title": "WE ARE HIRING", "category": "Lainnya"},
    ],
    "whatsapp": ["0858-4768-0415", "0812-9999-0000"],
    "emails": ["hrga.contohjaya@gmail.com", "hrd@invented.com"],
    "pic_name": "Dina",
    "city": "Demak", "province": "Jawa Tengah",
    "address": "Jl. Demak-Purwodadi KM 8, Kec. Wonosalam, Kab. Demak",
    "deadline": "2026-09-20",
}


class FakeTransport:
    """Scripted answers per model; an Exception instance is raised instead."""

    def __init__(self, script):
        self.script = dict(script)
        self.calls: list[str] = []

    def complete(self, model, system, user, *, max_tokens, temperature=0.0):
        self.calls.append(model)
        answer = self.script.get(model)
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise LLMError(f"{model}: no scripted answer")
        return json.dumps(answer), {"prompt_tokens": 800, "completion_tokens": 300}, {}


class TestValidation:
    def test_keeps_what_the_source_vouches_for(self, categories):
        out = validate(ANSWER, RECORD, categories, model="m", today=TODAY)
        assert out.company == "CV. Makmur Jaya"
        assert out.whatsapp == ["085847680415"]           # the invented second number is gone
        assert out.emails == ["hrga.contohjaya@gmail.com"]
        assert out.pic_name == "Dina"
        assert out.deadline == "2026-09-20"
        assert [p.title for p in out.positions] == ["Staff Warehouse", "Quality Control"]
        assert out.positions[0].duties == ["Menerima & mencatat barang masuk/keluar", "Stock opname berkala"]
        assert out.positions[0].experience_years_min == 1
        assert out.positions[1].salary_min == 2500000
        assert any("0812-9999-0000" in n for n in out.notes)
        assert any("WE ARE HIRING" in n for n in out.notes)

    def test_heading_company_and_bad_category_are_dropped(self, categories):
        raw = {"company": "WE ARE HIRING!", "positions": [{"title": "Kasir", "category": "Logistik & Gudang"}],
               "whatsapp": [], "emails": [], "deadline": "2020-01-01"}
        out = validate(raw, RECORD, categories, model="m", today=TODAY)
        assert out.company is None
        assert out.positions[0].category is None
        assert out.deadline is None

    def test_phone_written_differently_but_present_in_digits(self, categories):
        raw = {"positions": [], "whatsapp": ["+62 858 4768 0415"]}
        out = validate(raw, RECORD, categories, model="m", today=TODAY)
        assert out.whatsapp == ["085847680415"]

    def test_age_range_is_not_experience_and_enums_are_checked(self, categories):
        raw = {"positions": [{"title": "Admin", "category": "Administrasi & Sekretariat",
                              "experience_years_min": 18, "education": "s1", "job_type": "fulltime"}]}
        out = validate(raw, RECORD, categories, model="m", today=TODAY)
        p = out.positions[0]
        assert p.experience_years_min is None and p.education == "S1" and p.job_type is None


class TestExtractor:
    def test_rotates_past_a_rate_limited_model_and_caches(self, tmp_path, categories):
        transport = FakeTransport({
            "openai/gpt-oss-120b": LLMRateLimited("openai/gpt-oss-120b", 30),
            "qwen/qwen3.6-27b": ANSWER,
        })
        ex = LLMExtractor({"models": ["openai/gpt-oss-120b", "qwen/qwen3.6-27b"]}, categories,
                          transport=transport, cache_dir=tmp_path, today=TODAY)
        first = ex.extract(RECORD)
        assert first is not None and first.model == "qwen/qwen3.6-27b" and not first.cached
        assert transport.calls == ["openai/gpt-oss-120b", "qwen/qwen3.6-27b"]
        second = ex.extract(RECORD)
        assert second is not None and second.cached and second.company == "CV. Makmur Jaya"
        assert transport.calls == ["openai/gpt-oss-120b", "qwen/qwen3.6-27b"]  # no new call
        assert ex.stats["cache_hits"] == 1 and ex.stats["rate_limited"] == 1
        # The cooled-down model is skipped outright on the next fresh record.
        other = dict(RECORD, post_id="2", caption=RECORD["caption"] + " (repost)")
        ex.extract(other)
        assert transport.calls[-1] == "qwen/qwen3.6-27b" and transport.calls.count("openai/gpt-oss-120b") == 1

    def test_no_key_means_unavailable_not_an_error(self, categories, tmp_path, monkeypatch):
        monkeypatch.delenv("GROQ_API_KEY", raising=False)
        monkeypatch.setattr(llm_mod, "ROOT", tmp_path)  # no .env there either
        ex = LLMExtractor({}, categories, cache_dir=tmp_path, today=TODAY)
        assert not ex.available and "GROQ_API_KEY" in ex.reason_unavailable
        assert ex.extract(RECORD) is None

    def test_posts_without_a_phone_are_not_sent(self, categories, tmp_path):
        transport = FakeTransport({"openai/gpt-oss-120b": ANSWER})
        ex = LLMExtractor({"models": ["openai/gpt-oss-120b"]}, categories, transport=transport,
                          cache_dir=tmp_path, today=TODAY)
        silent = dict(RECORD, caption="Lowongan kerja, info di DM", image_ocr_text="", contact_information={})
        assert not ex.wants(silent) and ex.stats["skipped_no_phone"] == 1
        assert ex.wants(RECORD)

    def test_bad_json_falls_through_to_regex(self, categories, tmp_path):
        class Garbage:
            def complete(self, *a, **k):
                return "not json", {}, {}
        ex = LLMExtractor({"models": ["x"]}, categories, transport=Garbage(), cache_dir=tmp_path, today=TODAY)
        assert ex.extract(RECORD) is None and ex.stats["bad_json"] == 1

    def test_env_file_supplies_the_key(self, tmp_path):
        (tmp_path / ".env").write_text('GROQ_API_KEY="gsk_test_value"\n', encoding="utf-8")
        assert llm_mod.load_api_key("GROQ_API_KEY", env_file=tmp_path / ".env") == "gsk_test_value"


class TestCleanIntegration:
    def _payload(self):
        return {"province": "Jawa Tengah", "records": [RECORD]}

    def test_llm_rows_replace_regex_rows(self, resources, categories, tmp_path):
        ex = LLMExtractor({"models": ["m"]}, categories, transport=FakeTransport({"m": ANSWER}),
                          cache_dir=tmp_path, today=TODAY)
        result = clean_payload(self._payload(), "test", resources, today=TODAY, llm=ex, require_phone=True)
        titles = [r.judul_pekerjaan for r in result.debug]
        assert titles == ["Staff Warehouse", "Quality Control"]
        row = result.debug[0]
        assert row.extractor == "llm:m"
        assert row.perusahaan == "CV. Makmur Jaya"
        assert row.no_telepon == "085847680415" and row.pic_name == "Dina"
        assert row.tugas == ["Menerima & mencatat barang masuk/keluar", "Stock opname berkala"]
        assert row.pengalaman == "Min. 1 tahun" and row.pendidikan == "SMA/SMK"
        # The curated keyword dictionary outranks the model's category hint.
        assert row.kategori == "Transportasi & Logistik" and row.match_method == "keyword"
        assert row.deadline == "20-09-2026"
        assert row.domisili == "Demak, Jawa Tengah"
        assert row.status == "clean"
        assert result.llm_posts == 1
        # The second role has nothing of its own; the hint keeps the category.
        assert result.debug[1].kategori == "Manufaktur & Produksi"
        assert result.debug[1].gaji_min == 2500000

    def test_a_city_read_off_the_flyer_beats_the_reposting_accounts_province(self, resources, categories, tmp_path):
        # Kredit Plus "Cabang Ambon" reposted by a Ternate aggregator (DgRPq1ME9I3, 2026-11-30):
        # the model gave city Ambon and no province; the row said Maluku Utara.
        answer = dict(ANSWER, city="Ambon", province=None)
        ex = LLMExtractor({"models": ["m"]}, categories, transport=FakeTransport({"m": answer}),
                          cache_dir=tmp_path, today=TODAY)
        record = dict(RECORD, province="Maluku Utara", source_account_province="Maluku Utara")
        row = clean_payload({"province": "Maluku Utara", "records": [record]}, "test", resources,
                            today=TODAY, llm=ex, require_phone=True).debug[0]
        assert row.domisili == "Ambon, Maluku"

    def test_empty_llm_duties_do_not_fall_back_to_salvage(self, resources, categories, tmp_path):
        # A heading-less flyer (Dd-9V4sOSAG, 2026-10-02): the regex salvage
        # holds the banner and the requirements, the model rightly says the
        # post lists no duties -- the salvage must not become "Tugas Utama".
        headless = dict(RECORD, image_ocr_text="",
                        caption="DIBUTUHKAN SALES WANITA untuk area Demak\nWanita usia 22-35 tahun, pendidikan SMA/SMK\n"
                                "Punya motor sendiri dan SIM C yang masih aktif\nBelum pernah jualan? Tidak masalah, kami latih\n"
                                "Hubungi WA 0858-4768-0415 (Dina)")
        answer = {"company": "CV. Makmur Jaya", "whatsapp": ["0858-4768-0415"],
                  "positions": [{"title": "Sales Wanita", "category": "Penjualan & Pemasaran", "duties": [],
                                 "requirements": ["Wanita 22-35 tahun", "SMA/SMK", "Punya motor & SIM C"]}]}
        regex = clean_payload({"province": "Jawa Tengah", "records": [headless]}, "test", resources, today=TODAY)
        assert regex.debug[0].tugas, "precondition: the regex path salvages lines into tugas"
        ex = LLMExtractor({"models": ["m"]}, categories, transport=FakeTransport({"m": answer}),
                          cache_dir=tmp_path, today=TODAY)
        row = clean_payload({"province": "Jawa Tengah", "records": [headless]}, "test", resources,
                            today=TODAY, llm=ex).debug[0]
        assert row.extractor == "llm:m"
        assert row.tugas == []
        assert row.persyaratan == ["Wanita 22-35 tahun", "SMA/SMK", "Punya motor & SIM C"]

    def test_without_llm_the_regex_path_is_unchanged(self, resources):
        result = clean_payload(self._payload(), "test", resources, today=TODAY)
        assert result.debug and all(r.extractor == "regex" for r in result.debug)
        assert result.llm_posts == 0

    def test_require_phone_sends_silent_posts_to_review(self, resources):
        silent = dict(RECORD, caption="Dibutuhkan Kasir, lamaran ke email hrd@toko.com", image_ocr_text="KASIR\nToko Maju",
                      contact_information={})
        result = clean_payload({"province": "Jawa Tengah", "records": [silent]}, "test", resources,
                               today=TODAY, require_phone=True)
        assert result.debug and result.debug[0].status == "review"
        assert "tidak ada nomor telepon" in result.debug[0].review_reasons
        relaxed = clean_payload({"province": "Jawa Tengah", "records": [silent]}, "test", resources,
                                today=TODAY, require_phone=False)
        assert "tidak ada nomor telepon" not in relaxed.debug[0].review_reasons


def test_taxonomy_hint(resources):
    t = resources.taxonomy
    # A keyword hit is the curated answer and wins over the hint.
    keyword = t.match("Staff Warehouse", category_hint="Manufaktur & Produksi")
    assert keyword.category == "Transportasi & Logistik" and keyword.method == "keyword"
    # No keyword: the hint decides the category, subcategory stays empty or fuzzy-in-category.
    hinted = t.match("Penjaga Mesin Selep", category_hint="Manufaktur & Produksi")
    assert hinted.category == "Manufaktur & Produksi" and hinted.method in {"hint", "hint-fuzzy"}
    plain = t.match("Zzzqx Unknown Role")
    assert plain.method == "fallback"
    hinted_unknown = t.match("Zzzqx Unknown Role", category_hint="Kesehatan & Medis")
    assert hinted_unknown.category == "Kesehatan & Medis" and hinted_unknown.subcategory == "" and hinted_unknown.method == "hint"
    assert t.match("Zzzqx", category_hint="Not A Category").method == "fallback"


@pytest.mark.parametrize("name", ["WE ARE HIRING!", "Weare HIRING!", "Join Our Team", "Open Recruitment",
                                  "Sosial Media", "Mampubekerja Dengan Target", "Kirim Lamaran Ke"])
def test_headings_are_not_company_names(name):
    from src.cleaning.fields import is_usable_company_name
    assert not is_usable_company_name(name)


@pytest.mark.parametrize("name", ["PT Sumber Surur Indonesia", "Galan Living", "CV. Makmur Jaya",
                                  "Honda Mitra Jaya", "PT Sinar Target Mandiri"])
def test_real_company_names_still_pass(name):
    from src.cleaning.fields import is_usable_company_name
    assert is_usable_company_name(name)



class FakeClock:
    """time.time()/time.sleep() that advance instantly, so waits are testable."""

    def __init__(self):
        self.now = 1000.0
        self.slept: list[float] = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class SequenceTransport:
    """Per-model queues of answers; an Exception instance is raised instead."""

    def __init__(self, script):
        self.script = {m: list(v) for m, v in script.items()}
        self.calls: list[str] = []

    def complete(self, model, system, user, *, max_tokens, temperature=0.0):
        self.calls.append(model)
        queue = self.script.get(model) or []
        answer = queue.pop(0) if queue else LLMError(f"{model}: exhausted")
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer), {"prompt_tokens": 800, "completion_tokens": 300}, {}


class TestWaitingPolicy:
    def test_waits_for_a_better_model_instead_of_the_last_resort(self, categories, tmp_path, monkeypatch):
        clock = FakeClock()
        monkeypatch.setattr(llm_mod.time, "time", clock.time)
        monkeypatch.setattr(llm_mod.time, "sleep", clock.sleep)
        transport = SequenceTransport({"A": [LLMRateLimited("A", 5), ANSWER], "B": [ANSWER]})
        ex = LLMExtractor({"models": ["A", "B"], "prefer_wait_seconds": 20}, categories,
                          transport=transport, cache_dir=tmp_path, today=TODAY)
        out = ex.extract(RECORD)
        assert out is not None and out.model == "A"
        assert transport.calls == ["A", "A"] and clock.slept == [5]

    def test_uses_the_last_resort_when_the_wait_is_long(self, categories, tmp_path, monkeypatch):
        clock = FakeClock()
        monkeypatch.setattr(llm_mod.time, "time", clock.time)
        monkeypatch.setattr(llm_mod.time, "sleep", clock.sleep)
        transport = SequenceTransport({"A": [LLMRateLimited("A", 60)], "B": [ANSWER]})
        ex = LLMExtractor({"models": ["A", "B"], "prefer_wait_seconds": 20}, categories,
                          transport=transport, cache_dir=tmp_path, today=TODAY)
        out = ex.extract(RECORD)
        assert out is not None and out.model == "B" and clock.slept == []

    def test_waits_through_a_full_rate_limit_and_gives_up_past_max_wait(self, categories, tmp_path, monkeypatch):
        clock = FakeClock()
        monkeypatch.setattr(llm_mod.time, "time", clock.time)
        monkeypatch.setattr(llm_mod.time, "sleep", clock.sleep)
        transport = SequenceTransport({"A": [LLMRateLimited("A", 3), ANSWER]})
        ex = LLMExtractor({"models": ["A"], "max_wait_seconds": 90}, categories,
                          transport=transport, cache_dir=tmp_path, today=TODAY)
        assert ex.extract(RECORD) is not None and transport.calls == ["A", "A"] and clock.slept == [3]
        transport2 = SequenceTransport({"A": [LLMRateLimited("A", 500)]})
        ex2 = LLMExtractor({"models": ["A"], "max_wait_seconds": 90}, categories,
                           transport=transport2, cache_dir=tmp_path / "x", today=TODAY)
        assert ex2.extract(RECORD) is None and clock.slept == [3]


class TestAggregatorNumbersAndCommonWordTitles:
    def test_paid_promote_number_in_the_caption_is_not_the_employer(self, categories):
        record = dict(RECORD, caption="Info loker Sleman. Paid promote / pasang lowongan bisa contact WA : 0838-1456-9804\n"
                                      "Kualifikasi lihat gambar", image_ocr_text="KLINIK SWA\nCustomer Service\nWA 082127828973",
                      contact_information={})
        raw = {"positions": [{"title": "Customer Service", "category": "Pelayanan Pelanggan"}],
               "whatsapp": ["0838-1456-9804", "082127828973"]}
        out = validate(raw, record, categories, model="m", today=TODAY)
        assert out.whatsapp == ["082127828973"]
        assert any("aggregator" in n for n in out.notes)

    def test_employer_number_also_in_caption_is_kept(self, categories):
        # The same number on the flyer and in the caption is the employer's even near a cue.
        record = dict(RECORD, caption="Pasang loker hubungi 082127828973", image_ocr_text="WA 082127828973",
                      contact_information={})
        out = validate({"positions": [], "whatsapp": ["082127828973"]}, record, categories, model="m", today=TODAY)
        assert out.whatsapp == ["082127828973"]

    def test_crew_is_a_role_when_it_is_a_known_occupation(self, categories):
        raw = {"positions": [{"title": "Crew", "category": "Perhotelan & Pariwisata"}]}
        rejected = validate(raw, RECORD, categories, model="m", today=TODAY)
        assert rejected.positions == []
        kept = validate(raw, RECORD, categories, model="m", today=TODAY, occupations=frozenset({"crew"}))
        assert [p.title for p in kept.positions] == ["Crew"]
        # A heading is still a heading, occupation list or not.
        heading = validate({"positions": [{"title": "We Are Hiring"}]}, RECORD, categories, model="m",
                           today=TODAY, occupations=frozenset({"crew"}))
        assert heading.positions == []

    def test_regex_primary_wins_when_both_readers_list_it(self, resources, categories, tmp_path):
        answer = dict(ANSWER, whatsapp=["0812-9999-0000", "0858-4768-0415"])
        record = dict(RECORD, caption=RECORD["caption"] + "\nAdmin aggregator: 0812-9999-0000")
        ex = LLMExtractor({"models": ["m"]}, categories, transport=FakeTransport({"m": answer}),
                          cache_dir=tmp_path, today=TODAY)
        result = clean_payload({"province": "Jawa Tengah", "records": [record]}, "t", resources, today=TODAY, llm=ex)
        row = result.debug[0]
        assert row.no_telepon == "085847680415" and "081299990000" in row.phone_spares


class TestModelScores:
    """2026-12-07: a model below min_score is never asked; with only resting models left the run stops reading."""

    def test_a_weak_model_is_never_asked(self, categories, tmp_path):
        transport = SequenceTransport({"A": [ANSWER], "B": [ANSWER]})
        ex = LLMExtractor({"models": ["B", "A"], "min_score": 50, "scores": {"text:B": 42.0, "text:A": 81.0}}, categories,
                          transport=transport, cache_dir=tmp_path, today=TODAY)
        out = ex.extract(RECORD)
        assert out is not None and out.model == "A" and transport.calls == ["A"] and ex.weak == ["text:B"]

    def test_stops_reading_when_every_strong_model_rests_on_a_daily_quota(self, categories, tmp_path, monkeypatch):
        clock = FakeClock()
        monkeypatch.setattr(llm_mod.time, "time", clock.time)
        monkeypatch.setattr(llm_mod.time, "sleep", clock.sleep)
        transport = SequenceTransport({"A": [LLMRateLimited("A", 3600)], "B": [ANSWER]})
        ex = LLMExtractor({"models": ["A", "B"], "min_score": 50, "scores": {"text:B": 30.0}}, categories,
                          transport=transport, cache_dir=tmp_path, today=TODAY)
        assert ex.extract(RECORD) is None                       # A's quota ran out on this post
        other = dict(RECORD, caption=RECORD["caption"] + " (2)")
        assert ex.extract(other) is None and transport.calls == ["A"]   # B (weak) is never tried
        assert not ex.available and "MODEL KUAT HABIS" in ex.summary()

    def test_a_busy_minute_is_not_a_stop(self, categories, tmp_path, monkeypatch):
        clock = FakeClock()
        monkeypatch.setattr(llm_mod.time, "time", clock.time)
        monkeypatch.setattr(llm_mod.time, "sleep", clock.sleep)
        transport = SequenceTransport({"A": [LLMRateLimited("A", 30), ANSWER]})
        ex = LLMExtractor({"models": ["A"]}, categories, transport=transport, cache_dir=tmp_path, today=TODAY)
        assert ex.extract(RECORD) is not None and not ex.stats["strong_out"]

    def test_scores_file_skips_unmeasured_models(self, tmp_path):
        from src.cleaning.main import model_scores
        (tmp_path / "model_scores.json").write_text(json.dumps({"scores": {
            "A": {"score": 81.5}, "B": {"score": None, "note": "kuota"}}}))
        assert model_scores(tmp_path) == {"A": 81.5}
        assert model_scores(tmp_path / "nope") == {}
