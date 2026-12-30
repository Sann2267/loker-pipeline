"""Every Instagram URL this project touches, in one place.

Isolated deliberately: these are the most volatile part of the system. When
Instagram changes a path or a required header, this file is the only one that
needs editing.

All four surfaces below were verified anonymously on 2026-08-11 — see recon/README.md
for the status codes, response sizes and pagination evidence.

Surfaces deliberately NOT implemented, because Instagram requires a logged-in
session for them (probed, recorded, not circumvented):

    /web/search/topsearch/            401
    /api/v1/fbsearch/topsearch/       404
    /api/v1/fbsearch/web/top_serp/    302 → /accounts/login/
    /explore/tags/<tag>/              301 → /accounts/login/
    /api/v1/tags/web_info/            302 → /accounts/login/
    /api/v1/tags/logged_out_web_info/ 404
"""

from __future__ import annotations

from urllib.parse import quote

BASE = "https://www.instagram.com"

#: Public web app id sent by instagram.com itself for signed-out reads.
IG_APP_ID = "936619743392459"
IG_ASBD_ID = "129477"

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def browser_headers(referer: str = BASE + "/", user_agent: str = DESKTOP_UA) -> dict[str, str]:
    """Headers an ordinary signed-out browser sends when loading a page.

    ``user_agent`` must match whatever TLS profile the Fetcher is impersonating
    (src/scraper/browser_profiles.py) — a UA/TLS mismatch is itself a bot
    signal, so callers should always pass the fetcher's own ``user_agent``
    rather than rely on the ``DESKTOP_UA`` default.
    """
    return {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": referer,
        "Upgrade-Insecure-Requests": "1",
    }


def api_headers(username: str | None = None, user_agent: str = DESKTOP_UA) -> dict[str, str]:
    """Headers the instagram.com web app sends on its own XHR calls.

    Only platform-contract headers are added (``x-ig-app-id``, ``x-asbd-id``) —
    no anti-bot guesswork. ``curl_cffi``'s impersonation supplies the rest of a
    real browser's header order and TLS fingerprint. See ``browser_headers``
    above re: keeping ``user_agent`` matched to the impersonation profile.
    """
    referer = f"{BASE}/{username}/" if username else f"{BASE}/"
    return {
        "User-Agent": user_agent,
        "Accept": "*/*",
        "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
        "X-IG-App-ID": IG_APP_ID,
        "X-ASBD-ID": IG_ASBD_ID,
        "X-Requested-With": "XMLHttpRequest",
        "Referer": referer,
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }


# --------------------------------------------------------------------------
# S1 — profile lookup. LOGIN-WALLED since 2026-08-12; superseded by S1b below.
#
# Re-measured 2026-08-12: answers 401 to every anonymous client with
#   {"message":"Please wait a few minutes before you try again.",
#    "require_login":true,"igweb_rollout":true,"status":"fail"}
# Identical across 9 TLS profiles, unchanged after 157 idle minutes, while
# /{username}/ and feed/user kept returning 200 on the same IP in the same
# session — so it is a staged rollout, not a rate limit and not an IP block.
# Kept only so the classifier can name it; nothing calls it.
# --------------------------------------------------------------------------
def web_profile_info(username: str) -> str:
    """DEPRECATED — login-walled. Use :func:`profile_url` + :func:`user_feed`."""
    return f"{BASE}/api/v1/users/web_profile_info/?username={quote(username)}"


# --------------------------------------------------------------------------
# S1b — the replacement profile surface: the signed-out server-rendered page.
#       Carries user_id, full_name, biography, follower_count, is_private.
#       Does NOT carry edge_related_profiles, so snowball discovery has no
#       source any more (measured: the only username embedded is the profile's
#       own). Seeds and templates still work.
# --------------------------------------------------------------------------
def user_info(user_id: str) -> str:
    """Thin live JSON (pk/username/profile_pic) — confirms an id still resolves."""
    return f"{BASE}/api/v1/users/{quote(str(user_id))}/info/"


# --------------------------------------------------------------------------
# S2 — the pagination workhorse. Strictly reverse-chronological, 12 items per
#      page regardless of `count`, cursor in `next_max_id`.
#
#      LOGIN-WALLED since 2026-09-04 11:14 (same require_login/igweb_rollout
#      body that walled S1 on 2026-08-12). Re-measured 2026-09-05: 401 on
#      www. and i.instagram.com, desktop and mobile user agents, with and
#      without X-IG-App-ID; 447 consecutive occurrences in the run log, zero
#      successes. It is a staged rollout, not a throttle -- waiting, retrying
#      and deferring do nothing. The pipeline falls back to S2b + S3b.
# --------------------------------------------------------------------------
def user_feed(user_id: str, count: int = 12, max_id: str | None = None) -> str:
    url = f"{BASE}/api/v1/feed/user/{quote(str(user_id))}/?count={int(count)}"
    if max_id:
        url += f"&max_id={quote(str(max_id))}"
    return url


# --------------------------------------------------------------------------
# S2b — the signed-out profile page (profile_url below) also preloads the 12
#       newest posts: {"data":{"xig_user_by_username":{
#       "polaris_ordered_timeline_connection":{"edges":[...]}}}}. List only:
#       pk, code, caption, cover image, a day-precision date. Parsed by
#       parser.parse_profile_posts_html; no signed-out pagination (the GraphQL
#       continuation with the page's own queryID answers field_exception).
#
# S3b — the signed-out post page (post_url below) preloads the FULL node under
#       {"data":{"xig_polaris_media":{"if_not_gated_logged_out":{...}}}}:
#       taken_at, carousel_media[].image_versions2, like/comment counts,
#       location. Parsed by parser.parse_post_page_html. ~850 KB per page.
#
#       Measured live 2026-09-05. Together they replace S2 at 1 + N requests
#       per account, N = posts in the date window not already in the corpus.
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# S3 — post-detail fallback. HTML page carrying contextJSON → gql_data.
#      (2026-09-05: the page no longer embeds contextJSON; caption and one
#      image are still server-rendered. S3b is the richer surface now.)
# --------------------------------------------------------------------------
def post_embed(shortcode: str) -> str:
    return f"{BASE}/p/{quote(shortcode)}/embed/captioned/"


# --------------------------------------------------------------------------
# S4 — caption-only fallback. Official oEmbed; returns caption in `title`.
# --------------------------------------------------------------------------
def oembed(shortcode: str) -> str:
    post = f"{BASE}/p/{quote(shortcode)}/"
    return f"{BASE}/api/v1/oembed/?url={quote(post, safe='')}"


def post_url(shortcode: str) -> str:
    return f"{BASE}/p/{shortcode}/"


def profile_url(username: str) -> str:
    return f"{BASE}/{username}/"


ROBOTS_TXT = f"{BASE}/robots.txt"

#: What robots.txt says, kept here so the compliance gate can quote it verbatim
#: without a network round-trip. Re-checked 2026-08-11.
ROBOTS_NOTICE = (
    "instagram.com/robots.txt: 'Collection of data on Instagram through automated "
    "means is prohibited unless you have express written permission from Instagram' "
    "and 'User-agent: * / Disallow: /'."
)
