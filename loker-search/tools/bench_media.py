"""Measure the image-download path, which is where the run's time went.

The 2026-08-26 run spent 2h20m of its 5h41m downloading 3,359 post images,
because every one of them waited out the API's 2.5s pacing even though they
come from a CDN that does not share that limit. This times the same work
under the old and new settings so the change is measured rather than assumed.

    .venv/bin/python tools/bench_media.py --count 20

Downloads are NOT cached during the benchmark, otherwise the second run would
simply read from disk and prove nothing.
"""
from __future__ import annotations

import argparse
import glob
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.scraper.browser_profiles import resolve as resolve_browser_profile  # noqa: E402
from src.scraper.fetcher import Fetcher, is_media_host  # noqa: E402


def sample_image_urls(count: int) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for path in sorted(glob.glob(str(ROOT / "data" / "processed" / "*" / "*.json")), reverse=True):
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        for record in payload.get("records", []):
            for url in record.get("image_urls") or []:
                if url not in seen:
                    seen.add(url)
                    urls.append(url)
                if len(urls) >= count:
                    return urls
    return urls


def time_downloads(urls: list[str], *, api_delay: float, media_delay: float) -> tuple[float, int]:
    profile = resolve_browser_profile("auto")
    fetcher = Fetcher(
        impersonate=profile.impersonate,
        user_agent=profile.user_agent,
        timeout=15,
        max_retries=0,
        delay_between_requests=api_delay,
        media_delay=media_delay,
        adaptive=False,
    )
    ok = 0
    started = time.time()
    try:
        for url in urls:
            try:
                if fetcher.get_bytes(url):
                    ok += 1
            except Exception:
                pass
    finally:
        fetcher.close()
    return time.time() - started, ok


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--count", type=int, default=20)
    args = ap.parse_args()

    urls = sample_image_urls(args.count)
    if not urls:
        raise SystemExit("no image URLs found under data/processed/")
    print(f"{len(urls)} image URLs, all media hosts: "
          f"{all(is_media_host(u) for u in urls)}")
    print()

    old_secs, old_ok = time_downloads(urls, api_delay=2.5, media_delay=2.5)
    print(f"OLD (media paced at the API rate, 2.5s): {old_secs:6.1f}s  {old_ok}/{len(urls)} ok"
          f"  = {old_secs / len(urls):.2f}s per image")

    new_secs, new_ok = time_downloads(urls, api_delay=1.2, media_delay=0.0)
    print(f"NEW (media on its own clock, unpaced)  : {new_secs:6.1f}s  {new_ok}/{len(urls)} ok"
          f"  = {new_secs / len(urls):.2f}s per image")

    if new_secs > 0:
        print()
        print(f"speedup on this path: {old_secs / new_secs:.1f}x")
        saved = (old_secs - new_secs) / len(urls) * 3359
        print(f"projected saving over the run's 3,359 downloads: {saved / 60:.0f} min")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
