# -*- coding: utf-8 -*-
"""Timestamped CSV logging for live OBD data.

Mirrors ``obd_web/js/csv.js`` (browser download export) - same columns, same
empty-cell convention for unsupported PIDs, so logs from either platform can
be analysed together in pandas/Excel.
"""

from __future__ import annotations

import csv
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)


class CSVLogger:
    """Append-only CSV writer with a fixed header and periodic flushing.

    Thread-safe: written from the session polling thread, closed from the UI
    thread.
    """

    def __init__(self, path: Path, columns: Iterable[str], flush_every: int = 10):
        self.path = Path(path)
        self.columns: List[str] = list(columns)
        self._flush_every = max(1, flush_every)
        self._rows_since_flush = 0
        self._lock = threading.Lock()
        self._fh = None
        self._writer: Optional[csv.DictWriter] = None
        self.rows_written = 0

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "w", newline="", encoding="utf-8")  # noqa: SIM115
        self._writer = csv.DictWriter(
            self._fh, fieldnames=self.columns, extrasaction="ignore"
        )
        self._writer.writeheader()
        self._fh.flush()
        logger.info("CSV log opened: %s", self.path)

    def append(self, row: Dict[str, Any]) -> None:
        """Write one row. Missing keys become empty cells (unsupported PIDs)."""
        with self._lock:
            if self._writer is None:
                return
            normalised = {k: _cell(row.get(k)) for k in self.columns}
            self._writer.writerow(normalised)
            self.rows_written += 1
            self._rows_since_flush += 1
            if self._rows_since_flush >= self._flush_every:
                self._fh.flush()
                self._rows_since_flush = 0

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                self._fh.flush()
                self._fh.close()
                self._fh = None
                self._writer = None
                logger.info("CSV log closed after %d rows: %s", self.rows_written, self.path)

    # context-manager sugar for tests
    def __enter__(self) -> "CSVLogger":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float):
        # keep CSV readable: max 4 decimals is plenty for OBD signals
        return f"{value:.4f}".rstrip("0").rstrip(".")
    return value


def make_log_path(directory: Path, prefix: str = "obd_log") -> Path:
    """``obd_log_20261217_183000.csv`` in the given directory."""
    stamp = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S")
    return Path(directory) / f"{prefix}_{stamp}.csv"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def epoch_ms() -> int:
    return int(time.time() * 1000)
