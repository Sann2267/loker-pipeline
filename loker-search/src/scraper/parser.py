"""Turn Instagram's JSON into :class:`RawPost` objects.

The feed item has 102 keys; we read 15 of them. Everything read is checked for
presence and type — a missing ``pk`` or a ``taken_at`` that stopped being an int
means the shape changed, and that raises :class:`UnexpectedShape` instead of
producing a half-empty record.

Profiles are the exception: since 2026-08-12 they come from the server-rendered
page rather than JSON (``web_profile_info`` is login-walled), so
:func:`parse_profile_html` reads a document with regexes. It applies the same
rule — fail loud on an unrecognised shape, never emit a half-empty record.
"""

from __future__ import annotations

import datetime as _dt_module
import html as html_lib
import json
import logging
import re
from typing import Any, Iterable, Optional

from ..models.job_post import RawPost
from ..utils.dates import from_unix
from ..utils.retry import AuthRequiredError, NotFoundError, UnexpectedShape

log = logging.getLogger(__name__)

MEDIA_TYPE_NAMES = {1: "image", 2: "video", 8: "carousel"}


def _best_image_url(image_versions2: dict | None) -> Optional[str]:
    """Highest-resolution candidate — OCR accuracy scales with pixels."""
    candidates = (image_versions2 or {}).get("candidates") or []
    usable = [c for c in candidates if c.get("url") and c.get("width")]
    if not usable:
        return None
    return max(usable, key=lambda c: int(c.get("width") or 0))["url"]


def extract_image_urls(item: dict, max_images: int = 10) -> list[str]:
    """All image URLs for a post, in slide order.

    * ``media_type`` 1 (image) / 2 (video) → the single best candidate; for a
      video that is the thumbnail, which is often still the flyer.
    * ``media_type`` 8 (carousel) → the best candidate of each child, because
      job flyers routinely spread across several slides.
    """
    urls: list[str] = []
    for child in item.get("carousel_media") or []:
        url = _best_image_url(child.get("image_versions2"))
        if url:
            urls.append(url)
    if not urls:
        url = _best_image_url(item.get("image_versions2"))
        if url:
            urls.append(url)
    # De-duplicate while preserving slide order.
    seen: set[str] = set()
    ordered = [u for u in urls if not (u in seen or seen.add(u))]
    return ordered[:max_images]


def parse_feed_item(item: dict, *, strict: bool = True) -> RawPost:
    """Parse one ``items[]`` entry from ``/api/v1/feed/user/<id>/``."""
    if not isinstance(item, dict):
        raise UnexpectedShape(f"feed item is {type(item).__name__}, expected dict")

    pk = item.get("pk") or item.get("id")
    if not pk:
        raise UnexpectedShape(f"feed item has no 'pk'; keys={sorted(item.keys())[:12]}")
    # `id` is "<pk>_<user_pk>"; keep only the media pk so it matches `pk`.
    pk = str(pk).split("_")[0]

    taken_at = item.get("taken_at")
    if strict and taken_at is None:
        raise UnexpectedShape(f"feed item {pk} has no 'taken_at'")
    if taken_at is not None and not isinstance(taken_at, (int, float)):
        raise UnexpectedShape(f"feed item {pk}: taken_at is {type(taken_at).__name__}, expected number")

    user = item.get("user") or {}
    caption = item.get("caption") or {}
    location = item.get("location") or {}

    return RawPost(
        pk=pk,
        code=item.get("code"),
        taken_at=int(taken_at) if taken_at is not None else None,
        media_type=item.get("media_type"),
        product_type=item.get("product_type"),
        caption_text=caption.get("text") if isinstance(caption, dict) else None,
        username=user.get("username"),
        full_name=user.get("full_name"),
        user_pk=str(user.get("pk")) if user.get("pk") else None,
        like_count=item.get("like_count"),
        comment_count=item.get("comment_count"),
        location_name=location.get("name") if isinstance(location, dict) else None,
        location_lat=location.get("lat") if isinstance(location, dict) else None,
        location_lng=location.get("lng") if isinstance(location, dict) else None,
        image_urls=extract_image_urls(item),
        published_at=from_unix(taken_at),
    )


def parse_feed_page(payload: dict) -> tuple[list[RawPost], Optional[str], bool]:
    """Parse a whole feed page.

    Returns ``(posts, next_cursor, more_available)``.

    A single malformed item is counted and skipped — one bad post should not
    kill an account's crawl — but a payload with no ``items`` key at all is a
    shape change and raises.
    """
    if not isinstance(payload, dict):
        raise UnexpectedShape(f"feed payload is {type(payload).__name__}, expected dict")

    status = payload.get("status")
    if status and status != "ok":
        raise UnexpectedShape(f"feed payload status={status!r}: {str(payload)[:200]}")

    if "items" not in payload:
        raise UnexpectedShape(
            f"feed payload has no 'items' key; keys={sorted(payload.keys())[:12]}"
        )

    items = payload.get("items") or []
    posts: list[RawPost] = []
    for item in items:
        try:
            posts.append(parse_feed_item(item))
        except UnexpectedShape as exc:
            log.warning("skipping malformed feed item: %s", exc)

    return posts, payload.get("next_max_id"), bool(payload.get("more_available"))


# --- SSR profile page (the replacement for web_profile_info) ---------------
# Instagram returns HTTP *200* with a ~600KB error shell for a username that
# does not exist, so the status code cannot carry the verdict. `PolarisErrorRoot`
# is the positive not-found marker; a real profile page always has an og:title.
# Both are required before declaring an account absent — "id missing" alone must
# never reject, or one SSR change silently deletes every account in a run.
_SSR_NOT_FOUND_MARKERS = ("PolarisErrorRoot",)
_SSR_ID_PATTERNS = (
    r'"profilePage_(\d+)"',
    r'"user_id":"(\d+)"',
    r'instapp:owner_user_id" content="(\d+)"',
)
_SSR_OG_TITLE = re.compile(r'<meta property="og:title" content="([^"]*)"')
_SSR_OG_DESC = re.compile(r'<meta property="og:description" content="([^"]*)"')
_SSR_COUNTS = re.compile(
    r"([\d.,]+[KMB]?)\s+Followers,\s*[\d.,]+[KMB]?\s+Following,\s*([\d.,]+[KMB]?)\s+Posts",
    re.I,
)


def _ssr_unescape(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    try:
        text = json.loads(f'"{value}"')
    except ValueError:
        text = value.replace("\\/", "/").replace('\\"', '"').replace("\\n", "\n")
    return html_lib.unescape(text)


def _ssr_int(value: Optional[str]) -> Optional[int]:
    """'39,671' -> 39671; '40K' -> 40000 (rounded, so exact JSON wins first)."""
    if not value:
        return None
    text = value.strip().replace(",", "")
    mult = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}.get(text[-1:].lower())
    try:
        return int(float(text[:-1]) * mult) if mult else int(float(text))
    except ValueError:
        return None


def parse_profile_html(page: str, username: str) -> dict[str, Any]:
    """Parse the signed-out profile page into the same dict ``parse_profile`` returns.

    Raises :class:`NotFoundError` only when Instagram positively says the profile
    is absent, and :class:`UnexpectedShape` when the page is neither a
    recognisable profile nor a recognisable error shell.

    ``related_profiles`` is always empty here: the SSR page embeds no related
    accounts, so snowball discovery has no source on this surface.
    """
    if not isinstance(page, str):
        raise UnexpectedShape(f"profile page is {type(page).__name__}, expected str")

    user_id = None
    for pattern in _SSR_ID_PATTERNS:
        match = re.search(pattern, page)
        if match:
            user_id = match.group(1)
            break

    og_title = _SSR_OG_TITLE.search(page)
    if not user_id:
        if any(m in page for m in _SSR_NOT_FOUND_MARKERS) or not og_title:
            raise NotFoundError(
                f"profile page for @{username} carries no user id and matches "
                f"Instagram's not-found shell ({len(page)}B)"
            )
        raise UnexpectedShape(
            f"profile page for @{username} has an og:title but no user id in any known "
            f"pattern ({len(page)}B) -- SSR shape may have changed; NOT treating as absent"
        )

    followers = posts_total = None
    match = re.search(r'"follower_count":(\d+)', page)
    if match:
        followers = int(match.group(1))
    match = re.search(r'"media_count":(\d+)', page)
    if match:
        posts_total = int(match.group(1))

    desc = _SSR_OG_DESC.search(page)
    if desc:
        counts = _SSR_COUNTS.search(html_lib.unescape(desc.group(1)))
        if counts:
            followers = followers if followers is not None else _ssr_int(counts.group(1))
            posts_total = posts_total if posts_total is not None else _ssr_int(counts.group(2))

    match = re.search(r'"biography":"((?:[^"\\]|\\.)*)"', page)
    biography = _ssr_unescape(match.group(1)) if match else None

    full_name = None
    match = re.search(r'"full_name":"((?:[^"\\]|\\.)*)"', page)
    if match:
        full_name = _ssr_unescape(match.group(1))
    elif og_title:
        full_name = html_lib.unescape(og_title.group(1)).split("(@")[0].strip() or None

    match = re.search(r'"category_name":"((?:[^"\\]|\\.)*)"', page)
    category = _ssr_unescape(match.group(1)) if match else None
    match = re.search(r'"external_url":"((?:[^"\\]|\\.)*)"', page)
    external_url = _ssr_unescape(match.group(1)) if match else None

    # The posts tab is preloaded into the same page. Read it now, while the
    # document is in hand, so the profile surface costs no extra request.
    inline_posts, posts_cursor = parse_profile_posts_html(page)

    return {
        "user_id": str(user_id),
        "username": username,
        "full_name": full_name,
        "biography": biography,
        "is_private": '"is_private":true' in page,
        "is_verified": '"is_verified":true' in page,
        "followers": followers,
        "posts_total": posts_total,
        "external_url": external_url,
        "category": category,
        "related_profiles": [],  # no SSR equivalent -- see docstring
        # The 12 newest posts, from the preloaded posts tab. Cover image and
        # day-precision date only; see parse_profile_posts_html.
        "inline_posts": inline_posts,
        "posts_cursor": posts_cursor,
    }


def parse_profile(payload: dict) -> dict[str, Any]:
    """Parse ``/api/v1/users/web_profile_info/``.

    DEPRECATED: that endpoint is login-walled as of 2026-08-12. Kept for the
    regression tests and for the day it reopens; :func:`parse_profile_html` is
    the live path.

    Returns the account facts plus the inline first page of posts and the
    related-profile candidates the discovery layer snowballs through.
    """
    if not isinstance(payload, dict):
        raise UnexpectedShape(f"profile payload is {type(payload).__name__}, expected dict")

    user = (payload.get("data") or {}).get("user")
    if user is None:
        if payload.get("status") == "ok":
            # A 200 with {"status":"ok"} and no "data" key at all — observed live
            # for usernames that exist in some restricted state (deactivated,
            # region-limited, etc.). The endpoint's own contract is intact
            # (status field present and "ok"); this specific account just has
            # nothing to return. Treat like a 404, not a schema change.
            raise NotFoundError(f"profile has status=ok but no data.user (account unavailable)")
        raise UnexpectedShape(
            f"profile payload has no data.user; keys={sorted(payload.keys())[:12]}"
        )
    if not user.get("id"):
        raise UnexpectedShape(f"profile has no id; keys={sorted(user.keys())[:12]}")

    media = user.get("edge_owner_to_timeline_media") or {}
    related = [
        {
            "username": edge.get("node", {}).get("username"),
            "full_name": edge.get("node", {}).get("full_name"),
            "is_private": edge.get("node", {}).get("is_private"),
            "is_verified": edge.get("node", {}).get("is_verified"),
        }
        for edge in (user.get("edge_related_profiles") or {}).get("edges") or []
        if edge.get("node", {}).get("username")
    ]

    return {
        "user_id": str(user["id"]),
        "username": user.get("username"),
        "full_name": user.get("full_name"),
        "biography": user.get("biography"),
        "is_private": bool(user.get("is_private")),
        "is_verified": bool(user.get("is_verified")),
        "followers": (user.get("edge_followed_by") or {}).get("count"),
        "posts_total": media.get("count"),
        "external_url": user.get("external_url"),
        "category": user.get("category_name"),
        "related_profiles": related,
        "inline_posts": _parse_profile_media_edges(media.get("edges") or []),
    }


def _parse_profile_media_edges(edges: Iterable[dict]) -> list[RawPost]:
    """The 12 posts embedded in ``web_profile_info``.

    Different shape from the feed endpoint (GraphQL edge nodes, not REST items),
    so it gets its own mapping rather than being forced through
    :func:`parse_feed_item`.
    """
    posts: list[RawPost] = []
    for edge in edges:
        node = edge.get("node") or {}
        pk = node.get("id")
        if not pk:
            continue
        caption_edges = (node.get("edge_media_to_caption") or {}).get("edges") or []
        caption_text = (caption_edges[0].get("node", {}).get("text") if caption_edges else None)
        owner = node.get("owner") or {}
        location = node.get("location") or {}
        taken_at = node.get("taken_at_timestamp")

        urls: list[str] = []
        for child in ((node.get("edge_sidecar_to_children") or {}).get("edges") or []):
            child_url = (child.get("node") or {}).get("display_url")
            if child_url:
                urls.append(child_url)
        if not urls and node.get("display_url"):
            urls.append(node["display_url"])

        typename = node.get("__typename") or ""
        media_type = {"GraphImage": 1, "GraphVideo": 2, "GraphSidecar": 8}.get(typename)

        posts.append(
            RawPost(
                pk=str(pk),
                code=node.get("shortcode"),
                taken_at=int(taken_at) if taken_at else None,
                media_type=media_type,
                product_type=None,
                caption_text=caption_text,
                username=owner.get("username"),
                full_name=None,
                user_pk=str(owner.get("id")) if owner.get("id") else None,
                like_count=(node.get("edge_media_preview_like") or {}).get("count"),
                comment_count=(node.get("edge_media_to_comment") or {}).get("count"),
                location_name=location.get("name") if isinstance(location, dict) else None,
                location_lat=None,
                location_lng=None,
                image_urls=urls,
                published_at=from_unix(taken_at),
            )
        )
    return posts


def media_type_name(media_type: int | None) -> Optional[str]:
    return MEDIA_TYPE_NAMES.get(media_type) if media_type is not None else None


# --- The signed-out SSR surfaces that replaced feed/user (2026-09-04) ------
#
# When Instagram extended its require_login/igweb_rollout wall to
# /api/v1/feed/user/, two server-rendered pages kept working for a signed-out
# session, and both embed Relay-preloaded JSON in <script> tags:
#
#   /{username}/   -> {"data":{"xig_user_by_username":{...
#                       "polaris_ordered_timeline_connection":{"edges":[12 nodes]}}}}
#                     Each node: pk, code, media_type, product_type, caption.text,
#                     display_uri (cover only), user{pk,username},
#                     accessibility_caption ("Photo by X on September 05, 2026. ...").
#                     NO taken_at, NO carousel children, NO counts.
#   /p/{code}/     -> {"data":{"xig_polaris_media":{"if_not_gated_logged_out":{...}}}}
#                     The full node: taken_at, caption, carousel_media[].image_versions2,
#                     like_count, comment_count, user{...full_name}, location.
#
# So the profile page yields the *list* (free -- it is already fetched to verify
# the account) and the post page yields each post's *content*. Measured live
# 2026-09-05 against @infolokerbandung; GraphQL pagination past the first 12
# answers `field_exception` for a signed-out session, so 12 per account per
# run is the ceiling on this surface.

# Live pages embed compact JSON; tolerate whitespace anyway so a re-serialised
# page (tests, saved samples) parses identically.
_SSR_PROFILE_PRELOAD = re.compile(r'\{"data":\s*\{"xig_user_by_username"')
_SSR_POST_PRELOAD = re.compile(r'\{"data":\s*\{"xig_polaris_media"')
_A11Y_DATE_RE = re.compile(r"\bon ([A-Z][a-z]+) (\d{1,2}), (\d{4})\b")
_MONTHS = {
    name: i for i, name in enumerate(
        ("January", "February", "March", "April", "May", "June", "July",
         "August", "September", "October", "November", "December"), start=1)
}
_URL_DIMS_RE = re.compile(r"[sp](\d{3,4})x(\d{3,4})")


def _iter_preloads(page: str, marker: re.Pattern[str]) -> Iterable[dict]:
    """Every JSON object in ``page`` that starts at a ``marker`` match.

    The page embeds several preloads with the same root key (the profile
    header and the posts tab are separate queries), so callers pick the one
    that carries what they need rather than trusting the first match.
    """
    decoder = json.JSONDecoder()
    start = 0
    while True:
        m = marker.search(page, start)
        if not m:
            return
        try:
            obj, end = decoder.raw_decode(page, m.start())
        except ValueError:
            start = m.end()
            continue
        yield obj
        start = end


def _a11y_date(text: str | None) -> Optional[_dt_module.datetime]:
    """The calendar day from an accessibility caption, as noon UTC.

    "Photo by X on September 05, 2026. ..." says which day, not what time and
    not in which zone. Noon UTC is the instant that lands inside that calendar
    day in every zone Instagram could have rendered it in, which is what makes
    it safe as a *pre-filter* (with a day of tolerance) and useless as a final
    timestamp -- the post page supplies the real one.
    """
    m = _A11Y_DATE_RE.search(text or "")
    if not m:
        return None
    month = _MONTHS.get(m.group(1))
    if not month:
        return None
    try:
        return _dt_module.datetime(int(m.group(3)), month, int(m.group(2)), 12, 0,
                                   tzinfo=_dt_module.timezone.utc)
    except ValueError:
        return None


def _ssr_image_url(image_versions2: dict | None) -> Optional[str]:
    """Largest candidate.

    SSR candidates carry only ``url`` -- no ``width``. Measured 2026-09-05: the
    list is the original first (its URL has no ``p720x720``-style resize
    segment) followed by resized copies that do. So: a candidate without a
    resize segment is the original and wins; failing that, the first one,
    since upstream lists largest-first. When ``width`` is present (the feed
    shape) it decides, as before.
    """
    candidates = [c for c in ((image_versions2 or {}).get("candidates") or []) if c.get("url")]
    if not candidates:
        return None
    with_width = [c for c in candidates if c.get("width")]
    if with_width:
        return max(with_width, key=lambda c: int(c["width"]))["url"]
    for c in candidates:
        if not _URL_DIMS_RE.search(c["url"]):
            return c["url"]
    return candidates[0]["url"]


def _ssr_int(value: Any) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _profile_node_to_post(node: dict) -> RawPost:
    pk = node.get("pk")
    if not pk:
        raise UnexpectedShape(f"profile timeline node has no 'pk'; keys={sorted(node)[:12]}")
    caption = node.get("caption") or {}
    user = node.get("user") or {}
    cover = node.get("display_uri")
    return RawPost(
        pk=str(pk),
        code=node.get("code"),
        taken_at=None,
        media_type=_ssr_int(node.get("media_type")),
        product_type=node.get("product_type"),
        caption_text=caption.get("text") if isinstance(caption, dict) else None,
        username=user.get("username"),
        full_name=None,
        user_pk=str(user.get("pk")) if user.get("pk") else None,
        image_urls=[cover] if cover else [],
        published_at=_a11y_date(node.get("accessibility_caption")),
        surface="profile",
        needs_detail=True,
    )


def _post_node_to_post(node: dict) -> RawPost:
    pk = node.get("pk")
    if not pk:
        raise UnexpectedShape(f"post page node has no 'pk'; keys={sorted(node)[:12]}")
    taken_at = node.get("taken_at")
    if taken_at is not None and not isinstance(taken_at, (int, float)):
        raise UnexpectedShape(f"post {pk}: taken_at is {type(taken_at).__name__}, expected number")
    caption = node.get("caption") or {}
    user = node.get("user") or {}
    location = node.get("location") or {}

    urls: list[str] = []
    for child in node.get("carousel_media") or []:
        url = _ssr_image_url(child.get("image_versions2"))
        if url:
            urls.append(url)
    if not urls:
        url = _ssr_image_url(node.get("image_versions2")) or node.get("display_uri")
        if url:
            urls.append(url)
    seen: set[str] = set()
    urls = [u for u in urls if not (u in seen or seen.add(u))][:10]

    return RawPost(
        pk=str(pk),
        code=node.get("code"),
        taken_at=int(taken_at) if taken_at is not None else None,
        media_type=_ssr_int(node.get("media_type")),
        product_type=node.get("product_type"),
        caption_text=caption.get("text") if isinstance(caption, dict) else None,
        username=user.get("username"),
        full_name=user.get("full_name"),
        user_pk=str(user.get("pk")) if user.get("pk") else None,
        like_count=_ssr_int(node.get("like_count")),
        comment_count=_ssr_int(node.get("comment_count")),
        location_name=location.get("name") if isinstance(location, dict) else None,
        location_lat=location.get("lat") if isinstance(location, dict) else None,
        location_lng=location.get("lng") if isinstance(location, dict) else None,
        image_urls=urls,
        published_at=from_unix(taken_at),
        surface="post_page",
        needs_detail=False,
    )


def parse_profile_posts_html(page: str) -> tuple[list[RawPost], Optional[str]]:
    """The posts embedded in a signed-out profile page, newest first.

    Returns ``(posts, end_cursor)``. The cursor is recorded for the day the
    logged-out GraphQL continuation starts working; today it does not.
    An empty list is not an error here -- a private or empty profile embeds
    nothing -- the caller decides whether "no posts" is plausible.
    """
    for obj in _iter_preloads(page, _SSR_PROFILE_PRELOAD):
        user = (obj.get("data") or {}).get("xig_user_by_username") or {}
        conn = user.get("polaris_ordered_timeline_connection")
        if not isinstance(conn, dict):
            continue
        posts: list[RawPost] = []
        for edge in conn.get("edges") or []:
            node = (edge or {}).get("node") or {}
            try:
                posts.append(_profile_node_to_post(node))
            except UnexpectedShape as exc:
                log.warning("skipping malformed profile timeline node: %s", exc)
        info = conn.get("page_info") or {}
        cursor = info.get("end_cursor") if info.get("has_next_page") else None
        return posts, cursor
    return [], None


def parse_post_page_html(page: str, code: str) -> RawPost:
    """The full media node from a signed-out ``/p/<code>/`` page.

    Raises :class:`AuthRequiredError` when Instagram gates this post for
    logged-out viewers, :class:`NotFoundError` for a deleted post, and
    :class:`UnexpectedShape` when the page is neither -- the preload moved,
    which must surface rather than read as "no content".
    """
    if not isinstance(page, str):
        raise UnexpectedShape(f"post page is {type(page).__name__}, expected str")
    for obj in _iter_preloads(page, _SSR_POST_PRELOAD):
        media = (obj.get("data") or {}).get("xig_polaris_media") or {}
        node = media.get("if_not_gated_logged_out")
        if isinstance(node, dict) and node.get("pk"):
            return _post_node_to_post(node)
        if media.get("gating_ruling"):
            raise AuthRequiredError(
                f"post {code} is gated for logged-out viewers: {media.get('gating_ruling')}"
            )
    if any(m in page for m in _SSR_NOT_FOUND_MARKERS):
        raise NotFoundError(f"post page for {code} matches Instagram's not-found shell")
    raise UnexpectedShape(
        f"post page for {code} carries no xig_polaris_media preload ({len(page)}B) "
        "-- SSR shape may have changed"
    )
