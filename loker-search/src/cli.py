"""Shared CLI plumbing for the ``main.py`` in this package and each sub-package.

Every pipeline stage ships its own entrypoint so it can be run and inspected on
its own — ``python -m src.ocr.main --image flyer.jpg`` beats re-running a whole
scrape to find out what the OCR did. All of those entrypoints need the same
three things: locate ``config/settings.yaml``, load it, and set up logging. That
lives here once instead of five times.

Nothing in this module is scraper logic. It only wires argparse to the loaders
that already exist in :mod:`src.config` and :mod:`src.utils.logging`.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: Sentinel meaning "the project's own config/settings.yaml". Kept as a string
#: so ``--help`` prints something readable, but resolved to None before it
#: reaches load_config(), which anchors the default to PROJECT_ROOT itself.
#: That is what lets these commands run from any working directory.
DEFAULT_CONFIG = "config/settings.yaml"

LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR"]


def add_common_args(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the flags every entrypoint accepts. Call before ``parse_args()``."""
    group = parser.add_argument_group("common")
    group.add_argument("--config", default=DEFAULT_CONFIG, metavar="PATH",
                       help="settings.yaml to load (default: the project's own)")
    group.add_argument("--log-level", choices=LOG_LEVELS,
                       help="override logging.level from settings.yaml")
    group.add_argument("--json-logs", action="store_true",
                       help="machine-readable log lines")
    return parser


def resolve_config_path(value: str | None) -> Optional[Path]:
    """Turn a ``--config`` value into a path, or None to mean the default.

    A relative path is tried against the working directory first, then against
    the project root, so ``python -m src.ocr.main`` behaves the same whether it
    is run from the project directory or from anywhere else.
    """
    if not value or value == DEFAULT_CONFIG:
        return None
    path = Path(value)
    if path.is_absolute() or path.is_file():
        return path
    candidate = PROJECT_ROOT / path
    return candidate if candidate.is_file() else path


def load(args: argparse.Namespace, overrides: dict[str, Any] | None = None):
    """``args`` → validated Config, or exit(2) with a readable message.

    Raises :class:`SystemExit` rather than returning an error code, because
    every caller does the same thing with a config failure: print and stop.
    """
    from .config import ConfigError, load_config
    from .utils.dates import InvalidDateError

    merged: dict[str, Any] = dict(overrides or {})
    level = getattr(args, "log_level", None)
    if level:
        merged.setdefault("logging", {})["level"] = level
    if getattr(args, "json_logs", False):
        merged.setdefault("logging", {})["json_lines"] = True

    try:
        return load_config(resolve_config_path(getattr(args, "config", None)), merged)
    except (ConfigError, InvalidDateError) as exc:
        print(f"[CONFIG ERROR] {exc}", file=sys.stderr)
        raise SystemExit(2)


def start_logging(cfg):
    """Configure logging from the loaded config and return the root logger."""
    from .utils.logging import setup_logging

    return setup_logging(
        cfg.path(cfg.logging_cfg.get("config_file", "config/logging.yaml")),
        level=cfg.logging_cfg.get("level", "INFO"),
        log_file=cfg.path(cfg.logging_cfg.get("file", "logs/scraper.log")),
        json_lines=bool(cfg.logging_cfg.get("json_lines", False)),
    )


def bootstrap(args: argparse.Namespace, overrides: dict[str, Any] | None = None):
    """The usual pair: ``(cfg, log)``. Most entrypoints want exactly this."""
    cfg = load(args, overrides)
    return cfg, start_logging(cfg)
