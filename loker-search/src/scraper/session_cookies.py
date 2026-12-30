"""Load a browser-exported Instagram session for ``auth.mode: cookie``.

The operator logs in to a dedicated account in an ordinary browser, exports
its cookies, and points ``auth.cookie_file`` at the export. Nothing here
logs in, refreshes, or rotates anything: when Instagram stops accepting the
session the run ends (see :class:`~src.utils.retry.SessionRevoked`) and the
operator exports a fresh one.

Accepted formats:

* a JSON array of ``{"name": ..., "value": ...}`` objects (Cookie-Editor,
  EditThisCookie, Chrome DevTools "copy as JSON")
* a JSON object ``{"sessionid": "...", "csrftoken": "..."}``
* Netscape ``cookies.txt`` (seven tab-separated columns)
"""

from __future__ import annotations

import json
from pathlib import Path

#: Without this one nothing is authenticated.
REQUIRED = ("sessionid",)
#: Useful but optional: csrftoken goes out as X-CSRFToken, ds_user_id is the
#: account id, the rest make the session look like the browser that made it.
KNOWN = ("sessionid", "csrftoken", "ds_user_id", "mid", "ig_did", "datr", "rur")


class CookieFileError(ValueError):
    pass


def parse_cookie_text(text: str) -> dict[str, str]:
    stripped = text.lstrip()
    if stripped.startswith("[") or stripped.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise CookieFileError(f"cookie file is not valid JSON: {exc}") from exc
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if v is not None}
        out: dict[str, str] = {}
        for item in data:
            if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                out[str(item["name"])] = str(item["value"])
        return out
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            out[parts[5]] = parts[6]
    return out


def load_cookie_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise CookieFileError(f"auth.cookie_file not found: {path}")
    cookies = parse_cookie_text(path.read_text(encoding="utf-8"))
    missing = [name for name in REQUIRED if not cookies.get(name)]
    if missing:
        raise CookieFileError(f"cookie file {path.name} has no {', '.join(missing)}; export it from a logged-in browser")
    return cookies


def mask(value: str) -> str:
    """Enough to recognise a value in a log, never enough to reuse it."""
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:3]}…{value[-3:]} ({len(value)} chars)"


def describe(cookies: dict[str, str]) -> str:
    known = [k for k in KNOWN if k in cookies]
    other = len(cookies) - len(known)
    return f"{len(cookies)} cookies ({', '.join(known)}{f', +{other} other' if other else ''}); sessionid {mask(cookies.get('sessionid', ''))}"
