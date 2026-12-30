"""Makes ``python -m src`` run the pipeline entrypoint."""

from __future__ import annotations

import sys

from .main import main

if __name__ == "__main__":
    sys.exit(main())
