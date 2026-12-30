"""auth.mode=cookie: loading a browser export, attaching it, and the brakes."""

from __future__ import annotations

import json

import pytest

from src.scraper.fetcher import Fetcher
from src.scraper.session_cookies import CookieFileError, describe, load_cookie_file, mask, parse_cookie_text
from src.utils.retry import RequestBudgetExhausted


def test_parse_json_array_object_and_netscape():
    arr = json.dumps([{"name": "sessionid", "value": "abc"}, {"name": "csrftoken", "value": "t"}, {"name": "x"}])
    assert parse_cookie_text(arr) == {"sessionid": "abc", "csrftoken": "t"}
    assert parse_cookie_text('{"sessionid": "abc", "mid": null}') == {"sessionid": "abc"}
    netscape = "# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t1900000000\tsessionid\tabc\n.instagram.com\tTRUE\t/\tFALSE\t0\tcsrftoken\tt\n"
    assert parse_cookie_text(netscape) == {"sessionid": "abc", "csrftoken": "t"}


def test_load_requires_sessionid(tmp_path):
    p = tmp_path / "c.json"
    p.write_text('[{"name": "csrftoken", "value": "t"}]', encoding="utf-8")
    with pytest.raises(CookieFileError):
        load_cookie_file(p)
    with pytest.raises(CookieFileError):
        load_cookie_file(tmp_path / "missing.json")
    p.write_text('[{"name": "sessionid", "value": "abcdefghijkl"}]', encoding="utf-8")
    assert load_cookie_file(p) == {"sessionid": "abcdefghijkl"}


def test_mask_never_leaks_the_value():
    assert mask("short") == "*****"
    m = mask("1234567890abcdef")
    assert "1234567890abcdef" not in m and m.startswith("123") and m.endswith("(16 chars)")
    assert "sessionid 123" in describe({"sessionid": "1234567890abcdef", "ds_user_id": "42", "zz": "1"})


def test_fetcher_attaches_cookies_and_csrf_header():
    f = Fetcher(cookies={"sessionid": "abc", "csrftoken": "tok"})
    assert f.session.cookies.get("sessionid") == "abc"
    assert f.authenticated is True
    headers = f._with_session_headers("https://www.instagram.com/api/v1/x/", {"Accept": "*/*"})
    assert headers["X-CSRFToken"] == "tok"
    # Media hosts never get the API headers.
    assert "X-CSRFToken" not in f._with_session_headers("https://scontent.cdninstagram.com/a.jpg", {})
    f.close()


def test_fetcher_budget_stops_api_requests_not_media():
    f = Fetcher(cookies={"sessionid": "abc"}, request_budget=2)
    f._api_requests = 2
    with pytest.raises(RequestBudgetExhausted):
        f._check_budget("https://www.instagram.com/api/v1/feed/user/1/")
    f._check_budget("https://scontent.cdninstagram.com/a.jpg")  # CDN is outside the budget
    g = Fetcher()
    g._api_requests = 10_000
    g._check_budget("https://www.instagram.com/api/v1/feed/user/1/")  # 0 = unlimited
    f.close()
    g.close()
