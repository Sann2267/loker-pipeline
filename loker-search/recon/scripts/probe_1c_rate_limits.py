#!/usr/bin/env python3
"""
Phase 1c reconnaissance — prove pagination + carousel shape + rate behaviour.

Q6  Does ?max_id=<next_max_id> actually page backwards in time?
Q7  What does a carousel (media_type=8) item carry — all child image URLs?
Q8  How does the endpoint behave over ~8 sequential pages (rate limiting)?
Q9  Is a cookie warm-up required, or does a cold session work?
"""

from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path

from curl_cffi import requests as cffi

HERE = Path(__file__).resolve().parents[1]   # recon/, not recon/scripts/
SAMPLES = HERE / "samples"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
BASE = {"User-Agent": UA, "Accept-Language": "id-ID,id;q=0.9,en;q=0.8"}
USERNAME, USER_ID = "infolokerbandung", "3014247243"


def api_headers(username):
    return {
        **BASE,
        "X-IG-App-ID": "936619743392459",
        "X-ASBD-ID": "129477",
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "*/*",
        "Referer": f"https://www.instagram.com/{username}/",
    }


def jkt(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone(dt.timedelta(hours=7))).strftime("%Y-%m-%d %H:%M")


def q9_cold_vs_warm():
    print("\n" + "=" * 92)
    print("Q9 — cold session (no warm-up) vs warmed session")
    print("=" * 92)
    for label, warm in [("cold", False), ("warm", True)]:
        s = cffi.Session(impersonate="chrome124", timeout=30)
        if warm:
            s.get("https://www.instagram.com/", headers=BASE)
            time.sleep(1)
        r = s.get(
            f"https://www.instagram.com/api/v1/feed/user/{USER_ID}/?count=12",
            headers=api_headers(USERNAME),
        )
        ok = r.status_code == 200 and "application/json" in r.headers.get("content-type", "")
        n = len((r.json().get("items") or [])) if ok else 0
        print(f"  {label:5s} → {r.status_code} {len(r.content):>8,}B items={n} cookies={sorted(s.cookies.keys())}")
        time.sleep(2)


def q6_q8_pagination(max_pages=8):
    print("\n" + "=" * 92)
    print(f"Q6/Q8 — cursor pagination over {max_pages} pages")
    print("=" * 92)
    s = cffi.Session(impersonate="chrome124", timeout=30)
    s.get("https://www.instagram.com/", headers=BASE)
    time.sleep(1)

    cursor, page, seen, all_items = None, 0, set(), []
    while page < max_pages:
        page += 1
        url = f"https://www.instagram.com/api/v1/feed/user/{USER_ID}/?count=12"
        if cursor:
            url += f"&max_id={cursor}"
        t0 = time.time()
        r = s.get(url, headers=api_headers(USERNAME))
        ms = int((time.time() - t0) * 1000)
        ct = r.headers.get("content-type", "").split(";")[0]
        if r.status_code != 200 or "json" not in ct:
            print(f"  page {page:>2}: {r.status_code} {ct} {len(r.content):,}B — STOP. head={r.content[:200]!r}")
            break
        j = r.json()
        items = j.get("items") or []
        dupes = sum(1 for i in items if i["pk"] in seen)
        seen.update(i["pk"] for i in items)
        all_items.extend(items)
        ts = [i["taken_at"] for i in items]
        print(
            f"  page {page:>2}: 200 {len(r.content):>8,}B {ms:>5}ms items={len(items):>2} dup={dupes} "
            f"more={j.get('more_available')} span={jkt(min(ts))} → {jkt(max(ts))}"
        )
        cursor = j.get("next_max_id")
        if not j.get("more_available") or not cursor:
            print("  → more_available=False, pagination exhausted")
            break
        time.sleep(2.5)

    print(f"\n  TOTAL unique={len(seen)} collected={len(all_items)} dup_rate={1 - len(seen)/max(len(all_items),1):.1%}")
    if all_items:
        ts = sorted(i["taken_at"] for i in all_items)
        print(f"  full span: {jkt(ts[0])} → {jkt(ts[-1])} (Asia/Jakarta)")
        (SAMPLES / "100_feed_paged.json").write_text(
            json.dumps(all_items, ensure_ascii=False)[:4_000_000], "utf-8"
        )
    return all_items


def q7_carousel(items):
    print("\n" + "=" * 92)
    print("Q7 — carousel / video item shapes")
    print("=" * 92)
    by_type = {}
    for i in items:
        by_type.setdefault((i.get("media_type"), i.get("product_type")), []).append(i)
    for k, v in sorted(by_type.items(), key=lambda x: -len(x[1])):
        print(f"  media_type={k[0]} product_type={k[1]!r}: {len(v)} items")

    car = next((i for i in items if i.get("media_type") == 8), None)
    if car:
        print(f"\n  carousel {car['code']}: count={car.get('carousel_media_count')}")
        for idx, c in enumerate((car.get("carousel_media") or [])[:5]):
            cands = (c.get("image_versions2") or {}).get("candidates") or []
            best = max(cands, key=lambda x: x["width"]) if cands else None
            print(f"    child[{idx}] media_type={c.get('media_type')} pk={c.get('pk')} "
                  f"best={best['width'] if best else '—'}x{best['height'] if best else '—'} "
                  f"url_head={(best or {}).get('url','')[:70]}")
    vid = next((i for i in items if i.get("media_type") == 2), None)
    if vid:
        cands = (vid.get("image_versions2") or {}).get("candidates") or []
        print(f"\n  video {vid['code']}: has_thumbnail={bool(cands)} "
              f"video_versions={'video_versions' in vid} product_type={vid.get('product_type')}")

    # Which fields carry usable location signal?
    print("\n  location signal coverage across items:")
    with_loc = [i for i in items if i.get("location")]
    print(f"    items with location object: {len(with_loc)}/{len(items)}")
    names = {}
    for i in with_loc:
        names[i["location"].get("name")] = names.get(i["location"].get("name"), 0) + 1
    for n, c in sorted(names.items(), key=lambda x: -x[1])[:8]:
        print(f"      {c:>3}× {n}")

    print("\n  caption coverage:")
    with_cap = [i for i in items if (i.get("caption") or {}).get("text")]
    print(f"    items with caption text: {len(with_cap)}/{len(items)}")
    lens = sorted(len((i.get('caption') or {}).get('text') or '') for i in items)
    print(f"    caption length min/median/max: {lens[0]}/{lens[len(lens)//2]}/{lens[-1]}")


def q10_image_fetch(items):
    print("\n" + "=" * 92)
    print("Q10 — can we download a post image anonymously (for OCR)?")
    print("=" * 92)
    it = next((i for i in items if i.get("media_type") in (1, 8)), None)
    if not it:
        print("  no image item")
        return
    cands = (it.get("image_versions2") or {}).get("candidates") or []
    if not cands:
        print("  no candidates")
        return
    best = max(cands, key=lambda x: x["width"])
    s = cffi.Session(impersonate="chrome124", timeout=30)
    r = s.get(best["url"], headers=BASE)
    print(f"  {r.status_code} {len(r.content):,}B ct={r.headers.get('content-type')} "
          f"{best['width']}x{best['height']} code={it['code']}")
    if r.status_code == 200:
        p = SAMPLES / f"110_image_{it['code']}.bin"
        p.write_bytes(r.content)
        print(f"  saved {p}  magic={r.content[:12]!r}")


if __name__ == "__main__":
    q9_cold_vs_warm()
    items = q6_q8_pagination(max_pages=8)
    if items:
        q7_carousel(items)
        q10_image_fetch(items)
    print("\nDONE")
