"""Dedup against what is already on portal.example.

The dashboard stores whatever URL the operator pasted, tracking parameters
and all, while this tool submits a bare permalink. If those are compared as
raw strings nothing ever matches and every vacancy gets posted twice, so the
normalisation below is the part that actually prevents duplicates.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.existing import (  # noqa: E402
    last_page, load_posted, parse_rows, post_key, posted_titles_by_post, save_posted,
)

SITE_URL = ("https://www.instagram.com/p/DaaaXLxGQRU/"
            "?utm_source=ig_web_copy_link&amp;igsh=MzRlODBiNWFlZA==")
TOOL_URL = "https://www.instagram.com/p/DaaaXLxGQRU/"


class TestPostKey:
    def test_tracking_parameters_do_not_break_the_match(self):
        assert post_key(SITE_URL, "Barista") == post_key(TOOL_URL, "Barista")

    def test_html_escaped_ampersand_is_handled(self):
        assert "amp;" not in post_key(SITE_URL, "Barista")

    def test_title_is_part_of_the_key(self):
        """One post advertising several roles is several listings, and the
        operator has already entered posts that way."""
        assert post_key(TOOL_URL, "Barista") != post_key(TOOL_URL, "Kasir")

    def test_title_comparison_ignores_case_and_padding(self):
        assert post_key(TOOL_URL, "  BARISTA ") == post_key(TOOL_URL, "barista")

    def test_reel_and_post_urls_both_reduce_to_the_shortcode(self):
        assert post_key("https://www.instagram.com/reel/ABC123/", "X") == \
               post_key("https://www.instagram.com/p/ABC123/", "X")

    def test_unparseable_url_still_produces_a_stable_key(self):
        assert post_key("https://example.com/x/", "X") == post_key("https://example.com/x", "X")


class TestParsing:
    ROW = """
    <tr>
      <td>1</td>
      <td>
        <div style="font-weight:700;">Mekanik</div>
        <div style="font-size:.78rem;">GOLDEN RIMS</div>
        <div style="font-size:.75rem;">Bandar Lampung</div>
        <div><span>25 Aug 2026</span>
          <a href="https://www.instagram.com/p/DcVPzJTxZoT/" target="_blank">Sumber</a>
        </div>
      </td>
    </tr>
    """

    def test_a_row_yields_title_company_and_source(self):
        rows = parse_rows(self.ROW)
        assert len(rows) == 1
        assert rows[0]["title"] == "Mekanik"
        assert rows[0]["company_name"] == "GOLDEN RIMS"
        assert "DcVPzJTxZoT" in rows[0]["source_url"]

    def test_rows_without_a_source_link_are_ignored(self):
        assert parse_rows("<tr><td>Header</td></tr>") == []

    def test_pager_reports_the_last_page(self):
        assert last_page('<a href="?page=1">1</a><a href="?page=9">9</a>') == 9
        assert last_page("<p>no pager here</p>") == 1


class TestSnapshot:
    def test_saved_rows_round_trip_into_matching_keys(self, tmp_path):
        path = tmp_path / "posted.json"
        save_posted([{"source_url": SITE_URL, "title": "Barista"}], path)
        assert post_key(TOOL_URL, "Barista") in load_posted(path)

    def test_missing_snapshot_is_empty_not_an_error(self, tmp_path):
        assert load_posted(tmp_path / "nope.json") == set()

    def test_corrupt_snapshot_is_empty_not_an_error(self, tmp_path):
        path = tmp_path / "posted.json"
        path.write_text("{not json", encoding="utf-8")
        assert load_posted(path) == set()

    def test_titles_are_indexed_by_post_for_the_near_miss_warning(self, tmp_path):
        path = tmp_path / "posted.json"
        save_posted([
            {"source_url": SITE_URL, "title": "Barista"},
            {"source_url": TOOL_URL, "title": "Kasir"},
        ], path)
        index = posted_titles_by_post(path)
        assert len(index) == 1, "both rows are the same Instagram post"
        assert sorted(next(iter(index.values()))) == ["Barista", "Kasir"]
