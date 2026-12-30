"""Duplicate detection.

Three keys, tried in the order configured under ``dedup.strategy``:

1. ``post_id`` — Instagram's numeric media ``pk``. Authoritative and stable.
2. ``post_url`` — canonicalised ``https://www.instagram.com/p/<shortcode>/``.
   Used when a record arrived from a surface that exposes the shortcode but not
   the pk (the embed and oEmbed fallbacks).
3. ``content_hash`` — SHA-256 over ``username|published_at|normalized caption``.
   The last resort, and the one that also catches the same vacancy reposted by
   the same account with a fresh media id.

The same account legitimately reposts a vacancy to different accounts, so the
hash deliberately includes the username: cross-account reposts are kept (they
are different sources for the same job) while same-account repeats collapse.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Iterable, Optional, Protocol

from .text import normalize

log = logging.getLogger(__name__)

_SHORTCODE_RE = re.compile(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)")


def canonical_post_url(url: str | None, shortcode: str | None = None) -> Optional[str]:
    """Reduce any Instagram post URL to one canonical form.

    ``https://instagram.com/reel/ABC123/?igshid=xyz&utm_source=ig_embed``
    → ``https://www.instagram.com/p/ABC123/``

    Reels and TV share the post-id namespace with ``/p/``, so they normalise to
    ``/p/`` — otherwise the same post discovered via two surfaces counts twice.
    """
    code = shortcode
    if not code and url:
        m = _SHORTCODE_RE.search(url)
        if m:
            code = m.group(1)
    if not code:
        return None
    return f"https://www.instagram.com/p/{code}/"


def content_hash(
    username: str | None,
    published_at: str | None,
    caption: str | None,
) -> str:
    """Deterministic hash over stable, publicly-available fields."""
    parts = [
        (username or "").strip().lower(),
        (published_at or "").strip(),
        normalize(caption, keep_newlines=False),
    ]
    joined = "|".join(parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


class SeenStore(Protocol):
    """Anything that can answer 'have I stored this key before?' across runs."""

    def has_key(self, key: str) -> bool: ...


class Deduplicator:
    """In-memory set for the current run, optionally backed by a cross-run store."""

    def __init__(
        self,
        strategy: Iterable[str] = ("post_id", "post_url", "content_hash"),
        seen_store: SeenStore | None = None,
    ):
        self.strategy = [s for s in strategy]
        if not self.strategy:
            raise ValueError("dedup.strategy must list at least one key")
        unknown = set(self.strategy) - {"post_id", "post_url", "content_hash"}
        if unknown:
            raise ValueError(f"Unknown dedup strategy key(s): {sorted(unknown)}")
        self._seen: set[str] = set()
        self._store = seen_store
        self.cross_run_hits = 0

    def key_for(self, record: dict) -> Optional[str]:
        """First available key per the configured order. ``None`` = unidentifiable."""
        for name in self.strategy:
            if name == "post_id" and record.get("post_id"):
                return f"id:{record['post_id']}"
            if name == "post_url":
                url = canonical_post_url(record.get("post_url"))
                if url:
                    return f"url:{url}"
            if name == "content_hash":
                digest = content_hash(
                    record.get("account_username"),
                    record.get("published_at"),
                    record.get("caption"),
                )
                return f"hash:{digest}"
        return None

    def is_duplicate(self, record: dict) -> bool:
        """True if seen this run, or (when a store is attached) in a previous run."""
        key = self.key_for(record)
        if key is None:
            # Nothing identifies this record. Keep it, but say so — silently
            # dropping unidentifiable rows loses data with no audit trail.
            log.warning(
                "record has no dedup key (no post_id/post_url/caption): account=%r",
                record.get("account_username"),
            )
            return False

        if key in self._seen:
            return True

        if self._store is not None and self._store.has_key(key):
            self._seen.add(key)
            self.cross_run_hits += 1
            return True

        self._seen.add(key)
        return False

    def has_seen(self, record: dict) -> bool:
        """Read-only twin of :meth:`is_duplicate`: is this record already known?

        Registers nothing and counts nothing, so it can be asked *before* a
        record is fetched in full -- the profile surface uses it to skip the
        post page of anything the corpus already holds -- without making the
        real dedup pass later see that record as a duplicate of itself.
        """
        key = self.key_for(record)
        if key is None:
            return False
        if key in self._seen:
            return True
        return self._store is not None and self._store.has_key(key)

    def __len__(self) -> int:
        return len(self._seen)
