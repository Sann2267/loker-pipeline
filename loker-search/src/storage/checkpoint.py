"""Checkpoint / resume.

A run over all 38 provinces is long, and the failure that interrupts it is
usually external (network drop, rate limit, Ctrl-C). The checkpoint records
which ``(province, account)`` pairs have been completed, keyed by a signature of
the run parameters, so a resumed run skips finished work instead of re-fetching.

The signature includes the date window and province list: change either, and the
old checkpoint no longer applies and is ignored rather than silently reused.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)


class Checkpoint:
    def __init__(self, path: str | Path, enabled: bool = True):
        self.enabled = enabled
        self.path = Path(path)
        self.state: dict[str, Any] = {"signature": None, "completed": [], "updated_at": None}
        self._completed: set[str] = set()
        if enabled:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    # -- signature -----------------------------------------------------------
    @staticmethod
    def signature(provinces: list[str], start_date: str, end_date: str) -> str:
        payload = json.dumps(
            {"provinces": sorted(provinces), "start": start_date, "end": end_date},
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode()).hexdigest()[:16]

    # -- lifecycle -----------------------------------------------------------
    def load(self, signature: str) -> bool:
        """Load a checkpoint if it matches ``signature``. Returns True if resumed."""
        if not self.enabled or not self.path.is_file():
            self.state["signature"] = signature
            return False
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("checkpoint unreadable (%s) — starting fresh", exc)
            self.state["signature"] = signature
            return False

        if data.get("signature") != signature:
            log.info("checkpoint is for a different run (province list or date range changed) — starting fresh")
            self.state = {"signature": signature, "completed": [], "updated_at": None}
            return False

        self.state = data
        self._completed = set(data.get("completed", []))
        log.info("resuming from checkpoint: %d account(s) already completed", len(self._completed))
        return bool(self._completed)

    def is_done(self, province: str, account: str) -> bool:
        return self.enabled and self._key(province, account) in self._completed

    def mark_done(self, province: str, account: str) -> None:
        if not self.enabled:
            return
        self._completed.add(self._key(province, account))
        self.state["completed"] = sorted(self._completed)
        self.state["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._flush()

    def clear(self) -> None:
        self._completed.clear()
        self.state["completed"] = []
        if self.enabled and self.path.is_file():
            try:
                self.path.unlink()
            except OSError as exc:
                log.warning("could not remove checkpoint: %s", exc)

    def _flush(self) -> None:
        try:
            self.path.write_text(json.dumps(self.state, indent=2), encoding="utf-8")
        except OSError as exc:
            # Losing a checkpoint costs time, not data — never fail the run for it.
            log.warning("could not write checkpoint %s: %s", self.path, exc)

    @staticmethod
    def _key(province: str, account: str) -> str:
        return f"{province}::{account.lower()}"

    @property
    def completed_count(self) -> int:
        return len(self._completed)

    def completed_for(self, province: str) -> set[str]:
        prefix = f"{province}::"
        return {k[len(prefix):] for k in self._completed if k.startswith(prefix)}


def default_checkpoint(cfg: Any) -> Optional[Checkpoint]:
    storage = cfg.storage
    return Checkpoint(
        cfg.path(storage.get("checkpoint_path", "data/checkpoints/state.json")),
        enabled=bool(storage.get("checkpoint", True)),
    )
