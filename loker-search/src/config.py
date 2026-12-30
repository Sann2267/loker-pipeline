"""Configuration loading: YAML + JSON files, then CLI overrides.

Precedence (lowest → highest): built-in defaults → ``config/settings.yaml`` →
environment variables (``IGJOBS_*``) → CLI flags.

The loader validates aggressively and raises on nonsense (unknown province,
start after end, unknown OCR engine) rather than quietly substituting a
default — a scraper that silently scrapes the wrong range is worse than one
that refuses to start.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

from .utils.dates import DateWindow

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS = PROJECT_ROOT / "config" / "settings.yaml"


class ConfigError(ValueError):
    """Configuration is invalid. Fail before making a single request."""


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _load_yaml(path: Path) -> dict:
    if not path.is_file():
        raise ConfigError(f"Config file not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a YAML mapping at the top level")
    return data


def _load_json(path: Path) -> dict:
    if not path.is_file():
        raise ConfigError(f"Config file not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


@dataclass
class Config:
    """Fully-resolved run configuration."""

    raw: dict[str, Any]
    root: Path
    locations: dict[str, Any]
    keywords: dict[str, Any]
    accounts: dict[str, Any]
    window: DateWindow
    provinces: list[str]
    cities: list[str]

    # -- section shortcuts ---------------------------------------------------
    @property
    def scraper(self) -> dict: return self.raw.get("scraper", {})

    @property
    def compliance(self) -> dict: return self.raw.get("compliance", {})

    @property
    def discovery(self) -> dict: return self.raw.get("discovery", {})

    @property
    def classification(self) -> dict: return self.raw.get("classification", {})

    @property
    def location_detection(self) -> dict: return self.raw.get("location_detection", {})

    @property
    def ocr(self) -> dict: return self.raw.get("ocr", {})

    @property
    def storage(self) -> dict: return self.raw.get("storage", {})

    @property
    def dedup(self) -> dict: return self.raw.get("dedup", {})

    @property
    def logging_cfg(self) -> dict: return self.raw.get("logging", {})

    @property
    def timezone(self) -> str: return self.scraper.get("timezone", "Asia/Jakarta")

    def path(self, *parts: str) -> Path:
        """Resolve a config-relative path against the project root."""
        p = Path(*parts)
        return p if p.is_absolute() else self.root / p

    # -- derived data --------------------------------------------------------
    def all_province_names(self) -> list[str]:
        return [p["name"] for p in self.locations.get("provinces", [])]

    def province_entry(self, name: str) -> Optional[dict]:
        for p in self.locations.get("provinces", []):
            if p["name"].lower() == name.lower():
                return p
        return None

    def places_for(self, province: str) -> list[str]:
        """Province name + all its city names, honouring a ``--city`` narrowing."""
        entry = self.province_entry(province)
        if not entry:
            return [province]
        names = [entry["name"]]
        wanted = {c.lower() for c in self.cities} if self.cities else None
        for city in entry.get("cities", []):
            if wanted is None or city["name"].lower() in wanted:
                names.append(city["name"])
        return names

    def build_queries(self, province: str) -> list[str]:
        """The province's local job-search keyword set.

        Instagram exposes no anonymous keyword search (recon/README.md §1), so these
        strings are not sent to a search endpoint. They steer account discovery
        scoring and are printed by ``--show-queries`` so the query strategy is
        inspectable rather than implicit.
        """
        tpl = self.keywords.get("query_templates", {})
        job_terms = tpl.get("job_terms", ["loker"])
        pattern = tpl.get("template", "{job} {place}")
        return [
            pattern.format(job=job, place=place)
            for place in self.places_for(province)
            for job in job_terms
        ]


def load_config(
    settings_path: str | Path | None = None,
    overrides: dict[str, Any] | None = None,
) -> Config:
    """Load and validate the full configuration."""
    path = Path(settings_path) if settings_path else DEFAULT_SETTINGS
    root = PROJECT_ROOT
    raw = _load_yaml(path)

    raw = _deep_merge(raw, _env_overrides())
    if overrides:
        raw = _deep_merge(raw, overrides)

    config_dir = path.parent
    locations = _load_json(config_dir / "locations.json")
    keywords = _load_json(config_dir / "keywords.json")
    accounts_path = config_dir / "accounts.json"
    accounts = _load_json(accounts_path) if accounts_path.is_file() else {"seeds": {}}

    scraper = raw.setdefault("scraper", {})
    tz = scraper.get("timezone") or locations.get("default_timezone") or "Asia/Jakarta"
    scraper["timezone"] = tz

    window = DateWindow.from_config(scraper.get("start_date"), scraper.get("end_date"), tz)

    known = [p["name"] for p in locations.get("provinces", [])]
    provinces = _resolve_provinces(scraper.get("provinces"), known)
    cities = _resolve_cities(scraper.get("cities"), locations, provinces)

    cfg = Config(
        raw=raw,
        root=root,
        locations=locations,
        keywords=keywords,
        accounts=accounts,
        window=window,
        provinces=provinces,
        cities=cities,
    )
    _validate(cfg)
    return cfg


def _resolve_provinces(value: Any, known: list[str]) -> list[str]:
    if value is None or value == "all" or value == ["all"]:
        return list(known)
    requested = [value] if isinstance(value, str) else list(value)
    if any(str(v).strip().lower() == "all" for v in requested):
        return list(known)

    lookup = {name.lower(): name for name in known}
    resolved, unknown = [], []
    for item in requested:
        canonical = lookup.get(str(item).strip().lower())
        if canonical:
            if canonical not in resolved:
                resolved.append(canonical)
        else:
            unknown.append(item)
    if unknown:
        raise ConfigError(
            f"Unknown province(s): {unknown}. "
            f"Valid names (from config/locations.json): {', '.join(known)}"
        )
    if not resolved:
        raise ConfigError("No provinces selected")
    return resolved


def _resolve_cities(value: Any, locations: dict, provinces: list[str]) -> list[str]:
    if not value:
        return []
    requested = [value] if isinstance(value, str) else list(value)
    available: dict[str, str] = {}
    for prov in locations.get("provinces", []):
        if prov["name"] not in provinces:
            continue
        for city in prov.get("cities", []):
            available[city["name"].lower()] = city["name"]
            for alias in city.get("aliases", []):
                available.setdefault(alias.lower(), city["name"])

    resolved, unknown = [], []
    for item in requested:
        canonical = available.get(str(item).strip().lower())
        if canonical:
            if canonical not in resolved:
                resolved.append(canonical)
        else:
            unknown.append(item)
    if unknown:
        raise ConfigError(
            f"Unknown city/cities {unknown} for province(s) {provinces}. "
            "City names must exist under the selected province in config/locations.json."
        )
    return resolved


def _env_overrides() -> dict:
    """``IGJOBS_START_DATE``, ``IGJOBS_PROVINCES`` (comma-separated), etc."""
    out: dict[str, Any] = {}
    mapping = {
        "IGJOBS_START_DATE": ("scraper", "start_date", str),
        "IGJOBS_END_DATE": ("scraper", "end_date", str),
        "IGJOBS_TIMEZONE": ("scraper", "timezone", str),
        "IGJOBS_PROVINCES": ("scraper", "provinces", lambda v: [s.strip() for s in v.split(",")]),
        "IGJOBS_OCR_ENABLED": ("ocr", "enabled", lambda v: v.lower() in ("1", "true", "yes")),
        "IGJOBS_OCR_ENGINE": ("ocr", "engine", str),
        "IGJOBS_LOG_LEVEL": ("logging", "level", str),
        "IGJOBS_MIN_CONFIDENCE": ("classification", "minimum_confidence", float),
    }
    for env_key, (section, key, caster) in mapping.items():
        value = os.environ.get(env_key)
        if value is not None and value != "":
            out.setdefault(section, {})[key] = caster(value)
    return out


def _validate(cfg: Config) -> None:
    engine = str(cfg.ocr.get("engine", "rapidocr")).lower()
    if engine not in ("rapidocr", "tesseract", "none"):
        raise ConfigError(f"ocr.engine must be rapidocr|tesseract|none, got {engine!r}")

    conf = cfg.classification.get("minimum_confidence", 0.6)
    if not 0.0 <= float(conf) <= 1.0:
        raise ConfigError(f"classification.minimum_confidence must be 0.0-1.0, got {conf}")

    robots = str(cfg.compliance.get("robots_txt", "warn")).lower()
    if robots not in ("warn", "enforce", "ignore"):
        raise ConfigError(f"compliance.robots_txt must be warn|enforce|ignore, got {robots!r}")

    for key in ("max_posts_per_account", "max_pages_per_account", "max_accounts_per_province"):
        value = cfg.scraper.get(key)
        if value is not None and int(value) < 1:
            raise ConfigError(f"scraper.{key} must be >= 1, got {value}")

    if not cfg.locations.get("provinces"):
        raise ConfigError("config/locations.json contains no provinces")

    strategy = cfg.dedup.get("strategy") or ["post_id"]
    unknown = set(strategy) - {"post_id", "post_url", "content_hash"}
    if unknown:
        raise ConfigError(f"Unknown dedup.strategy key(s): {sorted(unknown)}")
