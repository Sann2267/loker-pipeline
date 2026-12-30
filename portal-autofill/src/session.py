"""Logged-in session against portal.example/marketer.

The login form is a plain HTML POST with three fields -- ``email``,
``password`` and ``csrf_token`` -- posting to itself at
``/marketer/login``. The CSRF token is a 64-hex-character value minted per
session and embedded in the login page, so the only workable order is:

1. GET the login page, keeping cookies,
2. scrape ``csrf_token`` out of it,
3. POST all three fields back on the *same* cookie jar.

Skipping step 1 cannot work: without the cookie the token is not valid, and
without the token the POST is rejected.

Credentials are read from the environment (see ``.env.example``) and are
never logged, never written to ``out/``, and never passed on a command line.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

BASE = "https://portal.example"
LOGIN_URL = f"{BASE}/marketer/login"
JOB_CREATE_URL = f"{BASE}/marketer/job-create"

#: Chrome build to impersonate. The sibling loker-search project pins a
#: matching TLS fingerprint and User-Agent together, because a mismatched pair
#: is itself a bot signal.
IMPERSONATE = "chrome124"

_CSRF_RE = re.compile(
    r"""name=["']csrf_token["']\s+value=["']([0-9a-fA-F]{32,128})["']"""
)
_CSRF_RE_ALT = re.compile(
    r"""value=["']([0-9a-fA-F]{32,128})["']\s+name=["']csrf_token["']"""
)


class LoginFailed(RuntimeError):
    """Raised when the site did not accept the credentials."""


def load_credentials(env_path: Path | None = None) -> tuple[str, str]:
    """``(email, password)`` from the environment, falling back to ``.env``.

    A real environment variable wins, so CI or a shell export can override the
    file without editing it.
    """
    email = os.environ.get("PORTAL_EMAIL")
    password = os.environ.get("PORTAL_PASSWORD")

    if not (email and password):
        path = env_path or Path(__file__).resolve().parents[1] / ".env"
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key, value = key.strip(), value.strip()
                if key == "PORTAL_EMAIL" and not email:
                    email = value
                elif key == "PORTAL_PASSWORD" and not password:
                    password = value

    if not (email and password):
        raise LoginFailed(
            "No credentials. Copy .env.example to .env and fill it in, or export "
            "PORTAL_EMAIL and PORTAL_PASSWORD."
        )
    return email, password


def extract_csrf(html: str) -> Optional[str]:
    """The per-session token from a rendered form page."""
    for pattern in (_CSRF_RE, _CSRF_RE_ALT):
        match = pattern.search(html)
        if match:
            return match.group(1)
    return None


def _new_session() -> Any:
    from curl_cffi import requests

    session = requests.Session(impersonate=IMPERSONATE)
    session.headers.update({
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "id-ID,id;q=0.9,en;q=0.8",
    })
    return session


def login(timeout: float = 30.0, env_path: Path | None = None) -> Any:
    """Return a session that is logged in, or raise :class:`LoginFailed`."""
    email, password = load_credentials(env_path)
    session = _new_session()

    page = session.get(LOGIN_URL, timeout=timeout)
    if page.status_code != 200:
        raise LoginFailed(f"login page returned HTTP {page.status_code}")

    token = extract_csrf(page.text)
    if not token:
        raise LoginFailed(
            "no csrf_token in the login page -- the form markup has changed; "
            "re-run the form recon before trusting anything else here"
        )

    response = session.post(
        LOGIN_URL,
        data={"email": email, "password": password, "csrf_token": token},
        headers={"Referer": LOGIN_URL, "Origin": BASE,
                 "Content-Type": "application/x-www-form-urlencoded"},
        timeout=timeout,
        allow_redirects=True,
    )

    if not is_logged_in(session, timeout=timeout):
        # Deliberately vague: the response body can echo the submitted email.
        raise LoginFailed(
            f"credentials rejected (final status {response.status_code}). "
            "Check PORTAL_EMAIL / PORTAL_PASSWORD."
        )
    log.info("logged in to portal.example as %s", _mask(email))
    return session


def is_logged_in(session: Any, timeout: float = 30.0) -> bool:
    """Anonymous access to job-create redirects to the login page, so being
    served the real form is itself the proof that the session took."""
    probe = session.get(JOB_CREATE_URL, timeout=timeout, allow_redirects=True)
    if probe.status_code != 200:
        return False
    return "/marketer/login" not in str(probe.url)


def _mask(email: str) -> str:
    name, _, domain = email.partition("@")
    keep = name[:2] if len(name) > 2 else name[:1]
    return f"{keep}***@{domain}"
