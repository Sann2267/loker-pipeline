"""Hashtag and mention handling.

Thin wrapper over :mod:`src.utils.text` so callers import from the extraction
package like every other extractor, plus the tag-classification helper the
discovery scorer uses.
"""

from __future__ import annotations

from ..utils.text import extract_hashtags, extract_mentions, split_hashtag


def parse(caption: str | None) -> tuple[list[str], list[str]]:
    """``(hashtags, mentions)`` from a caption, original case, de-duplicated."""
    return extract_hashtags(caption), extract_mentions(caption)


def expand(tags: list[str]) -> list[str]:
    """``["LokerCimahi"]`` → ``["loker cimahi"]`` for keyword matching."""
    return [split_hashtag(t) for t in tags]


def job_related(tags: list[str], job_terms: list[str]) -> list[str]:
    """Subset of tags that carry a job term once split."""
    terms = [t.lower() for t in job_terms]
    out = []
    for tag in tags:
        expanded = split_hashtag(tag)
        if any(term in expanded for term in terms):
            out.append(tag)
    return out


__all__ = ["parse", "expand", "job_related", "extract_hashtags", "extract_mentions", "split_hashtag"]
