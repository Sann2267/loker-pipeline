"""The vision path: images from the OCR cache, one rotation across several
providers, validation that lets the image overrule the OCR, and the second
reader for a number the OCR never saw. No network -- scripted transports."""
from __future__ import annotations

import datetime as _dt
import hashlib
import io
import json
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from src.cleaning import llm as llm_mod
from src.cleaning.llm import LLMError, LLMExtractor, LLMRateLimited, _digits_close, parse_model, validate
from src.cleaning.llm_transport import (GeminiTransport, OpenAICompatTransport, _HTTPFailure, _parse_duration,
                                        parse_json_object, seconds_until_pacific_midnight, strip_fences)
from src.cleaning import llm_transport
from src.cleaning.main import build_resources
from src.cleaning.vision import cached_images, has_cached_images, prepare_image
from src.ocr.processor import image_cache_path

ROOT = Path(__file__).resolve().parents[1]
TODAY = _dt.date(2026, 9, 10)


@pytest.fixture(scope="module")
def resources():
    return build_resources(ROOT / "config")


@pytest.fixture
def categories(resources):
    return resources.taxonomy.categories


def _png(width=2000, height=1000) -> bytes:
    # Noise, not a flat colour: a flat PNG compresses below the 2 KB the
    # OCR cache treats as "not an image", so it would never be sent.
    buf = io.BytesIO()
    Image.effect_noise((width, height), 64).convert("RGB").save(buf, "PNG")
    return buf.getvalue()


URL_A, URL_B = "https://cdn.example/a.jpg", "https://cdn.example/b.jpg"

RECORD = {
    "post_id": "1", "post_url": "https://www.instagram.com/p/VIS/", "account_username": "lokerkota",
    "is_job_post": True, "published_at_local": "2026-09-09T08:00:00+07:00", "province": "Jawa Timur",
    "city": None, "image_urls": [URL_A, URL_B], "image_ocr_slides": [],
    "caption": "Lowongan Kasir di Toko Sinar. Info lengkap di gambar.",
    "image_ocr_text": "TOKO SINAR\nDIBUTUHKAN KASIR\nSyarat: SMA, jujur\nWA 0812-3456-7890",
    "contact_information": {"phones": ["081234567890"], "emails": []},
}
#: The OCR misread one digit of the number; the image reader has it right.
NO_PHONE_RECORD = dict(RECORD, caption="Lowongan Kasir. Info di gambar.",
                       image_ocr_text="TOKO SINAR\nDIBUTUHKAN KASIR\nSyarat: SMA, jujur",
                       contact_information={"phones": [], "emails": []})

ANSWER = {
    "company": "Toko Sinar",
    "positions": [{"title": "Kasir", "category": "Retail & Perdagangan", "duties": ["Melayani pembeli"],
                   "requirements": ["SMA", "Jujur"], "benefits": [], "education": "SMA/SMK",
                   "experience_years_min": None, "job_type": "Penuh Waktu", "salary_min": None, "salary_max": None}],
    "whatsapp": ["0812-3456-7890"], "emails": [], "pic_name": None,
    "city": "Surabaya", "province": "Jawa Timur", "address": None, "deadline": None,
}


class ScriptedTransport:
    """Answers per model name; records whether images and the vision prompt came along."""

    def __init__(self, script):
        self.script = dict(script)
        self.calls: list[tuple[str, int, bool]] = []

    def complete(self, model, system, user, *, max_tokens, temperature=0.0, images=()):
        self.calls.append((model, len(images), "source of truth" in system))
        answer = self.script.get(model)
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise LLMError(f"{model}: no scripted answer")
        text = answer if isinstance(answer, str) else json.dumps(answer)
        return text, {"prompt_tokens": 1000, "completion_tokens": 200}, {}


def _cache_image(images_dir: Path, url: str, data: bytes) -> None:
    path = image_cache_path(images_dir, url)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _extractor(tmp_path, transport, *, vision=True, images_dir=None, **cfg):
    conf = {"models": ["openai/gpt-oss-120b"], "max_wait_seconds": 1, "prefer_wait_seconds": 0,
            "vision": {"enabled": vision, "models": ["gemini/g", "zai/z"],
                       "image_cache_dir": str(images_dir or tmp_path / "images")}}
    conf.update(cfg)
    return LLMExtractor(conf, CATS, transport=transport, cache_dir=tmp_path / "llm", today=TODAY)


CATS: list[str] = []


@pytest.fixture(autouse=True)
def _cats(categories):
    CATS[:] = categories


# -- small pieces --------------------------------------------------------------

def test_parse_model_peels_only_known_provider_prefixes():
    assert parse_model("gemini/gemini-3.5-flash-lite") == ("gemini", "gemini-3.5-flash-lite")
    assert parse_model("zai/glm-4.6v-flash") == ("zai", "glm-4.6v-flash")
    assert parse_model("groq/meta-llama/llama-4-scout-17b-16e-instruct") == ("groq", "meta-llama/llama-4-scout-17b-16e-instruct")
    assert parse_model("openai/gpt-oss-120b") == ("groq", "openai/gpt-oss-120b")   # Groq's own slash
    assert parse_model("qwen/qwen3.6-27b") == ("groq", "qwen/qwen3.6-27b")


def test_image_cache_path_is_the_ocr_processor_rule(tmp_path):
    assert image_cache_path(tmp_path, URL_A) == tmp_path / (hashlib.sha256(URL_A.encode()).hexdigest()[:24] + ".img")


def test_prepare_image_makes_a_bounded_jpeg():
    data = prepare_image(_png(), max_side=640)
    with Image.open(io.BytesIO(data)) as im:
        assert im.format == "JPEG" and max(im.size) == 640
    assert prepare_image(b"not an image at all") is None


def test_cached_images_reads_the_cache_only(tmp_path):
    raw = _png(400, 300)
    _cache_image(tmp_path, URL_A, raw)                      # URL_B is not cached
    got = cached_images(RECORD, tmp_path, max_images=3)
    assert [g.digest for g in got] == [hashlib.sha256(raw).hexdigest()]
    assert got[0].mime == "image/jpeg"
    assert has_cached_images(RECORD, tmp_path) and not has_cached_images({"image_urls": [URL_B]}, tmp_path)


def test_digits_close_tolerates_two_ocr_misreads_only():
    src = "toko sinar wa 0812 3456 7890 buka 08.00".replace(" ", "")
    src = "".join(ch for ch in src if ch.isdigit())         # 081234567890800
    assert _digits_close("81234567890", src)                # exact
    assert _digits_close("81234567898", src)                # one digit off
    assert not _digits_close("81299567898", src)            # three off
    assert not _digits_close("8123", src)                   # too short to mean anything


def test_strip_fences_finds_the_object():
    assert strip_fences('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert strip_fences('Here you go: {"a": 1} hope it helps') == '{"a": 1}'
    assert strip_fences('{"a": 1}') == '{"a": 1}'


# -- validation with the image in play ----------------------------------------

class TestValidateWithVision:
    def test_image_overrules_a_one_digit_ocr_misread(self, categories):
        # OCR text says 0812-3456-7890; the image reader says ...7898.
        raw = dict(ANSWER, whatsapp=["0812-3456-7898"])
        out = validate(raw, RECORD, categories, model="m", today=TODAY, vision=True)
        assert out.whatsapp == ["081234567898"]
        assert any("OCR keliru" in n for n in out.notes)
        out = validate(raw, RECORD, categories, model="m", today=TODAY, vision=False)
        assert out.whatsapp == [] and any("tidak ada di sumber" in n for n in out.notes)

    def test_number_the_ocr_never_saw_waits_for_a_second_reader(self, categories):
        raw = dict(ANSWER, whatsapp=["0899 1234 5678"])
        out = validate(raw, NO_PHONE_RECORD, categories, model="m", today=TODAY, vision=True)
        assert out.whatsapp == [] and out.unconfirmed_numbers == ["089912345678"]
        out = validate(raw, NO_PHONE_RECORD, categories, model="m", today=TODAY, vision=False)
        assert out.whatsapp == [] and out.unconfirmed_numbers == []


# -- the extractor ---------------------------------------------------------------

class TestExtractor:
    def test_vision_model_sees_the_image_and_the_answer_is_cached_by_image(self, tmp_path):
        images = tmp_path / "images"
        _cache_image(images, URL_A, _png(400, 300))
        transport = ScriptedTransport({"g": ANSWER})
        ex = _extractor(tmp_path, transport)
        result = ex.extract(RECORD)
        assert result is not None and result.vision and result.company == "Toko Sinar"
        assert transport.calls == [("g", 1, True)]           # one image, the vision prompt
        assert result.whatsapp == ["081234567890"]
        assert ex.stats["vision_calls"] == 1

        again = ex.extract(RECORD)                            # served from the vision cache
        assert again.cached and transport.calls == [("g", 1, True)]

        # The same post with a different flyer is a different question.
        _cache_image(images, URL_A, _png(401, 300))
        ex.extract(RECORD)
        assert len(transport.calls) == 2

    def test_falls_back_to_the_text_models_when_every_vision_model_is_out(self, tmp_path):
        _cache_image(tmp_path / "images", URL_A, _png(400, 300))
        transport = ScriptedTransport({"g": LLMRateLimited("g", 600), "z": LLMRateLimited("z", 600),
                                       "openai/gpt-oss-120b": ANSWER})
        ex = _extractor(tmp_path, transport)
        result = ex.extract(RECORD)
        assert result is not None and not result.vision
        assert [c[0] for c in transport.calls] == ["g", "z", "openai/gpt-oss-120b"]
        assert transport.calls[-1] == ("openai/gpt-oss-120b", 0, False)   # no image, text prompt
        assert ex.stats["vision_fallbacks"] == 1

    def test_no_cached_image_means_the_text_path(self, tmp_path):
        transport = ScriptedTransport({"openai/gpt-oss-120b": ANSWER})
        ex = _extractor(tmp_path, transport)
        result = ex.extract(RECORD)
        assert result is not None and not result.vision
        assert transport.calls == [("openai/gpt-oss-120b", 0, False)]

    def test_a_number_only_the_image_shows_needs_two_readers(self, tmp_path):
        _cache_image(tmp_path / "images", URL_A, _png(400, 300))
        seen = dict(ANSWER, whatsapp=["0899 1234 5678"])
        transport = ScriptedTransport({"g": seen, "z": {"numbers": ["0899-1234-5678"]}})
        ex = _extractor(tmp_path, transport)
        result = ex.extract(NO_PHONE_RECORD)
        assert result.whatsapp == ["089912345678"]
        assert any("pembaca kedua" in n for n in result.notes)
        assert [c[0] for c in transport.calls] == ["g", "z"] and transport.calls[1][1] == 1
        assert ex.stats["numbers_confirmed"] == 1

        transport = ScriptedTransport({"g": seen, "z": {"numbers": []}})
        ex = _extractor(tmp_path / "other", transport)
        _cache_image(tmp_path / "other" / "images", URL_A, _png(400, 300))
        result = ex.extract(NO_PHONE_RECORD)
        assert result.whatsapp == [] and any("hanya dibaca satu model" in n for n in result.notes)
        assert ex.stats["numbers_dropped"] == 1

    def test_wants_a_phoneless_post_only_when_its_flyer_is_cached(self, tmp_path):
        ex = _extractor(tmp_path, ScriptedTransport({}))
        assert not ex.wants(NO_PHONE_RECORD) and ex.stats["skipped_no_phone"] == 1
        _cache_image(tmp_path / "images", URL_A, _png(400, 300))
        assert ex.wants(NO_PHONE_RECORD)
        assert not _extractor(tmp_path, ScriptedTransport({}), vision=False).wants(NO_PHONE_RECORD)

    def test_models_without_a_key_are_dropped_not_tried(self, tmp_path, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.setattr(llm_mod, "ROOT", tmp_path)   # no .env with keys there
        monkeypatch.delenv("ZAI_API_KEY", raising=False)
        monkeypatch.setenv("GROQ_API_KEY", "k")
        ex = LLMExtractor({"models": ["openai/gpt-oss-120b"],
                           "vision": {"enabled": True, "models": ["gemini/g", "zai/z"]}},
                          CATS, cache_dir=tmp_path, today=TODAY)
        assert ex.models == ["openai/gpt-oss-120b"] and ex.vision_models == [] and not ex.vision_enabled
        assert ex.available


# -- the provider's wait -----------------------------------------------------

def test_retry_after_reads_groq_durations_in_every_form():
    assert _parse_duration("12") == 12 and _parse_duration("12.5s") == 12.5
    assert _parse_duration("17m16.8s") == pytest.approx(1036.8)      # a daily limit
    assert _parse_duration("1h2m3s") == 3723 and _parse_duration("garbage") is None


def test_a_429_cools_the_model_for_what_the_header_says(monkeypatch):
    body = b'{"error":{"message":"Rate limit reached ... Please try again in 17m16.8s."}}'

    def refuse(url, payload, headers, timeout):
        raise _HTTPFailure(429, body, {"Retry-After": "1036"})
    monkeypatch.setattr(llm_transport, "_post_json", refuse)
    with pytest.raises(LLMRateLimited) as info:
        OpenAICompatTransport("k", "https://x", name="t").complete("m", "s", "u", max_tokens=5)
    assert info.value.retry_after == 1036

    def refuse_without_header(url, payload, headers, timeout):
        raise _HTTPFailure(429, body, {})
    monkeypatch.setattr(llm_transport, "_post_json", refuse_without_header)
    with pytest.raises(LLMRateLimited) as info:
        OpenAICompatTransport("k", "https://x", name="t").complete("m", "s", "u", max_tokens=5)
    assert info.value.retry_after == pytest.approx(1036.8)            # the body, parsed as h/m/s


def test_gemini_tells_a_busy_minute_from_a_spent_day(monkeypatch):
    """Both quotas use the same metric name and a ~1 min RetryInfo; only the
    quotaId says which was hit. Parking the model until midnight over a
    per-minute limit cost a whole day of the fastest model (2026-09-13)."""
    per_minute = '{"error":{"code":429,"message":"Quota exceeded","details":[{"@type":"type.googleapis.com/google.rpc.QuotaFailure","violations":[{"quotaMetric":"generativelanguage.googleapis.com/generate_content_free_tier_requests","quotaId":"GenerateRequestsPerMinutePerProjectPerModel-FreeTier","quotaValue":"15"}]},{"@type":"type.googleapis.com/google.rpc.RetryInfo","retryDelay":"56s"}]}}'.encode()
    per_day = '{"error":{"code":429,"message":"Quota exceeded","details":[{"@type":"type.googleapis.com/google.rpc.QuotaFailure","violations":[{"quotaMetric":"generativelanguage.googleapis.com/generate_content_free_tier_requests","quotaId":"GenerateRequestsPerDayPerProjectPerModel-FreeTier","quotaValue":"500"}]},{"@type":"type.googleapis.com/google.rpc.RetryInfo","retryDelay":"56s"}]}}'.encode()
    assert GeminiTransport._retry_seconds(per_minute) == 56
    assert GeminiTransport._retry_seconds(per_day) >= 60 * 60
    assert GeminiTransport._retry_seconds(b"not json at all") == 30


def test_gemini_503_is_a_short_pause_not_a_failure(monkeypatch):
    """"This model is currently experiencing high demand" is a busy moment."""
    noon = _dt.datetime(2026, 9, 10, 12, 0, tzinfo=_dt.timezone(_dt.timedelta(hours=-7)))
    assert seconds_until_pacific_midnight(noon) == pytest.approx(12 * 3600 + 60)

    def overloaded(url, payload, headers, timeout):
        raise _HTTPFailure(503, b'{"error":{"status":"UNAVAILABLE"}}', {})
    monkeypatch.setattr(llm_transport, "_post_json", overloaded)
    with pytest.raises(LLMRateLimited) as info:
        GeminiTransport("k").complete("m", "s", "u", max_tokens=5)
    assert info.value.retry_after == 15


def test_parse_json_object_keeps_the_answer_when_junk_follows_it():
    two = '{"a": 1}' + chr(10) + '{"b": 2}'                      # "Extra data"
    assert parse_json_object(two) == {"a": 1}
    fenced = '```json' + chr(10) + '{"a": [1, 2]}' + chr(10) + '```' + chr(10) + 'Hope this helps'
    assert parse_json_object(fenced) == {"a": [1, 2]}
    with pytest.raises(ValueError):
        parse_json_object("no object here")

def test_vision_providers_get_the_short_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_mod, "ROOT", tmp_path)
    for name in ("GROQ_API_KEY", "GEMINI_API_KEY", "ZAI_API_KEY"):
        monkeypatch.setenv(name, "k")
    ex = LLMExtractor({"timeout_seconds": 90, "vision": {"enabled": True, "timeout_seconds": 45,
                                                          "models": ["gemini/g", "zai/z"]}},
                      CATS, cache_dir=tmp_path, today=TODAY)
    assert ex.transports["groq"].timeout == 90
    assert ex.transports["gemini"].timeout == 45 and ex.transports["zai"].timeout == 45


class SlowTransport(ScriptedTransport):
    """Answers after a short pause and remembers which thread asked."""

    def __init__(self, script):
        super().__init__(script)
        self.threads: set[str] = set()

    def complete(self, model, system, user, *, max_tokens, temperature=0.0, images=()):
        self.threads.add(threading.current_thread().name)
        time.sleep(0.15)
        return super().complete(model, system, user, max_tokens=max_tokens, temperature=temperature, images=images)


def test_prefetch_reads_posts_side_by_side_and_extract_reuses_them(tmp_path):
    transport = SlowTransport({"openai/gpt-oss-120b": ANSWER})
    ex = _extractor(tmp_path, transport, vision=False, workers=3)
    # Distinct captions: identical source text would (rightly) hit the cache.
    posts = [dict(RECORD, post_id=str(i), post_url=f"https://www.instagram.com/p/P{i}/",
                  caption=f"Lowongan Kasir cabang {i}. Info di gambar.") for i in range(6)]
    t0 = time.monotonic()
    ex.prefetch(posts)
    assert time.monotonic() - t0 < 6 * 0.15          # not one after the other
    assert len(transport.threads) > 1 and ex.stats["calls"] == 6
    for p in posts:
        assert ex.wants(p) and ex.extract(p).company == "Toko Sinar"
    assert ex.stats["calls"] == 6                    # extract answered from memory
    assert ex.stats["skipped_no_phone"] == 0

    # A post prefetch could not answer for goes the regex way, once.
    ex = _extractor(tmp_path / "b", SlowTransport({}), vision=False, workers=2)
    ex.prefetch(posts[:2])
    assert ex.extract(posts[0]) is None and "0" not in ex._prefetched


def test_a_dropped_connection_is_a_short_quiet_pause(tmp_path, caplog):
    import logging
    transport = ScriptedTransport({"g": LLMError("g: URLError: <urlopen error EOF occurred in violation of protocol>"),
                                   "z": ANSWER})
    ex = _extractor(tmp_path, transport, prefer_wait_seconds=0)
    _cache_image(tmp_path / "images", URL_A, _png(400, 300))
    with caplog.at_level(logging.INFO, logger="src.cleaning.llm"):
        assert ex.extract(RECORD).company == "Toko Sinar"      # z answered
    assert 5 <= ex.cooldown["gemini/g"] - time.time() <= 10   # not the 30 s a broken model gets
    assert ex.stats["transport_errors"] == 1
    assert [r.levelname for r in caplog.records if "URLError" in r.message] == ["WARNING"]

    # The next nine of the same are quiet.
    caplog.clear()
    for i in range(3):
        ex.cooldown.clear()
        with caplog.at_level(logging.INFO, logger="src.cleaning.llm"):
            ex.extract(dict(RECORD, post_id=str(i), caption=f"Lowongan {i}"))
    assert [r.levelname for r in caplog.records if "URLError" in r.message] == ["INFO"] * 3
