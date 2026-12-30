"""Structured logging setup + the per-run counters the README promises.

Two things live here:

* :func:`setup_logging` — loads ``config/logging.yaml`` through ``dictConfig``.
* :class:`RunStats` — the counter bag every stage increments, rendered as the
  end-of-run summary so an operator can see discovered / date-filtered / job /
  duplicate / OCR numbers without grepping the log.
"""

from __future__ import annotations

import json
import logging
import logging.config
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

import yaml


class JsonLineFormatter(logging.Formatter):
    """One JSON object per line — for shipping logs to ELK/Loki."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        for key, value in getattr(record, "extra_fields", {}).items():
            payload[key] = value
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(
    config_path: str | Path = "config/logging.yaml",
    level: str = "INFO",
    log_file: str | Path | None = None,
    json_lines: bool = False,
) -> logging.Logger:
    """Configure logging from YAML, with runtime overrides for level/file/format."""
    path = Path(config_path)
    if path.is_file():
        with path.open("r", encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh)
        if log_file:
            Path(log_file).parent.mkdir(parents=True, exist_ok=True)
            cfg["handlers"]["file"]["filename"] = str(log_file)
        else:
            Path(cfg["handlers"]["file"]["filename"]).parent.mkdir(parents=True, exist_ok=True)
        cfg["handlers"]["console"]["level"] = level.upper()
        if json_lines:
            cfg["handlers"]["console"]["formatter"] = "jsonl"
            cfg["handlers"]["file"]["formatter"] = "jsonl"
        logging.config.dictConfig(cfg)
    else:  # config missing is not fatal — degrade to a sane console logger
        logging.basicConfig(
            level=level.upper(),
            format="[%(levelname)s] %(message)s",
            stream=sys.stdout,
        )
        logging.getLogger(__name__).warning("logging config %s not found; using basicConfig", path)

    return logging.getLogger("scraper")


@dataclass
class RunStats:
    """Counters for one scraper run. Every stage owns exactly one increment site."""

    accounts_seeded: int = 0
    accounts_discovered: int = 0
    accounts_crawled: int = 0
    accounts_failed: int = 0
    accounts_skipped_private: int = 0

    requests_sent: int = 0
    requests_retried: int = 0
    requests_failed: int = 0
    pages_fetched: int = 0

    posts_discovered: int = 0
    posts_in_date_range: int = 0
    posts_out_of_range_old: int = 0
    posts_out_of_range_future: int = 0

    job_posts: int = 0
    non_job_posts: int = 0

    duplicates: int = 0
    duplicates_cross_run: int = 0
    #: Of those, the ones recognised straight off the feed payload and dropped
    #: before their images were downloaded and OCR'd. This is the counter that
    #: shows whether the early-skip is actually saving work.
    duplicates_skipped_before_ocr: int = 0

    ocr_attempted: int = 0
    ocr_succeeded: int = 0
    ocr_failed: int = 0
    ocr_skipped: int = 0
    images_downloaded: int = 0
    images_failed: int = 0

    parse_failures: int = 0
    records_written: int = 0

    #: Times a run switched an account from feed/user to the profile surface
    #: because the feed answered with the require_login wall (2026-09-04+).
    surface_fallbacks: int = 0
    #: Signed-out /p/<code>/ pages read for content on the profile surface.
    post_pages_fetched: int = 0
    #: Profile-surface posts skipped before their post page was fetched,
    #: because the corpus already had them.
    post_pages_skipped_known: int = 0
    #: Times the diagnostic probe overruled the transport breaker because the
    #: homepage answered on the same session (see pipeline._crawl_province).
    transport_reprieves: int = 0

    per_province: dict[str, int] = field(default_factory=dict)
    errors: dict[str, int] = field(default_factory=dict)

    def bump(self, field_name: str, amount: int = 1) -> None:
        setattr(self, field_name, getattr(self, field_name) + amount)

    def bump_province(self, province: str | None) -> None:
        key = province or "(undetected)"
        self.per_province[key] = self.per_province.get(key, 0) + 1

    def bump_error(self, kind: str) -> None:
        self.errors[kind] = self.errors.get(kind, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def log_summary(self, log: logging.Logger) -> None:
        log.info("=" * 72)
        log.info("RUN SUMMARY")
        log.info("=" * 72)
        log.info(
            "  accounts     : crawled=%d discovered=%d seeded=%d failed=%d private-skipped=%d",
            self.accounts_crawled, self.accounts_discovered, self.accounts_seeded,
            self.accounts_failed, self.accounts_skipped_private,
        )
        log.info(
            "  requests     : sent=%d pages=%d retried=%d failed=%d",
            self.requests_sent, self.pages_fetched, self.requests_retried, self.requests_failed,
        )
        log.info(
            "  posts        : discovered=%d in-range=%d too-old=%d future=%d",
            self.posts_discovered, self.posts_in_date_range,
            self.posts_out_of_range_old, self.posts_out_of_range_future,
        )
        log.info("  classified   : job=%d non-job=%d", self.job_posts, self.non_job_posts)
        log.info(
            "  duplicates   : within-run=%d cross-run=%d (skipped before OCR=%d)",
            self.duplicates - self.duplicates_cross_run, self.duplicates_cross_run,
            self.duplicates_skipped_before_ocr,
        )
        log.info(
            "  ocr          : attempted=%d ok=%d failed=%d skipped=%d (images dl=%d, dl-failed=%d)",
            self.ocr_attempted, self.ocr_succeeded, self.ocr_failed, self.ocr_skipped,
            self.images_downloaded, self.images_failed,
        )
        log.info(
            "  surface      : feed-walled-fallbacks=%d post-pages=%d skipped-known=%d reprieves=%d",
            self.surface_fallbacks, self.post_pages_fetched, self.post_pages_skipped_known,
            self.transport_reprieves,
        )
        log.info("  parse failures: %d", self.parse_failures)
        log.info("  RECORDS WRITTEN: %d", self.records_written)
        if self.per_province:
            log.info("  per province :")
            for prov, count in sorted(self.per_province.items(), key=lambda kv: -kv[1]):
                log.info("      %-28s %d", prov, count)
        if self.errors:
            log.info("  errors       :")
            for kind, count in sorted(self.errors.items(), key=lambda kv: -kv[1]):
                log.info("      %-28s %d", kind, count)
        log.info("=" * 72)
