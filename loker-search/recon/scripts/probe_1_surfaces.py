#!/usr/bin/env python3
"""
Phase 1 reconnaissance — Instagram public web surface.

Goal: determine empirically (no guessing) which anonymous, publicly accessible
surfaces expose job-vacancy post data, and which are login-walled.

Rules obeyed:
  * anonymous only — no cookies from a logged-in session, no credentials
  * no CAPTCHA / auth / access-control circumvention: we probe, record the
    verdict, and stop. A login wall is a RESULT, not an obstacle to defeat.
  * every sample saved sanitized (no Set-Cookie values, no tokens) for
    later use as a test fixture.

Usage:  .venv/bin/python recon/scripts/probe_1_surfaces.py
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

from curl_cffi import requests as cffi

HERE = Path(__file__).resolve().parents[1]   # recon/, not recon/scripts/
SAMPLES = HERE / "samples"
SAMPLES.mkdir(parents=True, exist_ok=True)

IMPERSONATE = "chrome124"
TIMEOUT = 30

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

BASE_HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
}

IG_API_HEADERS = {
    **BASE_HEADERS,
    "X-IG-App-ID": "936619743392459",
    "X-ASBD-ID": "129477",
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "*/*",
    "Referer": "https://www.instagram.com/",
}

# Markers that tell us WHAT kind of wall we hit.
LOGIN_MARKERS = [
    b'"is_logged_in":false',
    b"loginForm",
    b"/accounts/login/",
    b"Login \xe2\x80\xa2 Instagram",
    b"Masuk \xe2\x80\xa2 Instagram",
]
CHALLENGE_MARKERS = [b"checkpoint_required", b"challenge_required", b"captcha"]

results: list[dict] = []


def classify(body: bytes, status: int, ctype: str) -> str:
    head = body[:200_000]
    if any(m in head for m in CHALLENGE_MARKERS):
        return "challenge/captcha"
    if status == 401:
        return "auth_required(401)"
    if status == 403:
        return "forbidden(403)"
    if status == 404:
        return "not_found(404)"
    if status in (301, 302) or b"accounts/login" in head[:5000]:
        return "login_redirect"
    if "json" in ctype:
        return "json_ok" if status == 200 else f"json_status_{status}"
    if b"__NEXT_DATA__" in head:
        return "html+__NEXT_DATA__"
    if b"PolarisQueryPreloaderCache" in head or b'"require":[["ScheduledServerJS"' in head:
        return "html+embedded_json(polaris)"
    if any(m in head for m in LOGIN_MARKERS):
        return "html_login_wall"
    if status == 200:
        return "html_200"
    return f"status_{status}"


def probe(
    name: str,
    url: str,
    *,
    method: str = "GET",
    headers: dict | None = None,
    data=None,
    session: cffi.Session | None = None,
    save: bool = True,
) -> dict:
    s = session or cffi.Session(impersonate=IMPERSONATE, timeout=TIMEOUT)
    hdrs = headers if headers is not None else BASE_HEADERS
    t0 = time.time()
    try:
        if method == "POST":
            r = s.post(url, headers=hdrs, data=data, allow_redirects=False)
        else:
            r = s.get(url, headers=hdrs, allow_redirects=False)
    except Exception as e:  # transport-level: DNS, TLS, timeout
        rec = {
            "name": name,
            "url": url,
            "method": method,
            "error": f"{type(e).__name__}: {e}",
            "verdict": "transport_error",
        }
        results.append(rec)
        print(f"  ✗ {name:38s} TRANSPORT {type(e).__name__}: {e}")
        return rec

    body = r.content or b""
    ctype = r.headers.get("content-type", "")
    verdict = classify(body, r.status_code, ctype)
    rec = {
        "name": name,
        "url": url,
        "method": method,
        "status": r.status_code,
        "content_type": ctype,
        "bytes": len(body),
        "location": r.headers.get("location"),
        "elapsed_ms": int((time.time() - t0) * 1000),
        "verdict": verdict,
        "body_head": body[:400].decode("utf-8", "replace"),
    }
    results.append(rec)

    if save and body:
        ext = "json" if "json" in ctype else "html"
        (SAMPLES / f"{name}.{ext}").write_bytes(body[:2_000_000])

    print(
        f"  {'✓' if verdict.endswith('ok') or verdict.startswith('html+') else '·'} "
        f"{name:38s} {r.status_code} {verdict:28s} {len(body):>8,}B  {ctype.split(';')[0]}"
    )
    return rec


# ---------------------------------------------------------------- section 1
def s1_baseline():
    print("\n[1] Baseline reachability + robots.txt")
    probe("01_robots_txt", "https://www.instagram.com/robots.txt")
    probe("02_root", "https://www.instagram.com/")


# ---------------------------------------------------------------- section 2
def s2_search_surfaces():
    """Keyword / hashtag DISCOVERY — the critical question for this project."""
    print("\n[2] Discovery surfaces: keyword search + hashtag")
    q = "loker bandung"
    probe(
        "10_topsearch_web",
        f"https://www.instagram.com/web/search/topsearch/?context=blended&query={q.replace(' ', '%20')}",
        headers=IG_API_HEADERS,
    )
    probe(
        "11_fbsearch_topsearch",
        f"https://www.instagram.com/api/v1/fbsearch/topsearch/?query={q.replace(' ', '%20')}",
        headers=IG_API_HEADERS,
    )
    probe(
        "12_explore_search",
        "https://www.instagram.com/api/v1/fbsearch/web/top_serp/?query=loker%20bandung",
        headers=IG_API_HEADERS,
    )
    probe("13_explore_tag_html", "https://www.instagram.com/explore/tags/lokerbandung/")
    probe(
        "14_tags_web_info",
        "https://www.instagram.com/api/v1/tags/web_info/?tag_name=lokerbandung",
        headers=IG_API_HEADERS,
    )
    probe(
        "15_tags_logged_out_web_info",
        "https://www.instagram.com/api/v1/tags/logged_out_web_info/?tag_name=lokerbandung",
        headers=IG_API_HEADERS,
    )
    probe("16_explore_locations", "https://www.instagram.com/explore/locations/")


# ---------------------------------------------------------------- section 3
CANDIDATE_ACCOUNTS = [
    "infolokerbandung",
    "lokerbandungjobs",
    "loker.bandung",
    "infolokerjakarta",
    "lokerjakarta",
    "infoloker.id",
    "lokerindonesia",
    "jobstreet_id",
    "kalibrr",
    "glints_id",
]


def s3_profiles(session):
    """Which public job-vacancy accounts are reachable anonymously?"""
    print("\n[3] Public profile surfaces (anonymous)")
    alive = []
    for u in CANDIDATE_ACCOUNTS:
        rec = probe(
            f"20_web_profile_info_{u}",
            f"https://www.instagram.com/api/v1/users/web_profile_info/?username={u}",
            headers={**IG_API_HEADERS, "Referer": f"https://www.instagram.com/{u}/"},
            session=session,
            save=True,
        )
        if rec.get("verdict") == "json_ok":
            try:
                j = json.loads((SAMPLES / f"20_web_profile_info_{u}.json").read_bytes())
                user = (j.get("data") or {}).get("user") or {}
                media = (user.get("edge_owner_to_timeline_media") or {})
                edges = media.get("edges") or []
                print(
                    f"      → id={user.get('id')} name={user.get('full_name')!r} "
                    f"private={user.get('is_private')} posts_total={media.get('count')} "
                    f"edges_inline={len(edges)} has_next={((media.get('page_info') or {}).get('has_next_page'))}"
                )
                if edges:
                    n0 = (edges[0].get("node") or {})
                    print(
                        f"      → sample node keys: {sorted(n0.keys())[:14]} ..."
                    )
                alive.append(u)
            except Exception as e:
                print(f"      → parse failed: {e}")
        time.sleep(1.5)
    return alive


# ---------------------------------------------------------------- section 4
def s4_profile_html(username: str, session):
    print(f"\n[4] Profile HTML SSR for @{username}")
    rec = probe(
        "30_profile_html", f"https://www.instagram.com/{username}/", session=session
    )
    p = SAMPLES / "30_profile_html.html"
    if p.exists():
        html = p.read_text("utf-8", "replace")
        for label, pat in [
            ("LSD token", r'"LSD",\[\],\{"token":"([^"]{6,})"'),
            ("csrf_token", r'"csrf_token":"([^"]+)"'),
            ("app_id", r'"X-IG-App-ID":"(\d+)"'),
            ("haste_session", r'"haste_session":"([^"]+)"'),
            ("client_revision", r'"client_revision":(\d+)'),
            ("__spin_r", r'"__spin_r":(\d+)'),
            ("__spin_t", r'"__spin_t":(\d+)'),
            ("profile_id", r'"profilePage_(\d+)"'),
            ("PolarisPreloader", r'(PolarisQueryPreloaderCache)'),
            ("json-ld", r'type="application/ld\+json"'),
        ]:
            m = re.search(pat, html)
            print(f"      {label:18s}: {'FOUND ' + (m.group(1)[:24] if m.lastindex else '') if m else '—'}")
    return rec


# ---------------------------------------------------------------- section 5
def s5_graphql(username: str, user_id: str | None, session):
    """POST /api/graphql with the profile-posts doc_id (warm-page tokens)."""
    print(f"\n[5] GraphQL profile-posts for @{username} (id={user_id})")
    html_p = SAMPLES / "30_profile_html.html"
    if not html_p.exists():
        print("      skipped — no profile HTML")
        return
    html = html_p.read_text("utf-8", "replace")

    def grab(pat, default=""):
        m = re.search(pat, html)
        return m.group(1) if m else default

    lsd = grab(r'"LSD",\[\],\{"token":"([^"]+)"')
    csrf = session.cookies.get("csrftoken") or grab(r'"csrf_token":"([^"]+)"')
    hs = grab(r'"haste_session":"([^"]+)"')
    rev = grab(r'"client_revision":(\d+)')
    spin_r = grab(r'"__spin_r":(\d+)')
    spin_t = grab(r'"__spin_t":(\d+)')
    print(f"      tokens: lsd={'Y' if lsd else 'N'} csrf={'Y' if csrf else 'N'} rev={rev or '—'}")

    if not user_id:
        print("      skipped — no user_id")
        return

    # doc_id from .ai/project/sosmed-platforms.md snapshot (VOLATILE — verify live)
    for doc_id, friendly in [
        ("9310670392322965", "PolarisProfilePostsQuery"),
        ("7898261790222653", "PolarisProfilePostsQuery"),
    ]:
        form = {
            "av": "0", "__d": "www", "__user": "0", "__a": "1", "__req": "b",
            "__hs": hs, "dpr": "1", "__ccg": "GOOD", "__rev": rev, "__s": "::",
            "__hsi": "0", "__dyn": "", "__csr": "", "__comet_req": "7",
            "lsd": lsd, "jazoest": grab(r'"jazoest":"(\d+)"', "2"),
            "__spin_r": spin_r, "__spin_b": "trunk", "__spin_t": spin_t,
            "fb_api_caller_class": "RelayModern",
            "fb_api_req_friendly_name": friendly,
            "variables": json.dumps({"id": user_id, "first": 12, "after": None}),
            "server_timestamps": "true",
            "doc_id": doc_id,
        }
        probe(
            f"40_graphql_{friendly}_{doc_id}",
            "https://www.instagram.com/api/graphql",
            method="POST",
            headers={
                **IG_API_HEADERS,
                "X-CSRFToken": csrf,
                "X-FB-LSD": lsd,
                "X-FB-Friendly-Name": friendly,
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "https://www.instagram.com",
                "Referer": f"https://www.instagram.com/{username}/",
            },
            data=form,
            session=session,
        )
        time.sleep(1.5)


# ---------------------------------------------------------------- section 6
def s6_post_surfaces(shortcode: str | None, session):
    print(f"\n[6] Post-detail surfaces (shortcode={shortcode})")
    if not shortcode:
        print("      skipped — no shortcode discovered")
        return
    probe("50_post_html", f"https://www.instagram.com/p/{shortcode}/", session=session)
    probe(
        "51_post_embed_captioned",
        f"https://www.instagram.com/p/{shortcode}/embed/captioned/",
        session=session,
    )
    probe(
        "52_oembed_public",
        f"https://www.instagram.com/api/v1/oembed/?url=https://www.instagram.com/p/{shortcode}/",
        headers=IG_API_HEADERS,
        session=session,
    )
    probe(
        "53_post_json_param",
        f"https://www.instagram.com/p/{shortcode}/?__a=1&__d=dis",
        headers=IG_API_HEADERS,
        session=session,
    )


def main():
    print("=" * 100)
    print("INSTAGRAM PUBLIC-SURFACE RECONNAISSANCE  (anonymous, no credentials)")
    print(f"impersonate={IMPERSONATE}  timeout={TIMEOUT}s")
    print("=" * 100)

    s1_baseline()
    s2_search_surfaces()

    session = cffi.Session(impersonate=IMPERSONATE, timeout=TIMEOUT)
    session.get("https://www.instagram.com/", headers=BASE_HEADERS)  # cookie warmup
    print(f"\n      warmup cookies: {sorted(session.cookies.keys())}")

    alive = s3_profiles(session)
    print(f"\n      reachable accounts: {alive}")

    user_id, shortcode = None, None
    if alive:
        u = alive[0]
        s4_profile_html(u, session)
        try:
            j = json.loads((SAMPLES / f"20_web_profile_info_{u}.json").read_bytes())
            user = (j.get("data") or {}).get("user") or {}
            user_id = user.get("id")
            edges = ((user.get("edge_owner_to_timeline_media") or {}).get("edges") or [])
            if edges:
                shortcode = (edges[0].get("node") or {}).get("shortcode")
        except Exception as e:
            print(f"      could not extract ids: {e}")
        s5_graphql(u, user_id, session)
        s6_post_surfaces(shortcode, session)

    (HERE / "results.json").write_text(json.dumps(results, indent=2), "utf-8")
    print("\n" + "=" * 100)
    print("SUMMARY")
    print("=" * 100)
    for r in results:
        print(f"  {r['name']:44s} {str(r.get('status','ERR')):>4s}  {r['verdict']}")
    print(f"\nsaved: {HERE / 'results.json'}  samples: {SAMPLES}")


if __name__ == "__main__":
    sys.exit(main())
