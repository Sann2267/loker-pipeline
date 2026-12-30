"""Parse OCR text into structured fields — without destroying the raw text.

The contract from the spec:

    {"image_ocr_text": "...raw OCR result...",
     "job_title": "...", "company_name": "...",
     "requirements": "...", "application_method": "..."}

``image_ocr_text`` always holds the engine's untouched output. This module
produces the *parsed* view separately, and :func:`merge_caption_and_ocr` layers
it **under** the caption-derived fields — the caption is the more reliable
source, so OCR only fills gaps and never overwrites.

OCR text needs one extra step the caption does not: RapidOCR emits recognised
boxes in reading order but drops the spaces inside them
(``Produksifoto&video``), and a two-column flyer interleaves its columns. So we
re-space before parsing, and we do not trust line adjacency as strongly as we do
in a caption.
"""

from __future__ import annotations

import logging
from typing import Optional

from ..extraction.caption import CaptionExtractor, ExtractedFields
from ..utils.text import repair_ocr_spacing

log = logging.getLogger(__name__)


class OCRTextParser:
    """Runs the caption extractor over re-spaced OCR text."""

    def __init__(self, keywords: dict):
        self._extractor = CaptionExtractor(keywords)

    def parse(self, ocr_text: str | None) -> ExtractedFields:
        """Structured fields from raw OCR text. The input is never mutated."""
        if not ocr_text or not ocr_text.strip():
            return ExtractedFields()
        repaired = repair_ocr_spacing(ocr_text)
        try:
            return self._extractor.extract(repaired)
        except Exception as exc:
            # Parsing OCR noise must never break the run; the raw text survives.
            log.debug("OCR parse failed (%s: %s) — raw text preserved", type(exc).__name__, exc)
            return ExtractedFields()


def merge_caption_and_ocr(
    caption_fields: ExtractedFields,
    ocr_fields: ExtractedFields,
) -> tuple[ExtractedFields, Optional[str]]:
    """Combine both views, caption first.

    Returns ``(merged, extraction_source)`` where ``extraction_source`` is one of
    ``caption``, ``ocr``, ``caption+ocr``, ``none`` — recorded on every output
    record so a consumer can tell where a field came from.
    """
    caption_has = _has_values(caption_fields)
    ocr_has = _has_values(ocr_fields)

    merged = caption_fields.merge(ocr_fields)

    if caption_has and ocr_has:
        # Only claim "caption+ocr" when OCR actually contributed something the
        # caption lacked, rather than whenever both happen to be non-empty.
        contributed = any(
            getattr(caption_fields, name) in (None, "") and getattr(ocr_fields, name) not in (None, "")
            for name in ("job_title", "company_name", "employment_type", "salary",
                         "description", "requirements", "application_method")
        )
        source = "caption+ocr" if contributed else "caption"
    elif caption_has:
        source = "caption"
    elif ocr_has:
        source = "ocr"
    else:
        source = "none"

    return merged, source


def _has_values(fields: ExtractedFields) -> bool:
    return any(
        getattr(fields, name) not in (None, "")
        for name in ("job_title", "company_name", "employment_type", "salary",
                     "description", "requirements", "application_method")
    )
