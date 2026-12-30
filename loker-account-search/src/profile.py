"""Turn Instagram's public surfaces into :class:`ProfileFacts`.

Two parsers live here because the primary surface changed on 2026-08-12:

* :func:`parse_profile_html` -- the server-rendered profile page, ``GET
  /{username}/``. This is the PRIMARY path now.
* :func:`parse_profile` -- the original ``web_profile_info`` JSON. Kept for the
  regression tests and for the day Instagram reopens it, but nothing calls it:
  the endpoint answers 401 ``require_login`` to every anonymous client.

The SSR page carries everything the scoring stage needs except the post list
(fetched separately from ``feed/user``) and ``edge_related_profiles``, which has
no SSR equivalent -- see :func:`parse_profile_html` for what that costs.
"""
from __future__ import annotations

import html as _html
import json
import re
from typing import Any

from .fetcher import NotFoundError
from .models import InlinePost, ProfileFacts


class UnexpectedShape(Exception):
    """Upstream JSON no longer matches what this parser expects."""


# --- SSR profile page ------------------------------------------------------
# Instagram serves a ~600KB error shell (HTTP *200*, not 404) for a username
# that does not exist. `PolarisErrorRoot` is the positive marker for it, and a
# real profile page always carries an og:title. Both are checked before any
# does_not_exist verdict: "id missing" ALONE must never reject, or a future
# shape change silently wipes out every real account in one run.
_NOT_FOUND_MARKERS = ("PolarisErrorRoot",)
_ID_PATTERNS = (
    r'"profilePage_(\d+)"',
    r'"user_id":"(\d+)"',
    r'instapp:owner_user_id" content="(\d+)"',
)
_OG_TITLE = re.compile(r'<meta property="og:title" content="([^"]*)"')
_OG_DESC = re.compile(r'<meta property="og:description" content="([^"]*)"')
# "40K Followers, 0 Following, 3,392 Posts - See Instagram photos and videos from X"
_OG_COUNTS = re.compile(
    r"([\d.,]+[KMB]?)\s+Followers,\s*[\d.,]+[KMB]?\s+Following,\s*([\d.,]+[KMB]?)\s+Posts",
    re.I,
)


def _unesc(value: str | None) -> str | None:
    """Undo HTML entities and the JSON string escaping used inside the page."""
    if value is None:
        return None
    try:
        text = json.loads(f'"{value}"')
    except ValueError:
        text = value.replace("\\/", "/").replace('\\"', '"').replace("\\n", "\n")
    return _html.unescape(text)


def _human_int(value: str | None) -> int | None:
    """'39,671' -> 39671; '40K' -> 40000. Returns None when unparseable.

    The K/M forms come from og:description and are ROUNDED by Instagram, so an
    exact ``follower_count`` from the embedded JSON is always preferred.
    """
    if not value:
        return None
    text = value.strip().replace(",", "")
    mult = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}.get(text[-1:].lower())
    try:
        return int(float(text[:-1]) * mult) if mult else int(float(text))
    except ValueError:
        return None


def parse_profile_html(page: str, username: str) -> ProfileFacts:
    """Parse the signed-out profile page into the same facts the API gave us.

    Raises :class:`NotFoundError` when Instagram positively says the profile is
    absent, and :class:`UnexpectedShape` when the page is neither a recognisable
    profile nor a recognisable error shell -- the loud failure is deliberate,
    because the quiet alternative is mass false rejection.

    Note ``related_profiles`` is always empty: the SSR page embeds no related
    accounts (measured -- the only username in the document is the profile's
    own), so snowball discovery cannot run off this surface.
    """
    if not isinstance(page, str):
        raise UnexpectedShape(f"profile page is {type(page).__name__}, expected str")

    user_id = None
    for pattern in _ID_PATTERNS:
        match = re.search(pattern, page)
        if match:
            user_id = match.group(1)
            break

    og_title = _OG_TITLE.search(page)
    if not user_id:
        if any(marker in page for marker in _NOT_FOUND_MARKERS) or not og_title:
            raise NotFoundError(
                f"profile page for @{username} carries no user id and matches "
                f"Instagram's not-found shell ({len(page)}B)"
            )
        raise UnexpectedShape(
            f"profile page for @{username} has an og:title but no user id in any known "
            f"pattern ({len(page)}B) -- SSR shape may have changed; NOT treating as absent"
        )

    # Prefer the exact embedded values; fall back to the rounded og: numbers.
    followers = None
    match = re.search(r'"follower_count":(\d+)', page)
    if match:
        followers = int(match.group(1))
    posts_total = None
    match = re.search(r'"media_count":(\d+)', page)
    if match:
        posts_total = int(match.group(1))

    desc = _OG_DESC.search(page)
    if desc:
        counts = _OG_COUNTS.search(_html.unescape(desc.group(1)))
        if counts:
            followers = followers if followers is not None else _human_int(counts.group(1))
            posts_total = posts_total if posts_total is not None else _human_int(counts.group(2))

    match = re.search(r'"biography":"((?:[^"\\]|\\.)*)"', page)
    biography = _unesc(match.group(1)) if match else None

    full_name = None
    match = re.search(r'"full_name":"((?:[^"\\]|\\.)*)"', page)
    if match:
        full_name = _unesc(match.group(1))
    elif og_title:
        # "Display Name (@handle) • Instagram photos and videos"
        full_name = _html.unescape(og_title.group(1)).split("(@")[0].strip() or None

    match = re.search(r'"category_name":"((?:[^"\\]|\\.)*)"', page)
    ig_category = _unesc(match.group(1)) if match else None
    match = re.search(r'"external_url":"((?:[^"\\]|\\.)*)"', page)
    external_url = _unesc(match.group(1)) if match else None

    return ProfileFacts(
        user_id=str(user_id),
        username=username,
        full_name=full_name,
        biography=biography,
        is_private='"is_private":true' in page,
        is_verified='"is_verified":true' in page,
        followers=followers,
        posts_total=posts_total,
        ig_category=ig_category,
        external_url=external_url,
        related_profiles=[],  # no SSR equivalent -- see docstring
        inline_posts=[],      # filled from feed/user by the caller
    )


def parse_feed_items(payload: dict[str, Any]) -> list[InlinePost]:
    """Turn ``/api/v1/feed/user/{id}/`` into the inline posts scoring expects.

    This is the surface that replaced ``web_profile_info``'s 12 embedded posts.
    It is strictly better: full captions, and pagination if ever needed.
    """
    if not isinstance(payload, dict):
        raise UnexpectedShape(f"feed payload is {type(payload).__name__}, expected dict")
    if "items" not in payload:
        if payload.get("status") == "ok":
            return []  # private or genuinely empty account -- not a shape change
        raise UnexpectedShape(f"feed payload has no items; keys={sorted(payload.keys())[:12]}")

    posts: list[InlinePost] = []
    for item in payload.get("items") or []:
        pk = item.get("pk") or item.get("id")
        if not pk:
            continue
        caption = (item.get("caption") or {}).get("text")
        posts.append(
            InlinePost(
                pk=str(pk),
                code=item.get("code"),
                taken_at=item.get("taken_at"),
                caption=caption,
                hashtags=[h.lower() for h in re.findall(r"#(\w+)", caption or "")],
            )
        )
    return posts


def parse_profile(payload: dict[str, Any]) -> ProfileFacts:
    if not isinstance(payload, dict):
        raise UnexpectedShape(f"profile payload is {type(payload).__name__}, expected dict")

    user = (payload.get("data") or {}).get("user")
    if user is None:
        if payload.get("status") == "ok":
            # 200 + {"status":"ok"} with no data.user: account exists in some
            # restricted/unavailable state. Treated like a 404 (per-input
            # failure), not a schema change -- see sibling RECON.md §6.
            raise NotFoundError("profile has status=ok but no data.user (account unavailable)")
        raise UnexpectedShape(f"profile payload has no data.user; keys={sorted(payload.keys())[:12]}")
    if not user.get("id"):
        raise UnexpectedShape(f"profile has no id; keys={sorted(user.keys())[:12]}")

    media = user.get("edge_owner_to_timeline_media") or {}
    related = [
        {
            "username": edge.get("node", {}).get("username"),
            "full_name": edge.get("node", {}).get("full_name"),
            "is_private": edge.get("node", {}).get("is_private"),
        }
        for edge in (user.get("edge_related_profiles") or {}).get("edges") or []
        if edge.get("node", {}).get("username")
    ]

    inline_posts: list[InlinePost] = []
    for edge in media.get("edges") or []:
        node = edge.get("node") or {}
        pk = node.get("id")
        if not pk:
            continue
        caption_edges = (node.get("edge_media_to_caption") or {}).get("edges") or []
        caption = caption_edges[0].get("node", {}).get("text") if caption_edges else None
        hashtags = [h.lower() for h in re.findall(r"#(\w+)", caption or "")]
        inline_posts.append(
            InlinePost(
                pk=str(pk),
                code=node.get("shortcode"),
                taken_at=node.get("taken_at_timestamp"),
                caption=caption,
                hashtags=hashtags,
            )
        )

    return ProfileFacts(
        user_id=str(user["id"]),
        username=user.get("username") or "",
        full_name=user.get("full_name"),
        biography=user.get("biography"),
        is_private=bool(user.get("is_private")),
        is_verified=bool(user.get("is_verified")),
        followers=(user.get("edge_followed_by") or {}).get("count"),
        posts_total=media.get("count"),
        ig_category=user.get("category_name"),
        external_url=user.get("external_url"),
        related_profiles=related,
        inline_posts=inline_posts,
    )
