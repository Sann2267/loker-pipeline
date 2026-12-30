"""Request pacing: two clocks, and a rate that tunes itself.

The 2026-08-26 run made 8,454 requests in 5h41m and 96% of them succeeded --
the wall-clock was this project's own pacing, not Instagram refusing. These
tests lock in the two things that fixed it.
"""

from __future__ import annotations

import time

import pytest

from src.scraper.fetcher import Fetcher, is_media_host

API_URL = "https://www.instagram.com/api/v1/feed/user/123/"
MEDIA_URL = "https://fcgk15-1.fna.fbcdn.net/v/t51.29350-15/abc.jpg"


class TestMediaHostDetection:
    @pytest.mark.parametrize("url", [
        "https://fcgk15-1.fna.fbcdn.net/v/t51.29350-15/abc.jpg",
        "https://scontent-cgk1-2.cdninstagram.com/v/t51/xyz.webp",
        "https://instagram.fcgk3-1.fna.fbcdn.net/v/photo.jpg",
    ])
    def test_cdn_urls_are_media(self, url):
        assert is_media_host(url)

    @pytest.mark.parametrize("url", [
        "https://www.instagram.com/api/v1/feed/user/123/",
        "https://www.instagram.com/lokerbandung/",
        "https://i.instagram.com/api/v1/users/web_profile_info/",
    ])
    def test_api_urls_are_not_media(self, url):
        assert not is_media_host(url)

    def test_a_lookalike_hostname_is_not_media(self):
        """Matching on a substring of the full URL rather than the hostname
        would let a path or query component decide the pacing."""
        assert not is_media_host("https://evil.example.com/?x=cdninstagram.com")


class TestTwoClocks:
    def test_media_does_not_wait_out_the_api_pace(self):
        """The whole point: 3,359 image downloads were each paying the API's
        2.5s even though the CDN never asked them to."""
        fetcher = Fetcher(delay_between_requests=5.0, media_delay=0.0)
        fetcher._last_api_at = time.time()

        started = time.time()
        assert fetcher._throttle(MEDIA_URL) is True
        assert time.time() - started < 0.2

    def test_api_still_waits_out_the_api_pace(self):
        fetcher = Fetcher(delay_between_requests=0.4, media_delay=0.0)
        fetcher._last_api_at = time.time()

        started = time.time()
        assert fetcher._throttle(API_URL) is False
        assert time.time() - started >= 0.3

    def test_an_api_call_does_not_wait_out_a_media_call(self):
        fetcher = Fetcher(delay_between_requests=0.0, media_delay=5.0)
        fetcher._last_media_at = time.time()

        started = time.time()
        fetcher._throttle(API_URL)
        assert time.time() - started < 0.2

    def test_media_pacing_is_honoured_when_configured(self):
        """0 is the default, not a hard-coded assumption -- if the CDN ever
        does start refusing, raising media_delay has to actually work."""
        fetcher = Fetcher(delay_between_requests=0.0, media_delay=0.4)
        fetcher._last_media_at = time.time()

        started = time.time()
        fetcher._throttle(MEDIA_URL)
        assert time.time() - started >= 0.3


class TestAdaptivePacing:
    def test_a_refusal_slows_the_api_down(self):
        fetcher = Fetcher(delay_between_requests=1.2, adaptive=True, max_delay=8.0)
        fetcher._slow_down()
        assert fetcher._api_delay == pytest.approx(2.4)

    def test_backoff_is_capped(self):
        fetcher = Fetcher(delay_between_requests=1.2, adaptive=True, max_delay=3.0)
        for _ in range(10):
            fetcher._slow_down()
        assert fetcher._api_delay == 3.0

    def test_recovery_needs_a_streak_and_never_goes_below_the_floor(self):
        fetcher = Fetcher(delay_between_requests=1.2, adaptive=True)
        fetcher._slow_down()
        backed_off = fetcher._api_delay

        for _ in range(19):
            fetcher._speed_up()
        assert fetcher._api_delay == backed_off, "recovered before the streak completed"

        fetcher._speed_up()
        assert fetcher._api_delay < backed_off

        for _ in range(500):
            fetcher._speed_up()
        assert fetcher._api_delay >= 1.2, "recovered past the configured floor"

    def test_a_success_streak_does_nothing_when_already_at_the_floor(self):
        fetcher = Fetcher(delay_between_requests=1.2, adaptive=True)
        for _ in range(50):
            fetcher._speed_up()
        assert fetcher._api_delay == 1.2

    def test_adaptive_can_be_turned_off(self):
        fetcher = Fetcher(delay_between_requests=1.2, adaptive=False)
        fetcher._slow_down()
        assert fetcher._api_delay == 1.2


class TestProxy:
    def test_no_proxy_by_default(self):
        assert Fetcher().proxy is None

    def test_proxy_is_carried_onto_the_session(self):
        """Only the wiring is asserted -- opening the session would need a
        live proxy, and the point is that the value is not silently dropped."""
        fetcher = Fetcher(proxy="http://user:pass@gate.example.com:7000")
        assert fetcher.proxy == "http://user:pass@gate.example.com:7000"
