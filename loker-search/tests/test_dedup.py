"""Duplicate detection and URL canonicalisation."""

from __future__ import annotations

import pytest

from src.utils.dedup import Deduplicator, canonical_post_url, content_hash


class TestCanonicalPostURL:
    @pytest.mark.parametrize("url", [
        "https://www.instagram.com/p/Db3IPIDvNsg/",
        "https://instagram.com/p/Db3IPIDvNsg/",
        "http://www.instagram.com/p/Db3IPIDvNsg",
        "https://www.instagram.com/p/Db3IPIDvNsg/?utm_source=ig_embed&igshid=abc",
        "https://www.instagram.com/reel/Db3IPIDvNsg/",
        "https://www.instagram.com/reels/Db3IPIDvNsg/",
        "https://www.instagram.com/tv/Db3IPIDvNsg/",
    ])
    def test_every_form_collapses_to_one(self, url):
        assert canonical_post_url(url) == "https://www.instagram.com/p/Db3IPIDvNsg/"

    def test_shortcode_argument_works_without_a_url(self):
        assert canonical_post_url(None, "Db3IPIDvNsg") == "https://www.instagram.com/p/Db3IPIDvNsg/"

    def test_unparseable_returns_none(self):
        assert canonical_post_url("https://example.com/nothing") is None
        assert canonical_post_url(None, None) is None


class TestContentHash:
    def test_is_deterministic(self):
        a = content_hash("lokerbandung", "2026-08-10T13:32:35Z", "Dibutuhkan admin")
        b = content_hash("lokerbandung", "2026-08-10T13:32:35Z", "Dibutuhkan admin")
        assert a == b and len(a) == 64

    def test_ignores_cosmetic_caption_differences(self):
        """Emoji and case changes must not defeat the fallback key."""
        a = content_hash("acc", "2026-08-10T00:00:00Z", "Dibutuhkan ADMIN 🔥")
        b = content_hash("acc", "2026-08-10T00:00:00Z", "dibutuhkan admin")
        assert a == b

    def test_different_account_gives_a_different_hash(self):
        """A cross-account repost is a distinct source and must be kept."""
        a = content_hash("acc_one", "2026-08-10T00:00:00Z", "same caption")
        b = content_hash("acc_two", "2026-08-10T00:00:00Z", "same caption")
        assert a != b


class TestDeduplicator:
    def _rec(self, **kw):
        base = {"post_id": "1", "post_url": "https://www.instagram.com/p/AAA/",
                "account_username": "acc", "published_at": "2026-08-10T00:00:00Z",
                "caption": "Dibutuhkan admin"}
        base.update(kw)
        return base

    def test_first_sighting_is_not_a_duplicate(self):
        assert not Deduplicator().is_duplicate(self._rec())

    def test_same_post_id_is_a_duplicate(self):
        d = Deduplicator()
        d.is_duplicate(self._rec())
        assert d.is_duplicate(self._rec(post_url="https://www.instagram.com/p/DIFFERENT/"))

    def test_url_variants_collapse_when_id_is_missing(self):
        d = Deduplicator(strategy=["post_url"])
        d.is_duplicate(self._rec(post_id=None))
        assert d.is_duplicate(self._rec(
            post_id=None, post_url="https://instagram.com/reel/AAA/?igshid=x"))

    def test_content_hash_catches_a_repost_with_a_new_id(self):
        d = Deduplicator(strategy=["content_hash"])
        d.is_duplicate(self._rec(post_id="1"))
        assert d.is_duplicate(self._rec(post_id="999", post_url=None))

    def test_different_posts_are_kept(self):
        d = Deduplicator()
        assert not d.is_duplicate(self._rec(post_id="1"))
        assert not d.is_duplicate(self._rec(post_id="2", post_url="https://www.instagram.com/p/BBB/"))
        assert len(d) == 2

    def test_strategy_order_is_respected(self):
        d = Deduplicator(strategy=["post_id", "post_url", "content_hash"])
        assert d.key_for(self._rec()).startswith("id:")
        assert d.key_for(self._rec(post_id=None)).startswith("url:")
        assert d.key_for(self._rec(post_id=None, post_url=None)).startswith("hash:")

    def test_unknown_strategy_key_raises(self):
        with pytest.raises(ValueError):
            Deduplicator(strategy=["not_a_key"])

    def test_cross_run_store_is_consulted(self):
        class Store:
            def has_key(self, key: str) -> bool:
                return key == "id:1"

        d = Deduplicator(seen_store=Store())
        assert d.is_duplicate(self._rec(post_id="1"))
        assert d.cross_run_hits == 1
        assert not d.is_duplicate(self._rec(post_id="2", post_url="https://www.instagram.com/p/B/"))

    def test_real_feed_page_has_no_internal_duplicates(self, feed_page):
        from src.scraper.parser import parse_feed_page

        posts, _, _ = parse_feed_page(feed_page)
        d = Deduplicator()
        dupes = sum(
            d.is_duplicate({"post_id": p.pk, "post_url": p.post_url,
                            "account_username": p.username,
                            "published_at": str(p.published_at), "caption": p.caption_text})
            for p in posts
        )
        assert dupes == 0
        assert len(d) == len(posts)
