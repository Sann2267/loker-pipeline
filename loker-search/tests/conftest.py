"""Shared fixtures.

Tests run against **saved response samples**, never the live site — a test suite
that hits Instagram is slow, flaky, and rude. The fixtures in
``tests/fixtures/`` were captured during Phase 1 recon and trimmed to a handful
of representative posts.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def project_root() -> Path:
    return ROOT


@pytest.fixture(scope="session")
def locations() -> dict:
    return json.loads((ROOT / "config" / "locations.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def keywords() -> dict:
    return json.loads((ROOT / "config" / "keywords.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def feed_page() -> dict:
    """One real ``/api/v1/feed/user/<id>/`` page (12 items, trimmed)."""
    return json.loads((FIXTURES / "feed_page.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def profile_payload() -> dict:
    """One real ``/api/v1/users/web_profile_info/`` payload (trimmed)."""
    return json.loads((FIXTURES / "web_profile_info.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def sample_captions() -> dict:
    return json.loads((FIXTURES / "captions.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def ocr_sample() -> str:
    """Real RapidOCR output from a Bandung job flyer (recon/README.md §3.5)."""
    return (FIXTURES / "ocr_text.txt").read_text(encoding="utf-8")


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    """Full Config with storage redirected into a temp dir."""
    from src.config import load_config

    config = load_config(ROOT / "config" / "settings.yaml", {
        "scraper": {"start_date": "2026-08-07", "end_date": "2026-08-11",
                    "provinces": ["Jawa Barat"]},
        "storage": {"base_dir": str(tmp_path / "data"),
                    "sqlite_path": str(tmp_path / "data" / "db" / "test.db"),
                    "checkpoint_path": str(tmp_path / "data" / "cp.json")},
        "ocr": {"enabled": False},
        # Tests never carry a session: a cookie mode set in settings.yaml
        # would make Pipeline.run() verify it against Instagram.
        "auth": {"mode": "public"},
    })
    return config
