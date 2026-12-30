#!/usr/bin/env python3
"""Compatibility shim — the entrypoint now lives in ``src/main.py``.

``python scraper.py …`` keeps working exactly as before, and every example in
README.md and config/*.json that says ``python scraper.py`` is still correct.
New code should prefer the explicit form:

    python -m src --province "Jawa Barat" --start-date 2026-08-07

This file exists only so that muscle memory and the committed config comments do
not break. It holds no logic; see ``src/main.py`` for the real CLI, and
``src/cli.py`` for the shared plumbing behind the per-stage entrypoints.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Running this file directly puts THIS directory on sys.path, not the project
# root, so `import src` would fail when invoked from elsewhere as
# `python /path/to/scraper.py`. Anchoring on __file__ makes that work too.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.main import main  # noqa: E402  (import must follow the sys.path fix)

if __name__ == "__main__":
    sys.exit(main())
