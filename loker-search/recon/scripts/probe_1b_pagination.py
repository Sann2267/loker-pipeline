#!/usr/bin/env python3
"""
Phase 1b reconnaissance — pagination + sitemap discovery + post-detail shapes.

Answers the questions probe_1_surfaces.py left open:
  Q1  Are the sitemaps advertised in robots.txt usable for discovery?
  Q2  What is the CURRENT doc_id + variable shape for profile-post pagination?
  Q3  Does /api/v1/feed/user/<id>/ work anonymously?
  Q4  What does embed/captioned actually return anonymously?
  Q5  What shape does a carousel (GraphSidecar) take — do we get all image URLs?
"""

from __future__ import annotations

import gzip
import io
import json
import re
import time
from pathlib import Path

from curl_cffi import requests as cffi

HERE = Path(__file__).resolve().parents[1]   # recon/, not recon/scripts/
SAMPLES = HERE / "samples"
SAMPLES.mkdir(parents=True, exist_ok=True)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
BASE = {"User-Agent": UA, "Accept-Language": "id-ID,id;q=0.9,en;q=0.8"}
API = {
    **BASE,
    "X-IG-App-ID": "936619743392459",
    "X-ASBD-ID": "129477",
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "*/*",
    "Referer": "https://www.instagram.com/",
}

USERNAME = "infolokerbandung"
USER_ID = "3014247243"

s = cffi.Session(impersonate="chrome124", timeout=30)


def line(t):
    print(f"\n{'=' * 90}\n{t}\n{'=' * 90}")


# ---------------------------------------------------------------- Q1 sitemaps
def q1_sitemaps():
    line("Q1 — sitemaps advertised in robots.txt")
    for name, url in [
        ("keyword_ent", "https://www.instagram.com/sitemap/dim_ig_logged_out_web_keyword_ent.xml.gz"),
        ("seo_profile", "https://www.instagram.com/sitemap/ig_seo_profile_sitemap.xml.gz"),
        ("seo_location", "https://www.instagram.com/sitemap/ig_seo_location_sitemap.xml.gz"),
    ]:
        try:
            r = s.get(url, headers=BASE, allow_redirects=False)
        except Exception as e:
            print(f"  {name:14s} TRANSPORT {e}")
            continue
        body = r.content or b""
        print(f"  {name:14s} {r.status_code} {len(body):>9,}B  ct={r.headers.get('content-type')}  loc={r.headers.get('location')}")
        if r.status_code == 200 and body[:2] == b"\x1f\x8b":
            try:
                raw = gzip.GzipFile(fileobj=io.BytesIO(body)).read()
                (SAMPLES / f"60_sitemap_{name}.xml").write_bytes(raw[:1_000_000])
                locs = re.findall(rb"<loc>([^<]+)</loc>", raw)
                print(f"      → gunzip ok, {len(locs)} <loc> entries. first 5:")
                for l in locs[:5]:
                    print(f"        {l.decode()}")
            except Exception as e:
                print(f"      → gunzip failed: {e}")
        elif body:
            (SAMPLES / f"60_sitemap_{name}.bin").write_bytes(body[:200_000])
            print(f"      → head: {body[:200]!r}")
        time.sleep(1)


# ---------------------------------------------------------------- Q2 doc_id
def q2_docid():
    line("Q2 — live doc_id + variable shape for profile-post pagination")
    r = s.get(f"https://www.instagram.com/{USERNAME}/", headers=BASE)
    html = r.text
    (SAMPLES / "70_profile_html2.html").write_text(html[:2_000_000], "utf-8")
    print(f"  profile HTML {r.status_code} {len(html):,} chars")

    # Every JS bundle referenced by the page
    bundles = sorted(set(re.findall(r'https://static\.cdninstagram\.com/rsrc\.php/[^\s"\']+?\.js', html)))
    print(f"  {len(bundles)} JS bundles referenced")

    # Some doc_ids are preloaded straight into the HTML
    inline = re.findall(r'"__relay_internal__[^"]*"|"doc_id":"?(\d{8,})"?', html)
    print(f"  inline doc_id hits in HTML: {[x for x in inline if x][:6]}")

    found: dict[str, set[str]] = {}
    scanned = 0
    for b in bundles:
        if scanned >= 45:
            break
        try:
            rb = s.get(b, headers=BASE)
        except Exception:
            continue
        scanned += 1
        js = rb.text
        # Relay ships:  {id:"9310670392322965",...,name:"PolarisProfilePostsQuery_..."}
        for m in re.finditer(
            r'\{id:\s*"(\d{10,})"\s*,\s*(?:metadata:\s*\{[^}]*\}\s*,\s*)?name:\s*"([A-Za-z0-9_]+)"', js
        ):
            doc_id, name = m.group(1), m.group(2)
            if "ProfilePosts" in name or "ProfileTimeline" in name or "PostsQuery" in name:
                found.setdefault(name, set()).add(doc_id)
        for m in re.finditer(r'"(PolarisProfilePostsQuery[A-Za-z0-9_]*)"', js):
            found.setdefault(m.group(1), set())

    print(f"  scanned {scanned} bundles")
    for name, ids in sorted(found.items()):
        print(f"    {name:60s} {sorted(ids)}")
    (SAMPLES / "71_docids.json").write_text(
        json.dumps({k: sorted(v) for k, v in found.items()}, indent=2), "utf-8"
    )
    return html, found


# ---------------------------------------------------------------- Q3 feed api
def q3_feed_api():
    line("Q3 — /api/v1/feed/user/<id>/ anonymously")
    for label, url in [
        ("feed_user_id", f"https://www.instagram.com/api/v1/feed/user/{USER_ID}/?count=12"),
        ("feed_username", f"https://www.instagram.com/api/v1/feed/user/{USERNAME}/username/?count=12"),
        ("clips_user", f"https://www.instagram.com/api/v1/clips/user/?target_user_id={USER_ID}&page_size=12"),
    ]:
        try:
            r = s.get(url, headers={**API, "Referer": f"https://www.instagram.com/{USERNAME}/"},
                      allow_redirects=False)
        except Exception as e:
            print(f"  {label:14s} TRANSPORT {e}")
            continue
        body = r.content or b""
        print(f"  {label:14s} {r.status_code} {len(body):>8,}B ct={r.headers.get('content-type','').split(';')[0]} head={body[:140]!r}")
        if body:
            (SAMPLES / f"80_{label}.txt").write_bytes(body[:500_000])
        time.sleep(1.2)


# ---------------------------------------------------------------- Q4 embed
def q4_embed(shortcode: str):
    line(f"Q4 — embed/captioned for /p/{shortcode}/")
    r = s.get(f"https://www.instagram.com/p/{shortcode}/embed/captioned/", headers=BASE)
    html = r.text
    (SAMPLES / "90_embed.html").write_text(html[:1_000_000], "utf-8")
    print(f"  {r.status_code} {len(html):,} chars")
    for label, pat in [
        ("no_anon_data marker", r'"__error":"no_anon_data"|no_anon_data'),
        ("contextJSON", r'"contextJSON"'),
        ("gql_data", r'\\"gql_data\\"|"gql_data"'),
        ("shortcode_media", r'shortcode_media'),
        ("Caption text div", r'class="Caption"'),
        ("EmbedIsBroken", r'EmbedIsBroken|WatchOnInstagram'),
        ("img src", r'<img[^>]+class="EmbeddedMediaImage"'),
    ]:
        print(f"    {label:22s}: {'FOUND' if re.search(pat, html) else '—'}")
    m = re.search(r'"contextJSON":"(.{0,120})', html)
    if m:
        print(f"    contextJSON head: {m.group(1)[:120]}")


# ---------------------------------------------------------------- Q5 carousel
def q5_carousel():
    line("Q5 — carousel (GraphSidecar) shape in web_profile_info")
    p = SAMPLES / "20_web_profile_info_infolokerbandung.json"
    j = json.loads(p.read_bytes())
    edges = j["data"]["user"]["edge_owner_to_timeline_media"]["edges"]
    types = {}
    for e in edges:
        n = e["node"]
        types.setdefault(n["__typename"], []).append(n["shortcode"])
    print(f"  typename distribution: { {k: len(v) for k, v in types.items()} }")
    for t, codes in types.items():
        print(f"    {t}: {codes[:4]}")
    sc = (types.get("GraphSidecar") or [None])[0]
    if sc:
        n = next(e["node"] for e in edges if e["node"]["shortcode"] == sc)
        print(f"  sidecar node keys: {sorted(n.keys())}")
        print(f"  has edge_sidecar_to_children: {'edge_sidecar_to_children' in n}")
    # timestamp span across the 12 inline posts
    ts = sorted(e["node"]["taken_at_timestamp"] for e in edges)
    import datetime as dt
    print(f"  12 inline posts span: "
          f"{dt.datetime.fromtimestamp(ts[0], dt.timezone.utc)} .. "
          f"{dt.datetime.fromtimestamp(ts[-1], dt.timezone.utc)} (UTC)")
    return sc or edges[0]["node"]["shortcode"]


if __name__ == "__main__":
    q1_sitemaps()
    sc = q5_carousel()
    q2_docid()
    q3_feed_api()
    q4_embed(sc)
    print("\nDONE")
