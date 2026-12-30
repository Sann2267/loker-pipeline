"""OCR engine abstraction: image bytes → raw text.

Most Indonesian vacancy posts put the actual content in the flyer image, not the
caption — the verified sample in recon/README.md §3.5 had its employment type, benefit,
work location and both contact channels *only* in the image. So OCR is on by
default.

Three engines behind one interface, selected by ``ocr.engine``:

* ``rapidocr``  — ONNX, ``pip install rapidocr``. Default: no system packages,
  no sudo, works out of the box. With the v3 ``rapidocr`` package the
  recognizer is the English PP-OCRv4 model (``ocr.rec_lang: "en"``), which
  keeps the spaces between Latin-script words; the legacy
  ``rapidocr-onnxruntime`` package only ships the Chinese+English model, which
  glued Indonesian words together ("Menjagakeamanan,ketertiban") on most
  flyers and is used as a fallback only.
* ``tesseract`` — needs ``apt install tesseract-ocr tesseract-ocr-ind`` plus
  ``pytesseract``. Better on clean text, better Indonesian dictionary.
* ``none``      — disable.

**OCR never fails the run.** A missing engine, a corrupt image, or a timeout
downgrades that post to ``ocr_status`` ``skipped``/``failed`` with
``post_url`` + ``image_urls`` preserved, and the pipeline continues.
"""

from __future__ import annotations

import hashlib
import io
import logging
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)


@dataclass
class OCRResult:
    """Outcome of OCR-ing one post's images."""

    text: Optional[str] = None      # RAW engine output, concatenated per image
    status: str = "skipped"         # ok | failed | skipped | disabled
    engine: Optional[str] = None
    images_processed: int = 0
    images_failed: int = 0
    elapsed_ms: int = 0
    detail: Optional[str] = None
    per_image: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "ok" and bool(self.text)


@dataclass
class OCRReadResult:
    """One engine call's full detail — used by ``src.ocr.main`` to show what the
    engine actually saw (box, per-box score, reading order) rather than only
    the flattened string ``OCREngine.read()`` returns.

    Not every :class:`OCREngine` produces one of these — only
    :class:`RapidOCREngine`, whose box/score output makes it meaningful.
    """

    text: str
    boxes: list
    texts: list[str]
    scores: list[float]
    #: Boxes the engine detected but ``min_box_score`` filtered out before
    #: reading order was even computed.
    dropped_low_score: int = 0


class OCREngine(ABC):
    name = "base"

    @abstractmethod
    def is_available(self) -> bool: ...

    @abstractmethod
    def read(self, image_bytes: bytes) -> str: ...

    @staticmethod
    def _to_array(image_bytes: bytes, *, upscale_min_side: int = 800,
                  max_side: int = 2400, preprocess: bool = False):
        """Decode to an RGB numpy array, upscaling small flyers.

        Instagram serves images at 1080px, so the old floor of 800px almost
        never fired — this scraper's actual images were rarely small enough to
        need it. ``upscale_min_side`` defaults to 800 for compatibility but
        should be set higher (``ocr.upscale_min_side`` in settings.yaml,
        suggested 1400) to actually help dense flyer text, which is what needed
        the upscale in the first place.

        ``max_side`` bounds the opposite direction, so an oversized source image
        does not blow up processing time.

        ``preprocess``, when true, converts to grayscale and applies
        autocontrast — flyers with light text on a light gradient background
        benefit; flyers with strong color contrast do not need it, which is why
        it defaults off rather than being forced on for everyone.
        """
        import numpy as np
        from PIL import Image

        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        short_side = min(img.size)
        if short_side < upscale_min_side:
            scale = upscale_min_side / short_side
            img = img.resize((int(img.width * scale), int(img.height * scale)),
                              resample=Image.LANCZOS)
        elif max(img.size) > max_side:
            scale = max_side / max(img.size)
            img = img.resize((int(img.width * scale), int(img.height * scale)),
                              resample=Image.LANCZOS)

        if preprocess:
            from PIL import ImageOps

            img = ImageOps.autocontrast(img.convert("L")).convert("RGB")

        return np.array(img)


#: RapidOCR() constructor kwargs verified live to actually take effect (see
#: recon/README.md OCR section) — the library's own `read_yaml`/`update_params`
#: mutates its config dict in place despite the surrounding code looking like it
#: might not, so these are NOT silently ignored.
DEFAULT_ENGINE_PARAMS: dict[str, Any] = {
    # Default 0.5 keeps low-confidence guesses (logos, watermarks, decorative
    # numerals) in the output at full weight. Raising this drops noise, at the
    # cost of also dropping some genuinely faint real text.
    "text_score": 0.6,
    # Default 736 with limit_type="min" means RapidOCR immediately re-shrinks
    # whatever _to_array() upscaled the image to, on the SHORT side — so the
    # processor's own upscale step was close to a no-op. This is the one that
    # actually reaches the detector.
    "det_limit_side_len": 1400,
    # Default 0.5. Flyer text over a busy background needs a slightly more
    # permissive detector or whole words at low-contrast edges get missed
    # entirely rather than misread.
    "det_box_thresh": 0.4,
}


class RapidOCREngine(OCREngine):
    name = "rapidocr"

    def __init__(self, engine_params: dict[str, Any] | None = None,
                 min_box_score: float = 0.5,
                 upscale_min_side: int = 800,
                 preprocess: bool = False,
                 rec_lang: str = "en") -> None:
        self._engine: Any = None
        self._failed_import = False
        self._engine_params = {**DEFAULT_ENGINE_PARAMS, **(engine_params or {})}
        #: Recognition model language for the v3 package ("en", "latin", "ch").
        #: Ignored by the legacy package, which has only the ch model.
        self.rec_lang = (rec_lang or "en").lower()
        #: Which package actually answered: "rapidocr" (v3) or "onnxruntime".
        self.backend: Optional[str] = None
        #: Applied AFTER the engine's own text_score filter, as a second,
        #: independently-configurable gate — see min_box_score in settings.yaml.
        self.min_box_score = min_box_score
        self.upscale_min_side = upscale_min_side
        self.preprocess = preprocess

    def is_available(self) -> bool:
        if self._failed_import:
            return False
        if rapidocr_backend() is None:
            self._failed_import = True
            return False
        return True

    def _get(self) -> Any:
        if self._engine is None:
            if rapidocr_backend() == "rapidocr":
                from rapidocr import RapidOCR

                self._engine = RapidOCR(params=v3_params(self._engine_params, self.rec_lang))
                self.backend = "rapidocr"
            else:
                from rapidocr_onnxruntime import RapidOCR

                self._engine = RapidOCR(**self._engine_params)
                self.backend = "onnxruntime"
        return self._engine

    def read(self, image_bytes: bytes) -> str:
        return self.read_detailed(image_bytes).text

    def read_detailed(self, image_bytes: bytes) -> "OCRReadResult":
        array = self._to_array(
            image_bytes, upscale_min_side=self.upscale_min_side, preprocess=self.preprocess,
        )
        engine = self._get()
        if self.backend == "rapidocr":
            output = engine(array)
            rows = _v3_rows(output)
        else:
            rows, _elapse = engine(array)
        result = rows or []
        if not result:
            return OCRReadResult(text="", boxes=[], texts=[], scores=[], dropped_low_score=0)

        # result rows are [box, text, score]. Filter first, THEN compute
        # reading order — a stray logo box at score 0.2 must not participate in
        # column detection either.
        kept = [row for row in result
                if len(row) > 2 and row[1] and float(row[2]) >= self.min_box_score]
        dropped = len(result) - len(kept)
        if not kept:
            return OCRReadResult(text="", boxes=[], texts=[], scores=[], dropped_low_score=dropped)

        from .boxsort import reading_order

        boxes = [row[0] for row in kept]
        texts = [row[1] for row in kept]
        scores = [float(row[2]) for row in kept]
        order = reading_order(boxes)
        ordered_texts = [texts[i] for i in order]
        return OCRReadResult(
            text="\n".join(ordered_texts),
            boxes=[boxes[i] for i in order],
            texts=ordered_texts,
            scores=[scores[i] for i in order],
            dropped_low_score=dropped,
        )


class TesseractEngine(OCREngine):
    name = "tesseract"

    def __init__(self, languages: list[str] | None = None):
        self.languages = languages or ["ind", "eng"]
        self._failed_import = False

    def is_available(self) -> bool:
        if self._failed_import:
            return False
        try:
            import pytesseract

            pytesseract.get_tesseract_version()
            return True
        except Exception:
            self._failed_import = True
            return False

    def read(self, image_bytes: bytes) -> str:
        import pytesseract
        from PIL import Image

        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        if min(img.size) < 800:
            scale = 800 / min(img.size)
            img = img.resize((int(img.width * scale), int(img.height * scale)))
        return pytesseract.image_to_string(img, lang="+".join(self.languages))


class NullEngine(OCREngine):
    name = "none"

    def is_available(self) -> bool:
        return True

    def read(self, image_bytes: bytes) -> str:
        return ""


_RAPIDOCR_BACKEND: Optional[str] = ""  # "" = not probed yet


def rapidocr_backend() -> Optional[str]:
    """Which RapidOCR package is importable: ``"rapidocr"`` (v3, preferred),
    ``"onnxruntime"`` (legacy ``rapidocr-onnxruntime``), or ``None``."""
    global _RAPIDOCR_BACKEND
    if _RAPIDOCR_BACKEND == "":
        try:
            import rapidocr  # noqa: F401
            _RAPIDOCR_BACKEND = "rapidocr"
            # v3 installs its own coloured stdout handler at INFO and announces
            # every model path on each engine build -- six ANSI-coloured lines
            # per province in the dashboard log. Warnings still come through.
            logging.getLogger("RapidOCR").setLevel(logging.WARNING)
        except ImportError:
            try:
                import rapidocr_onnxruntime  # noqa: F401
                _RAPIDOCR_BACKEND = "onnxruntime"
            except ImportError:
                _RAPIDOCR_BACKEND = None
    return _RAPIDOCR_BACKEND


#: Legacy constructor kwargs -> v3 dotted parameter names. Anything already
#: dotted ("Det.limit_side_len") passes through untouched.
_V3_KEYS = {
    "text_score": "Global.text_score",
    "det_limit_side_len": "Det.limit_side_len",
    "det_box_thresh": "Det.box_thresh",
    "det_thresh": "Det.thresh",
    "det_unclip_ratio": "Det.unclip_ratio",
    "rec_batch_num": "Rec.rec_batch_num",
}


def v3_params(engine_params: dict[str, Any], rec_lang: str) -> dict[str, Any]:
    """The ``params=`` dict for ``rapidocr.RapidOCR`` (v3).

    The recognizer is selected by language: PP-OCRv4 mobile "en" keeps the
    spaces between Latin-script words, which is the whole reason for the v3
    package here. Unknown legacy keys are dropped rather than passed through,
    because v3 raises on names it does not know.
    """
    from rapidocr import LangRec, ModelType, OCRVersion

    langs = {"en": LangRec.EN, "ch": LangRec.CH}
    if hasattr(LangRec, "LATIN"):
        langs["latin"] = LangRec.LATIN
    params: dict[str, Any] = {
        "Rec.lang_type": langs.get((rec_lang or "en").lower(), LangRec.EN),
        "Rec.model_type": ModelType.MOBILE,
        "Rec.ocr_version": OCRVersion.PPOCRV4,
    }
    for key, value in (engine_params or {}).items():
        if "." in key:
            params[key] = value
        elif key in _V3_KEYS:
            params[_V3_KEYS[key]] = value
    return params


def _v3_rows(output: Any) -> list[list[Any]]:
    """v3 returns an object with ``boxes``/``txts``/``scores``; flatten it to
    the legacy ``[box, text, score]`` rows the rest of this module reads."""
    if output is None:
        return []
    boxes = getattr(output, "boxes", None)
    txts = getattr(output, "txts", None) or ()
    scores = getattr(output, "scores", None) or ()
    if boxes is None or not len(txts):
        return []
    rows = []
    for box, text, score in zip(boxes, txts, scores):
        rows.append([[[float(x), float(y)] for x, y in box], text, float(score)])
    return rows


def build_engine(name: str, languages: list[str] | None = None,
                  ocr_cfg: dict | None = None) -> OCREngine:
    key = (name or "none").lower()
    cfg = ocr_cfg or {}
    if key == "rapidocr":
        return RapidOCREngine(
            engine_params=cfg.get("engine_params"),
            min_box_score=float(cfg.get("min_box_score", 0.5)),
            upscale_min_side=int(cfg.get("upscale_min_side", 800)),
            preprocess=bool(cfg.get("preprocess", False)),
            rec_lang=str(cfg.get("rec_lang", "en")),
        )
    if key == "tesseract":
        return TesseractEngine(languages)
    if key == "none":
        return NullEngine()
    raise ValueError(f"Unknown OCR engine {name!r} (expected rapidocr|tesseract|none)")


#: One engine per worker process, built on first use and reused for the rest
#: of the run. Loading the ONNX models costs ~4.9s, so a pool that rebuilt
#: them per batch would spend more time loading than reading.
_WORKER_ENGINE: Optional["OCREngine"] = None


def _worker_read(payload: tuple[str, list[str] | None, dict, bytes]) -> str:
    """Run one image through this worker's engine. Never raises."""
    global _WORKER_ENGINE
    engine_name, languages, cfg, data = payload
    if _WORKER_ENGINE is None:
        _WORKER_ENGINE = build_engine(engine_name, languages, cfg)
    try:
        return _WORKER_ENGINE.read(data) or ""
    except Exception:
        # A corrupt image must not take the worker down with it.
        return ""


def image_cache_path(cache_dir: Path | str, url: str) -> Path:
    """Where a downloaded image lives: keyed by URL, 24 hex chars of its
    sha256. The cleaning stage (``cleaning.vision``) reads the same files
    back to show the flyer to a model, so the rule lives here once."""
    return Path(cache_dir) / f"{hashlib.sha256(url.encode('utf-8')).hexdigest()[:24]}.img"


class OCRProcessor:
    """Downloads post images and runs the configured engine over them."""

    def __init__(self, ocr_cfg: dict, fetcher: Any = None, cache_dir: str | Path | None = None):
        self.cfg = ocr_cfg or {}
        self.enabled = bool(self.cfg.get("enabled", True))
        self.engine_name = str(self.cfg.get("engine", "rapidocr")).lower()
        self.max_images = int(self.cfg.get("max_images_per_post", 3))
        self.min_bytes = int(self.cfg.get("min_image_bytes", 2048))
        self.timeout = float(self.cfg.get("timeout_seconds", 120))
        self.only_job_posts = bool(self.cfg.get("only_job_posts", True))
        self.cache_images = bool(self.cfg.get("cache_images", True))
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.fetcher = fetcher

        self._engine: Optional[OCREngine] = None
        self._availability_logged = False

        # Reading an image costs ~3.0s of CPU and the box detector is
        # single-threaded, so on the 2026-08-26 run OCR was 2h49m of pure
        # serial compute on a 16-core machine. Workers are processes rather
        # than threads because the engine is not thread-safe, and each one
        # holds its own ~514MB of ONNX models -- which is what caps the
        # default rather than the core count.
        self.workers = int(self.cfg.get("workers", 1))
        self.cache_text = bool(self.cfg.get("cache_text", True))
        self.cache_hits = 0
        self._pool: Any = None

    # -- engine --------------------------------------------------------------
    @property
    def engine(self) -> OCREngine:
        if self._engine is None:
            self._engine = build_engine(self.engine_name, self.cfg.get("languages"), self.cfg)
        return self._engine

    def available(self) -> bool:
        if not self.enabled or self.engine_name == "none":
            return False
        ok = self.engine.is_available()
        if not ok and not self._availability_logged:
            self._availability_logged = True
            hint = (
                "pip install rapidocr-onnxruntime"
                if self.engine_name == "rapidocr"
                else "apt install tesseract-ocr tesseract-ocr-ind && pip install pytesseract"
            )
            log.warning(
                "OCR engine %r is not available — continuing WITHOUT OCR "
                "(post_url and image_urls are still preserved). To enable: %s",
                self.engine_name, hint,
            )
        return ok

    # -- recognised-text cache ------------------------------------------------
    def _engine_fingerprint(self) -> str:
        """Settings that change what the engine returns.

        Cached text is only reusable while these hold. Leaving them out would
        make a tuning change silently invisible until the cache was cleared by
        hand.
        """
        relevant = {
            "engine": self.engine_name,
            # Which package and which recognizer: switching from the legacy
            # ch model to v3's en model changes almost every line of output.
            "backend": rapidocr_backend() if self.engine_name == "rapidocr" else None,
            "rec_lang": self.cfg.get("rec_lang", "en") if self.engine_name == "rapidocr" else None,
            "languages": self.cfg.get("languages"),
            "min_box_score": self.cfg.get("min_box_score"),
            "upscale_min_side": self.cfg.get("upscale_min_side"),
            "preprocess": self.cfg.get("preprocess"),
            "engine_params": self.cfg.get("engine_params"),
        }
        blob = repr(sorted(relevant.items())).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()[:8]

    def _text_cache_path(self, data: bytes) -> Optional[Path]:
        """Keyed on the image BYTES, not its URL.

        Aggregator accounts repost the same flyer, and each repost carries its
        own CDN URL, so a URL-keyed cache reads them as different images.
        Measured over 21,144 cached images: 42% were byte-identical copies of
        one already present, and one flyer appeared 162 times. Reading each of
        those again costs ~3s of fully-saturated CPU for a result already
        known.
        """
        if not (self.cache_text and self.cache_dir):
            return None
        digest = hashlib.sha256(data).hexdigest()
        return self.cache_dir.parent / "text" / self._engine_fingerprint() / f"{digest}.txt"

    def read_cached(self, data: bytes) -> Optional[str]:
        path = self._text_cache_path(data)
        if path and path.is_file():
            try:
                self.cache_hits += 1
                return path.read_text(encoding="utf-8")
            except OSError:
                return None
        return None

    def write_cached(self, data: bytes, text: str) -> None:
        path = self._text_cache_path(data)
        if not path:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        except OSError as exc:
            log.debug("could not cache OCR text: %s", exc)

    def read_image(self, data: bytes) -> str:
        """OCR one image, using the text cache when the bytes are already known."""
        cached = self.read_cached(data)
        if cached is not None:
            return cached
        text = self.engine.read(data) or ""
        self.write_cached(data, text)
        return text

    # -- images --------------------------------------------------------------
    def _cache_path(self, url: str) -> Optional[Path]:
        if not (self.cache_images and self.cache_dir):
            return None
        return image_cache_path(self.cache_dir, url)

    def download_image(self, url: str) -> Optional[bytes]:
        cached = self._cache_path(url)
        if cached and cached.is_file():
            data = cached.read_bytes()
            if len(data) >= self.min_bytes:
                return data

        if self.fetcher is None:
            log.debug("no fetcher attached; cannot download %s", url[:80])
            return None
        try:
            data = self.fetcher.get_bytes(url, label="image")
        except Exception as exc:
            log.debug("image download failed (%s): %s", type(exc).__name__, url[:80])
            return None

        if not data or len(data) < self.min_bytes:
            log.debug("image too small (%d bytes < %d): %s", len(data or b""), self.min_bytes, url[:80])
            return None

        if cached:
            try:
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_bytes(data)
            except OSError as exc:
                log.debug("could not cache image: %s", exc)
        return data

    # -- batch ---------------------------------------------------------------
    @property
    def pool(self) -> Any:
        if self._pool is None and self.workers > 1:
            from concurrent.futures import ProcessPoolExecutor

            self._pool = ProcessPoolExecutor(max_workers=self.workers)
            log.info("OCR: %d worker process(es)", self.workers)
        return self._pool

    def shutdown(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None

    def _engine_args(self) -> tuple[str, list[str] | None, dict]:
        return self.engine_name, self.cfg.get("languages"), dict(self.cfg)

    def process_many(
        self, posts: list[tuple[str, list[str], bool]]
    ) -> dict[str, OCRResult]:
        """OCR a whole account's posts at once. ``[(post_id, urls, is_job)]``.

        Downloading and reading are separated deliberately. Downloads are I/O
        against a CDN and go out together; reads are CPU and go to a process
        pool. Doing them post-by-post left both idle in turn -- the network
        waited on the previous read, and the CPU waited on the next download.
        """
        if self.workers <= 1:
            return {pid: self.process(urls, is_job_post=is_job)
                    for pid, urls, is_job in posts}

        results: dict[str, OCRResult] = {}
        pending: list[tuple[str, list[str]]] = []
        for post_id, urls, is_job in posts:
            skip = self._skip_reason(urls, is_job)
            if skip is not None:
                results[post_id] = skip
            else:
                pending.append((post_id, urls[: self.max_images]))
        if not pending:
            return results

        started = time.time()

        # Every image for every post, fetched together.
        flat = [(pid, url) for pid, urls in pending for url in urls]
        blobs: dict[tuple[str, str], bytes | None] = {}
        with ThreadPoolExecutor(max_workers=min(len(flat), 8)) as dl:
            futures = {dl.submit(self.download_image, url): (pid, url) for pid, url in flat}
            for future in as_completed(futures):
                key = futures[future]
                try:
                    blobs[key] = future.result()
                except Exception as exc:
                    log.debug("image download raised: %s: %s", type(exc).__name__, exc)
                    blobs[key] = None

        engine_args = self._engine_args()
        reads: dict[tuple[str, str], Any] = {}
        ready: dict[tuple[str, str], str] = {}
        for pid, urls in pending:
            for url in urls:
                data = blobs.get((pid, url))
                if data is None:
                    continue
                # A flyer reposted by another account has different bytes
                # of URL but identical bytes of image -- do not pay for it
                # a second time.
                cached = self.read_cached(data)
                if cached is not None:
                    ready[(pid, url)] = cached
                else:
                    reads[(pid, url)] = (self.pool.submit(_worker_read, (*engine_args, data)), data)

        for (pid, urls) in pending:
            texts: list[str] = []
            processed = failed = 0
            for url in urls:
                text = ready.get((pid, url))
                if text is None:
                    entry = reads.get((pid, url))
                    if entry is None:
                        failed += 1
                        continue
                    future, data = entry
                    try:
                        text = future.result()
                    except Exception as exc:
                        failed += 1
                        log.debug("OCR worker failed: %s: %s", type(exc).__name__, exc)
                        continue
                    self.write_cached(data, text)
                processed += 1
                if text and text.strip():
                    texts.append(text.strip())
            results[pid] = self._assemble(texts, processed, failed,
                                          int((time.time() - started) * 1000))
        return results

    def _skip_reason(self, image_urls: list[str], is_job_post: bool) -> Optional[OCRResult]:
        """The same guards :meth:`process` applies, reusable by the batch path."""
        if not self.enabled or self.engine_name == "none":
            return OCRResult(status="disabled", engine=self.engine_name)
        if self.only_job_posts and not is_job_post:
            return OCRResult(status="skipped", engine=self.engine_name, detail="not_a_job_post")
        if not image_urls:
            return OCRResult(status="skipped", engine=self.engine_name, detail="no_images")
        if not self.available():
            return OCRResult(status="skipped", engine=self.engine_name, detail="engine_unavailable")
        return None

    def _assemble(self, texts: list[str], processed: int, failed: int,
                   elapsed: int) -> OCRResult:
        if not texts:
            return OCRResult(
                status="failed" if failed else "skipped",
                engine=self.engine_name,
                images_processed=processed,
                images_failed=failed,
                elapsed_ms=elapsed,
                detail="no_text_recognized" if processed else "all_downloads_failed",
            )
        # Multi-slide carousels: keep the slide boundary visible in the raw text.
        joined = "\n\n".join(
            f"--- image {i + 1} ---\n{t}" if len(texts) > 1 else t
            for i, t in enumerate(texts)
        )
        return OCRResult(
            text=joined,
            status="ok",
            engine=self.engine_name,
            images_processed=processed,
            images_failed=failed,
            elapsed_ms=elapsed,
            per_image=texts,
        )

    # -- top level -----------------------------------------------------------
    def process(self, image_urls: list[str], *, is_job_post: bool = True) -> OCRResult:
        """OCR up to ``max_images_per_post`` images. Never raises."""
        if not self.enabled or self.engine_name == "none":
            return OCRResult(status="disabled", engine=self.engine_name)
        if self.only_job_posts and not is_job_post:
            return OCRResult(status="skipped", engine=self.engine_name, detail="not_a_job_post")
        if not image_urls:
            return OCRResult(status="skipped", engine=self.engine_name, detail="no_images")
        if not self.available():
            return OCRResult(status="skipped", engine=self.engine_name, detail="engine_unavailable")

        started = time.time()
        wanted = image_urls[: self.max_images]

        # Fetch this post's slides together rather than one after another.
        # They come from a CDN on its own clock (see fetcher.is_media_host), so
        # there is no rate limit being shared here -- a browser loading the same
        # post opens several of these at once. Serialising them meant each
        # carousel paid the full per-image latency three times over.
        downloads: list[bytes | None] = [None] * len(wanted)
        if len(wanted) > 1:
            with ThreadPoolExecutor(max_workers=min(len(wanted), 4)) as pool:
                futures = {pool.submit(self.download_image, u): i for i, u in enumerate(wanted)}
                for future in as_completed(futures):
                    index = futures[future]
                    try:
                        downloads[index] = future.result()
                    except Exception as exc:  # a download must never kill the run
                        log.debug("image download raised: %s: %s", type(exc).__name__, exc)
        elif wanted:
            downloads[0] = self.download_image(wanted[0])

        texts: list[str] = []
        processed = failed = 0

        # OCR stays sequential: it is CPU-bound and the engine is not
        # thread-safe, and the download wait it used to hide behind is gone.
        for url, data in zip(wanted, downloads):
            if time.time() - started > self.timeout:
                log.warning("OCR timeout (%.0fs) — stopping after %d image(s)", self.timeout, processed)
                break
            if data is None:
                failed += 1
                continue
            try:
                text = self.read_image(data)
            except Exception as exc:
                # A corrupt image or an engine crash must not kill the run.
                failed += 1
                log.debug("OCR failed on %s: %s: %s", url[:70], type(exc).__name__, exc)
                continue
            processed += 1
            if text and text.strip():
                texts.append(text.strip())

        elapsed = int((time.time() - started) * 1000)

        if not texts:
            return OCRResult(
                status="failed" if failed else "skipped",
                engine=self.engine_name,
                images_processed=processed,
                images_failed=failed,
                elapsed_ms=elapsed,
                detail="no_text_recognized" if processed else "all_downloads_failed",
            )

        # Multi-slide carousels: keep the slide boundary visible in the raw text.
        joined = "\n\n".join(
            f"--- image {i + 1} ---\n{t}" if len(texts) > 1 else t
            for i, t in enumerate(texts)
        )
        return OCRResult(
            text=joined,
            status="ok",
            engine=self.engine_name,
            images_processed=processed,
            images_failed=failed,
            elapsed_ms=elapsed,
            per_image=texts,
        )
