"""Loads the JSON config files under config/ into plain dicts. No YAML, no
magic -- config/settings.json, config/locations.json, config/keywords.json,
config/username_patterns.json are the single source of truth.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"


def _load(name: str) -> dict:
    return json.loads((CONFIG_DIR / name).read_text(encoding="utf-8"))


class Config:
    def __init__(self) -> None:
        self.settings = _load("settings.json")
        self.locations = _load("locations.json")
        self.keywords = _load("keywords.json")
        self.patterns = _load("username_patterns.json")["patterns"]

    def province(self, name: str) -> dict | None:
        for p in self.locations["provinces"]:
            if p["name"].lower() == name.lower():
                return p
        return None

    def province_names(self) -> list[str]:
        return [p["name"] for p in self.locations["provinces"]]

    def path(self, *parts: str) -> Path:
        return ROOT.joinpath(*parts)


def load_config() -> Config:
    return Config()
