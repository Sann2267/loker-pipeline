"""Small text-normalization helpers shared by candidate generation and scoring."""
from __future__ import annotations

import re
import unicodedata


def slugify(name: str) -> str:
    """'Bandar Lampung' -> 'bandarlampung' -- for building username candidates."""
    n = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    n = n.lower().strip()
    n = re.sub(r"[^a-z0-9]+", "", n)
    return n


def alpha_only(text: str | None) -> str:
    if not text:
        return ""
    n = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9\s]+", " ", n.lower())


def extract_hashtags(text: str | None) -> list[str]:
    if not text:
        return []
    return [h.lower() for h in re.findall(r"#(\w+)", text)]
