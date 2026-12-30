"""The flyer image as extractor input, next to its OCR text.

Why. OCR turns a flyer into lines and loses the layout that says which
lines belong together: on a three-role flyer the model then sees one
"Kualifikasi" list and cannot tell whose it is; a phone number set in a
decorative font, or an employer named only in a logo, never reaches the
text at all. Measured 2026-09-10 over 743 records: 197 had no readable
number and 110 no employer, and a quarter of the rows that did pass carried
another role's block. A multimodal model reading the image itself sees the
columns, the headings and the logo. The OCR text still travels along as a
hint, and everything the model returns is checked in ``llm.validate`` as
before.

Only the OCR image cache is read (``data/ocr/images``); this module never
downloads. A post whose images were never cached simply goes the text way.
"""
from __future__ import annotations

import hashlib
import io
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from ..ocr.processor import image_cache_path

log = logging.getLogger(__name__)


@dataclass
class ImageInput:
    data: bytes      #: what is sent: a resized JPEG
    mime: str
    digest: str      #: sha256 of the cached original -- the cache key


def prepare_image(raw: bytes, *, max_side: int = 1280, quality: int = 85) -> Optional[bytes]:
    """A JPEG no larger than ``max_side`` on its long edge, or None when the
    bytes are not an image.

    Flyers are 1080 px wide; sending them as they are costs the same tokens
    as a resized copy but three to four times the upload, and the text is
    still legible at 1280.
    """
    try:
        from PIL import Image
    except ImportError:
        log.warning("Pillow is not installed; images cannot be sent to the model")
        return None
    try:
        with Image.open(io.BytesIO(raw)) as im:
            rgb = im.convert("RGB")
            rgb.thumbnail((max_side, max_side))
            buf = io.BytesIO()
            rgb.save(buf, "JPEG", quality=quality, optimize=True)
            return buf.getvalue()
    except (OSError, ValueError) as exc:
        log.debug("image not usable (%s): %s", type(exc).__name__, exc)
        return None


def cached_images(record: dict, cache_dir: Path, *, max_images: int = 3, max_side: int = 1280,
                  quality: int = 85, min_bytes: int = 2048) -> list[ImageInput]:
    """The record's flyer images from the OCR cache, ready to send."""
    out: list[ImageInput] = []
    for url in list(record.get("image_urls") or [])[:max_images]:
        path = image_cache_path(cache_dir, url)
        try:
            raw = path.read_bytes() if path.is_file() else b""
        except OSError:
            raw = b""
        if len(raw) < min_bytes:
            continue
        data = prepare_image(raw, max_side=max_side, quality=quality)
        if data:
            out.append(ImageInput(data=data, mime="image/jpeg", digest=hashlib.sha256(raw).hexdigest()))
    return out


def has_cached_images(record: dict, cache_dir: Path, *, max_images: int = 3) -> bool:
    """Cheap check before deciding to send a post to a vision model."""
    return any(image_cache_path(cache_dir, url).is_file()
               for url in list(record.get("image_urls") or [])[:max_images])
