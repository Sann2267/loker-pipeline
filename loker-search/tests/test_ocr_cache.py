"""Recognised text is cached by image CONTENT, not by URL.

Aggregator accounts repost the same flyer and each repost carries its own CDN
URL, so the existing URL-keyed image cache never sees the repeat. Measured
over 21,144 cached images, 42% were byte-identical copies of one already
present and a single flyer appeared 162 times -- each costing a full ~3s read
for a result already known.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.ocr.processor import OCRProcessor


class CountingEngine:
    """Stands in for RapidOCR so the tests do not need the ONNX models."""

    name = "fake"

    def __init__(self, text: str = "HASIL OCR"):
        self.text = text
        self.calls = 0

    def is_available(self) -> bool:
        return True

    def read(self, image_bytes: bytes) -> str:
        self.calls += 1
        return self.text


@pytest.fixture
def processor(tmp_path) -> OCRProcessor:
    proc = OCRProcessor(
        {"enabled": True, "engine": "fake", "cache_text": True, "workers": 1},
        fetcher=None,
        cache_dir=tmp_path / "images",
    )
    proc._engine = CountingEngine()
    return proc


class TestTextCache:
    def test_the_same_image_is_only_read_once(self, processor):
        data = b"pretend-this-is-a-flyer"
        assert processor.read_image(data) == "HASIL OCR"
        assert processor.read_image(data) == "HASIL OCR"
        assert processor._engine.calls == 1, "the second read should have been cached"
        assert processor.cache_hits == 1

    def test_different_images_are_read_separately(self, processor):
        processor.read_image(b"flyer-one")
        processor.read_image(b"flyer-two")
        assert processor._engine.calls == 2

    def test_a_repost_under_another_url_still_hits(self, processor):
        """The point of keying on bytes: the URL is different every time the
        same flyer is reposted, the bytes are not."""
        flyer = b"identical-bytes-different-account"
        processor.read_image(flyer)
        fresh = OCRProcessor(
            {"enabled": True, "engine": "fake", "cache_text": True, "workers": 1},
            fetcher=None,
            cache_dir=processor.cache_dir,
        )
        fresh._engine = CountingEngine()
        assert fresh.read_image(flyer) == "HASIL OCR"
        assert fresh._engine.calls == 0, "a later run must reuse the cached text"

    def test_empty_output_is_cached_too(self, processor):
        """An image the engine finds nothing in is still an answer, and
        re-reading it costs exactly as much as one it did find text in."""
        processor._engine = CountingEngine(text="")
        processor.read_image(b"blank-image")
        processor.read_image(b"blank-image")
        assert processor._engine.calls == 1


class TestCacheInvalidation:
    def test_retuning_the_engine_invalidates_the_cache(self, tmp_path):
        """Cached text is only valid for the settings that produced it.
        Without this, raising upscale_min_side would appear to do nothing
        until someone cleared the cache by hand.
        """
        common = {"enabled": True, "engine": "fake", "cache_text": True, "workers": 1}
        first = OCRProcessor({**common, "upscale_min_side": 1400},
                             fetcher=None, cache_dir=tmp_path / "images")
        first._engine = CountingEngine("teks lama")
        first.read_image(b"flyer")

        retuned = OCRProcessor({**common, "upscale_min_side": 2000},
                               fetcher=None, cache_dir=tmp_path / "images")
        retuned._engine = CountingEngine("teks baru")
        assert retuned.read_image(b"flyer") == "teks baru"
        assert retuned._engine.calls == 1

    def test_min_box_score_is_part_of_the_key(self, tmp_path):
        common = {"enabled": True, "engine": "fake", "cache_text": True, "workers": 1}
        a = OCRProcessor({**common, "min_box_score": 0.5},
                         fetcher=None, cache_dir=tmp_path / "images")
        a._engine = CountingEngine()
        a.read_image(b"flyer")

        b = OCRProcessor({**common, "min_box_score": 0.8},
                         fetcher=None, cache_dir=tmp_path / "images")
        b._engine = CountingEngine()
        b.read_image(b"flyer")
        assert b._engine.calls == 1


class TestDisabled:
    def test_cache_can_be_turned_off(self, tmp_path):
        proc = OCRProcessor(
            {"enabled": True, "engine": "fake", "cache_text": False, "workers": 1},
            fetcher=None,
            cache_dir=tmp_path / "images",
        )
        proc._engine = CountingEngine()
        proc.read_image(b"flyer")
        proc.read_image(b"flyer")
        assert proc._engine.calls == 2

    def test_no_cache_dir_means_no_caching_and_no_crash(self):
        proc = OCRProcessor(
            {"enabled": True, "engine": "fake", "cache_text": True, "workers": 1},
            fetcher=None,
            cache_dir=None,
        )
        proc._engine = CountingEngine()
        assert proc.read_image(b"flyer") == "HASIL OCR"
        assert proc.read_image(b"flyer") == "HASIL OCR"
        assert proc._engine.calls == 2
