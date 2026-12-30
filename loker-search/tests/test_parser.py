"""Feed/profile parsing against real saved payloads."""

from __future__ import annotations

import pytest

from src.scraper.parser import (
    extract_image_urls,
    parse_feed_item,
    parse_feed_page,
    parse_profile,
    parse_profile_html,
)
from src.utils.retry import NotFoundError, UnexpectedShape, classify_response


def _ssr_page(username: str = "lokertest", user_id: str = "45659591434",
              private: bool = False) -> str:
    """Minimal page matching the live SSR shape measured 2026-08-12."""
    return (
        f'<html><head>'
        f'<meta property="og:title" content="Test Account ({username}) '
        f'&#x2022; Instagram photos and videos" />'
        f'<meta property="og:description" content="40K Followers, 0 Following, '
        f'3,392 Posts - See Instagram photos and videos" /></head>'
        f'<body>"profilePage_{user_id}" "full_name":"Test Account" '
        f'"biography":"Info loker Lampung" "follower_count":39674 '
        f'"media_count":3392 "is_private":{str(private).lower()}</body></html>'
    )


class TestParseProfileHtml:
    """The SSR page replaced the login-walled web_profile_info on 2026-08-12."""

    def test_extracts_the_facts_discovery_needs(self):
        p = parse_profile_html(_ssr_page(), "lokertest")
        assert p["user_id"] == "45659591434"
        assert p["full_name"] == "Test Account"
        assert p["biography"] == "Info loker Lampung"
        assert p["followers"] == 39674      # exact JSON beats the rounded "40K"
        assert p["posts_total"] == 3392
        assert p["is_private"] is False
        assert p["related_profiles"] == []  # no SSR equivalent

    def test_private_account_is_detected(self):
        assert parse_profile_html(_ssr_page(private=True), "x")["is_private"] is True

    def test_missing_username_raises_not_found(self):
        # Instagram serves HTTP 200 for these, so the marker carries the verdict.
        with pytest.raises(NotFoundError):
            parse_profile_html("<html><body>PolarisErrorRoot</body></html>", "nope")

    def test_profile_shaped_page_without_id_fails_loud(self):
        """A shape change must NOT be reported as 'account does not exist'.

        Silently rejecting here would blacklist every account in a run — the
        failure mode that already cost this project real accounts once.
        """
        page = '<html><meta property="og:title" content="X (@x)" /><body>x</body></html>'
        with pytest.raises(UnexpectedShape):
            parse_profile_html(page, "x")


class TestClassify401:
    def test_require_login_is_endpoint_wide_not_per_account(self):
        walled = (b'{"message":"Please wait a few minutes before you try again.",'
                  b'"require_login":true,"igweb_rollout":true,"status":"fail"}')
        assert classify_response(401, walled, "application/json") == "login_walled"

    def test_bare_401_still_reads_as_auth_required(self):
        assert classify_response(401, b'{"message":"x"}', "application/json") == "auth_required"

    def test_login_links_do_not_condemn_an_html_page(self):
        """The signed-out profile page carries login links in its own chrome."""
        body = b'<html>...<a href="/accounts/login/?next=/x/">Log in</a>...</html>'
        assert classify_response(200, body, "text/html", expect="html") == "ok"
        # ...but a JSON endpoint answering with that page is still a wall.
        assert classify_response(200, body, "text/html") == "blocked"


class TestParseFeedPage:
    def test_parses_every_item(self, feed_page):
        posts, cursor, more = parse_feed_page(feed_page)
        assert len(posts) == 12
        assert more is True
        assert cursor  # next_max_id present

    def test_core_fields_are_populated(self, feed_page):
        posts, _, _ = parse_feed_page(feed_page)
        for p in posts:
            assert p.pk and p.pk.isdigit()
            assert p.code
            assert p.published_at is not None
            assert p.username

    def test_post_url_is_built_from_the_shortcode(self, feed_page):
        posts, _, _ = parse_feed_page(feed_page)
        assert posts[0].post_url == f"https://www.instagram.com/p/{posts[0].code}/"

    def test_media_ids_are_unique(self, feed_page):
        posts, _, _ = parse_feed_page(feed_page)
        assert len({p.pk for p in posts}) == len(posts)

    def test_composite_id_is_reduced_to_the_media_pk(self):
        post = parse_feed_item({"id": "3960670621112523552_3014247243", "taken_at": 1786368755})
        assert post.pk == "3960670621112523552"

    def test_missing_pk_raises(self):
        with pytest.raises(UnexpectedShape):
            parse_feed_item({"code": "abc", "taken_at": 1})

    def test_wrong_taken_at_type_raises(self):
        with pytest.raises(UnexpectedShape):
            parse_feed_item({"pk": "1", "taken_at": "yesterday"})

    def test_missing_items_key_raises(self):
        with pytest.raises(UnexpectedShape):
            parse_feed_page({"status": "ok"})

    def test_error_status_raises(self):
        with pytest.raises(UnexpectedShape):
            parse_feed_page({"status": "fail", "items": []})

    def test_one_bad_item_does_not_kill_the_page(self, feed_page):
        broken = dict(feed_page)
        broken["items"] = [{"nonsense": True}, *feed_page["items"][:3]]
        posts, _, _ = parse_feed_page(broken)
        assert len(posts) == 3


class TestImageURLs:
    def test_single_image_post(self, feed_page):
        item = next(i for i in feed_page["items"] if i.get("media_type") == 1)
        urls = extract_image_urls(item)
        assert len(urls) == 1 and urls[0].startswith("https://")

    def test_carousel_returns_every_slide(self, feed_page):
        item = next(i for i in feed_page["items"] if i.get("media_type") == 8)
        urls = extract_image_urls(item)
        assert len(urls) == len(item["carousel_media"])
        assert len(set(urls)) == len(urls)

    def test_highest_resolution_is_chosen(self, feed_page):
        item = next(i for i in feed_page["items"] if i.get("media_type") == 1)
        best = max(item["image_versions2"]["candidates"], key=lambda c: c["width"])
        assert extract_image_urls(item)[0] == best["url"]

    def test_video_still_yields_a_thumbnail(self, feed_page):
        item = next((i for i in feed_page["items"] if i.get("media_type") == 2), None)
        if item is None:
            pytest.skip("no video in fixture")
        assert extract_image_urls(item)

    def test_no_images_returns_empty_list(self):
        assert extract_image_urls({"pk": "1"}) == []


class TestParseProfile:
    def test_extracts_account_facts(self, profile_payload):
        p = parse_profile(profile_payload)
        assert p["user_id"] == "3014247243"
        assert p["username"] == "infolokerbandung"
        assert p["is_private"] is False
        assert p["followers"] > 0

    def test_related_profiles_are_the_discovery_surface(self, profile_payload):
        p = parse_profile(profile_payload)
        assert len(p["related_profiles"]) == 9
        assert all(r["username"] for r in p["related_profiles"])

    def test_inline_posts_are_parsed(self, profile_payload):
        p = parse_profile(profile_payload)
        assert len(p["inline_posts"]) == 12
        for post in p["inline_posts"]:
            assert post.pk and post.published_at is not None

    def test_inline_carousel_children_are_collected(self, profile_payload):
        p = parse_profile(profile_payload)
        multi = [post for post in p["inline_posts"] if len(post.image_urls) > 1]
        assert multi, "fixture should contain at least one carousel"

    def test_missing_user_raises(self):
        with pytest.raises(UnexpectedShape):
            parse_profile({"data": {}})

    def test_status_ok_with_no_data_is_not_found_not_unexpected_shape(self):
        """Regression: observed live for usernames in a restricted/unavailable
        state — HTTP 200, {"status":"ok"}, no "data" key at all. The endpoint's
        own contract is intact (a real 'ok' status came back), so this is a
        per-account 404 equivalent, not a schema change worth raising loudly for."""
        with pytest.raises(NotFoundError):
            parse_profile({"status": "ok"})

    def test_status_fail_is_unexpected_shape(self):
        """A non-'ok' status with no data IS worth flagging — different failure
        mode than the quiet 'ok, but nothing here' case above."""
        with pytest.raises(UnexpectedShape):
            parse_profile({"status": "fail"})

    def test_non_dict_raises(self):
        with pytest.raises(UnexpectedShape):
            parse_profile([])  # type: ignore[arg-type]
