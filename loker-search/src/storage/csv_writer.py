"""CSV export.

Columns come from :data:`src.models.job_post.OUTPUT_FIELDS`, so the CSV never
drifts from the model. List fields are joined with ``" | "`` and
``contact_information`` is JSON-encoded (see ``JobPost.to_row``).

Written with a UTF-8 BOM so Excel on Windows opens Indonesian text correctly —
without it, "Kualifikasi: min. SMA/SMK" renders as mojibake.
"""

from __future__ import annotations

import csv
import logging
from pathlib import Path
from typing import Iterable

from ..models.job_post import OUTPUT_FIELDS, JobPost

log = logging.getLogger(__name__)


class CSVWriter:
    def __init__(self, path: str | Path, enabled: bool = True, truncate: bool = False):
        self.enabled = enabled
        self.path = Path(path)
        self.count = 0
        self._header_written = False
        if enabled:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if truncate and self.path.exists():
                self.path.unlink()
            self._header_written = self.path.exists() and self.path.stat().st_size > 0

    def write_many(self, posts: Iterable[JobPost]) -> int:
        if not self.enabled:
            return 0
        rows = [p.to_row() for p in posts]
        if not rows:
            return 0

        mode = "a" if self._header_written else "w"
        encoding = "utf-8" if self._header_written else "utf-8-sig"
        try:
            with self.path.open(mode, encoding=encoding, newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=OUTPUT_FIELDS, extrasaction="ignore")
                if not self._header_written:
                    writer.writeheader()
                    self._header_written = True
                for row in rows:
                    writer.writerow({k: _flatten(row.get(k)) for k in OUTPUT_FIELDS})
        except OSError as exc:
            log.error("CSV write failed (%s): %s", self.path, exc)
            return 0

        self.count += len(rows)
        return len(rows)

    def write(self, post: JobPost) -> None:
        self.write_many([post])


def _flatten(value: object) -> object:
    """Keep newlines out of CSV cells — they break naive downstream parsers."""
    if isinstance(value, str):
        return value.replace("\r\n", " ⏎ ").replace("\n", " ⏎ ").replace("\r", " ")
    if isinstance(value, bool):
        return int(value)
    return value
