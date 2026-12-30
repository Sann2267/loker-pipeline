"""JSON / JSONL / raw-response writers.

Three distinct artefacts, deliberately kept separate:

* ``data/raw/YYYY-MM-DD/<account>_page<N>.json`` — the untouched API payload.
  This is the audit trail: if a parser bug is found next month, the raw file can
  be reprocessed without re-hitting Instagram.
* ``data/processed/YYYY-MM-DD/<province>.json`` — normalised records grouped by
  province, pretty-printed for humans.
* ``data/exports/jobs.jsonl`` — one record per line, append-only, the format
  every downstream tool wants.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import re
from pathlib import Path
from typing import Any, Iterable

from ..models.job_post import JobPost

log = logging.getLogger(__name__)

_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe(name: str) -> str:
    return _SAFE_RE.sub("_", name).strip("_") or "unknown"


def _today() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d")


class RawWriter:
    """Preserves upstream payloads verbatim."""

    def __init__(self, base_dir: str | Path, enabled: bool = True, run_date: str | None = None):
        self.enabled = enabled
        self.dir = Path(base_dir) / (run_date or _today())
        self.files_written = 0
        if enabled:
            self.dir.mkdir(parents=True, exist_ok=True)

    def write_page(self, account: str, page_no: int, payload: dict) -> Path | None:
        if not self.enabled:
            return None
        path = self.dir / f"{_safe(account)}_page{page_no:03d}.json"
        try:
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            log.warning("could not write raw page %s: %s", path, exc)
            return None
        self.files_written += 1
        return path

    def write_meta(self, name: str, data: Any) -> Path | None:
        if not self.enabled:
            return None
        path = self.dir / f"_{_safe(name)}.json"
        try:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            log.warning("could not write raw meta %s: %s", path, exc)
            return None
        return path


class JSONLWriter:
    """Append-only JSONL export."""

    def __init__(self, path: str | Path, enabled: bool = True, truncate: bool = False):
        self.enabled = enabled
        self.path = Path(path)
        self.count = 0
        if enabled:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if truncate and self.path.exists():
                self.path.unlink()

    def write(self, post: JobPost) -> None:
        if not self.enabled:
            return
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(post.model_dump(), ensure_ascii=False) + "\n")
        self.count += 1

    def write_many(self, posts: Iterable[JobPost]) -> int:
        if not self.enabled:
            return 0
        n = 0
        with self.path.open("a", encoding="utf-8") as fh:
            for post in posts:
                fh.write(json.dumps(post.model_dump(), ensure_ascii=False) + "\n")
                n += 1
        self.count += n
        return n


def _existing_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        return list(json.loads(path.read_text(encoding="utf-8")).get("records") or [])
    except (OSError, ValueError, AttributeError) as exc:
        log.warning("could not read existing processed JSON %s (%s) — overwriting it", path, exc)
        return []


def merge_records(existing: list[dict], new: list[dict]) -> list[dict]:
    """``existing`` plus ``new``, one row per post, the newer copy winning.

    A second run on the same day -- a resumed throttled province, a deferred
    pass of scrape_all.sh, a manual re-run -- only carries what IT collected:
    accounts finished earlier are checkpointed and skipped. Overwriting the
    file therefore threw the first run's records away (2026-10-02: Aceh 48 ->
    1, Bali 39 -> 1, Banten 53 -> 5), and `clean --date` never saw them.
    """
    def key(r: dict) -> str:
        return str(r.get("post_id") or r.get("post_url") or id(r))

    fresh = {key(r) for r in new}
    return [r for r in existing if key(r) not in fresh] + list(new)


class ProcessedJSONWriter:
    """Pretty-printed per-province JSON, for eyeballing a run's output."""

    def __init__(self, base_dir: str | Path, enabled: bool = True, run_date: str | None = None):
        self.enabled = enabled
        self.dir = Path(base_dir) / (run_date or _today())
        self.files_written = 0
        if enabled:
            self.dir.mkdir(parents=True, exist_ok=True)

    def write_province(self, province: str | None, posts: list[JobPost]) -> Path | None:
        if not self.enabled or not posts:
            return None
        path = self.dir / f"{_safe(province or 'undetected')}.json"
        records = merge_records(_existing_records(path), [p.model_dump() for p in posts])
        payload = {
            "province": province,
            "generated_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "count": len(records),
            "job_posts": sum(1 for r in records if r.get("is_job_post")),
            "records": records,
        }
        try:
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            log.warning("could not write processed JSON %s: %s", path, exc)
            return None
        self.files_written += 1
        return path
