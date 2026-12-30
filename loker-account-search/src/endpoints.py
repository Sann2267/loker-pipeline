"""Every Instagram URL this project touches, isolated in one place (these
rotate/break independently of everything else -- .ai/CLAUDE.md core principle
#4). Anonymous, public surfaces only -- see README.md 'Legal & compliance'.

Surface status, re-measured live 2026-08-12 (see README 'Endpoint status'):

  GET /{username}/                    200  <- profile facts (PRIMARY)
  GET /api/v1/feed/user/{id}/         200  <- posts (PRIMARY)
  GET /api/v1/users/{id}/info/        200  <- id/username echo, thin
  GET /api/v1/users/web_profile_info/ 401  <- LOGIN-WALLED, do not use

``web_profile_info`` was the original primary surface. On 2026-08-12 it answers
401 ``{"require_login":true,"igweb_rollout":true}`` to every anonymous client --
verified fingerprint-independent across 9 TLS profiles and unchanged after a
157-minute idle window, so it is a rollout, not a rate limit. It is kept here
only so the fetcher can recognise and report it; nothing calls it.
"""
from __future__ import annotations

BASE = "https://www.instagram.com"
APP_ID = "936619743392459"  # public web app id, sent by any signed-out browser
ASBD_ID = "129477"


def web_profile_info(username: str) -> str:
    """DEPRECATED -- login-walled since 2026-08-12. See module docstring."""
    return f"{BASE}/api/v1/users/web_profile_info/?username={username}"


def profile_url(username: str) -> str:
    return f"{BASE}/{username}/"


def user_info(user_id: str) -> str:
    """Thin but live JSON: confirms a numeric id still resolves."""
    return f"{BASE}/api/v1/users/{user_id}/info/"


def user_feed(user_id: str, count: int = 12, max_id: str | None = None) -> str:
    """Reverse-chronological post feed. Server caps ``count`` at 12."""
    url = f"{BASE}/api/v1/feed/user/{user_id}/?count={count}"
    return f"{url}&max_id={max_id}" if max_id else url


def browser_headers(referer: str | None = None) -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9,id;q=0.8",
        "Referer": referer or (BASE + "/"),
    }


def html_headers(referer: str | None = None) -> dict[str, str]:
    """Headers for the server-rendered profile page (an HTML document, not JSON)."""
    headers = browser_headers(referer)
    headers["Accept"] = (
        "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
        "image/webp,*/*;q=0.8"
    )
    return headers


def api_headers(username: str | None = None) -> dict[str, str]:
    headers = browser_headers(referer=profile_url(username) if username else None)
    headers.update(
        {
            "X-IG-App-ID": APP_ID,
            "X-ASBD-ID": ASBD_ID,
            "X-Requested-With": "XMLHttpRequest",
        }
    )
    return headers
