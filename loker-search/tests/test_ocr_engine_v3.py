"""The v3 RapidOCR package: parameter mapping, output flattening, cache key.

No model is loaded here. What is checked is the glue that decides WHICH
recognizer runs and whether old cached text can be reused -- the two things
that silently produced glued-together Indonesian for months.
"""

from __future__ import annotations

import types

import pytest

from src.ocr import processor as proc
from src.ocr.processor import OCRProcessor, RapidOCREngine, _v3_rows


class TestV3Params:
    def test_legacy_keys_are_translated_and_english_recognizer_selected(self):
        pytest.importorskip("rapidocr")
        from rapidocr import LangRec, OCRVersion

        params = proc.v3_params(
            {"text_score": 0.6, "det_limit_side_len": 1400, "det_box_thresh": 0.4, "unknown_key": 1},
            "en",
        )
        assert params["Rec.lang_type"] is LangRec.EN
        assert params["Rec.ocr_version"] is OCRVersion.PPOCRV4
        assert params["Global.text_score"] == 0.6
        assert params["Det.limit_side_len"] == 1400
        assert params["Det.box_thresh"] == 0.4
        assert "unknown_key" not in params  # v3 raises on names it does not know

    def test_dotted_keys_pass_through(self):
        pytest.importorskip("rapidocr")
        params = proc.v3_params({"Det.unclip_ratio": 1.8}, "ch")
        assert params["Det.unclip_ratio"] == 1.8


def test_v3_output_is_flattened_to_legacy_rows():
    output = types.SimpleNamespace(
        boxes=[[(0, 0), (10, 0), (10, 5), (0, 5)], [(0, 10), (10, 10), (10, 15), (0, 15)]],
        txts=("Menjaga keamanan", "Kualifikasi:"),
        scores=(0.98, 0.91),
    )
    rows = _v3_rows(output)
    assert [r[1] for r in rows] == ["Menjaga keamanan", "Kualifikasi:"]
    assert rows[0][0][2] == [10.0, 5.0] and rows[1][2] == 0.91
    assert _v3_rows(None) == []
    assert _v3_rows(types.SimpleNamespace(boxes=None, txts=(), scores=())) == []


def test_engine_keeps_rec_lang_and_defaults_to_english():
    assert RapidOCREngine().rec_lang == "en"
    assert RapidOCREngine(rec_lang="CH").rec_lang == "ch"
    built = proc.build_engine("rapidocr", ocr_cfg={"rec_lang": "latin"})
    assert isinstance(built, RapidOCREngine) and built.rec_lang == "latin"


def test_text_cache_key_changes_with_recognizer(tmp_path, monkeypatch):
    """Cached text from the ch recognizer must not be served for the en one."""
    monkeypatch.setattr(proc, "_RAPIDOCR_BACKEND", "rapidocr")
    base = {"engine": "rapidocr", "cache_text": True}
    en = OCRProcessor({**base, "rec_lang": "en"}, cache_dir=tmp_path / "images")
    ch = OCRProcessor({**base, "rec_lang": "ch"}, cache_dir=tmp_path / "images")
    legacy_default = OCRProcessor(dict(base), cache_dir=tmp_path / "images")
    data = b"\xff\xd8\xff" + b"0" * 100
    en_key = en._text_cache_path(data)
    assert en_key != ch._text_cache_path(data)
    # Omitting rec_lang means "en" (the new default), not the old ch text.
    assert en_key == legacy_default._text_cache_path(data)
    # And the same settings on the legacy package are a different key again
    # (the fingerprint is computed per call, so the switch applies to `en` too).
    monkeypatch.setattr(proc, "_RAPIDOCR_BACKEND", "onnxruntime")
    assert en._text_cache_path(data) != en_key


def test_reocr_rewrites_record_from_cached_images(tmp_path):
    from src.ocr.reocr import reocr_record

    class StubProcessor:
        max_images = 3
        min_bytes = 4

        def __init__(self, root):
            self.root = root

        def _cache_path(self, url):
            return self.root / (url.rsplit("/", 1)[-1] + ".img")

        def read_image(self, data):
            return data.decode("utf-8")

        def _assemble(self, texts, processed, failed, elapsed):
            return OCRProcessor._assemble(self, texts, processed, failed, elapsed)

        engine_name = "rapidocr"

    root = tmp_path
    (root / "a.img").write_bytes("Menjaga keamanan".encode("utf-8"))
    (root / "b.img").write_bytes("Kasir".encode("utf-8"))
    record = {"image_urls": ["https://cdn/x/a", "https://cdn/x/b", "https://cdn/x/missing"],
              "image_ocr_text": "Menjagakeamanan", "image_ocr_slides": ["Menjagakeamanan"]}
    changed, read, missing = reocr_record(record, StubProcessor(root))
    assert (changed, read, missing) == (True, 2, 1)
    assert record["image_ocr_slides"] == ["Menjaga keamanan", "Kasir"]
    assert record["image_ocr_text"].startswith("--- image 1 ---")
    assert record["ocr_status"] == "ok"

    untouched = {"image_urls": ["https://cdn/x/none"], "image_ocr_text": "old"}
    assert reocr_record(untouched, StubProcessor(root)) == (False, 0, 1)
    assert untouched["image_ocr_text"] == "old"
