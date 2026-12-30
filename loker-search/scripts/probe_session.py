"""Which post surface answers for the attached session?

With cookies on, the signed-out surfaces change shape: feed/user redirects
and the profile page becomes the SPA shell. This probe reports, per
candidate, status + a masked head, so the fetcher can be pointed at
whatever the logged-in web app actually uses. Prints no cookie values.

Usage: .venv/Scripts/python scripts/probe_session.py [username] [user_id]
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.scraper import endpoints  # noqa: E402
from src.scraper.fetcher import Fetcher  # noqa: E402
from src.scraper.session_cookies import load_cookie_file  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
username = sys.argv[1] if len(sys.argv) > 1 else "infolokerbandung"
user_id = sys.argv[2] if len(sys.argv) > 2 else "3014247243"
cookies = load_cookie_file(ROOT / "config" / "session.cookies.json")
f = Fetcher(cookies=cookies, delay_between_requests=2.0, max_retries=0)


def mask(text: str) -> str:
    text = re.sub(r"[A-Za-z0-9_%-]{28,}", "<tok>", text)
    return re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "<email>", text)


def raw(label: str, url: str, headers: dict) -> None:
    r = f._raw_get(url, headers)
    body = r.text()
    loc = r.headers.get("location", "")
    note = ""
    if "json" in r.content_type:
        try:
            d = json.loads(body)
            if isinstance(d, dict):
                items = d.get("items") or (d.get("data") or {}).get("user", {}).get("edge_owner_to_timeline_media", {}).get("edges") if isinstance(d.get("data"), dict) else d.get("items")
                note = f"status={d.get('status')} keys={list(d)[:6]} items={len(items) if isinstance(items, list) else '-'} more={d.get('more_available')} next={bool(d.get('next_max_id'))}"
        except ValueError:
            note = "non-JSON"
    else:
        markers = {k: (k in body) for k in ("polaris_ordered_timeline_connection", "xdt_api__v1__feed__user_timeline_graphql_connection", "PolarisProfilePostsQuery", "edge_owner_to_timeline_media", "challenge", "require_login")}
        doc_ids = sorted(set(re.findall(r'"doc_id":"(\d{10,})"', body)))[:3]
        note = f"markers={ {k: v for k, v in markers.items() if v} } doc_ids~{len(doc_ids)}"
    print(f"{label:<26} HTTP {r.status} {len(r.content)}B ct={r.content_type.split(';')[0]} loc={mask(loc)[:90]!r} {note}")


api = endpoints.api_headers(username, user_agent=f.user_agent)
doc = endpoints.browser_headers(endpoints.BASE + "/", user_agent=f.user_agent)
raw("feed/user (www)", endpoints.user_feed(user_id, count=3), api)
raw("feed/user/username (www)", f"{endpoints.BASE}/api/v1/feed/user/{username}/username/?count=3", api)
raw("feed/user (i.instagram)", f"https://i.instagram.com/api/v1/feed/user/{user_id}/?count=3", api)
raw("profile html (www)", f"{endpoints.BASE}/{username}/", doc)
raw("web_profile_info (www)", f"{endpoints.BASE}/api/v1/users/web_profile_info/?username={username}", api)
f.close()
