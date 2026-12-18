# -*- coding: utf-8 -*-
"""Transport-agnostic live-data session engine.

This is the heart shared (by design, mirrored in ``obd_web/js/session.js``)
by every platform:

* connect / auto-reconnect with exponential backoff
* poll loop at the dashboard interval (default 2 s)
* per-PID unsupported handling: a PID that answers "NO DATA"/fails 3x in a
  row is *dormant* for 60 s instead of being hammered every cycle, then
  re-probed (ECUs sometimes start answering after warm-up)
* periodic status (MIL/DTC count) and stored/pending DTC refresh
* optional timestamped CSV logging

The actual byte-shuttling lives behind :class:`VehicleAdapter`, so the same
engine drives python-OBD over Bluetooth on Android and the simulator in tests.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .csv_logger import CSVLogger, epoch_ms, make_log_path, now_iso
from .definitions import Definitions, PIDDef, apply_derived

logger = logging.getLogger(__name__)


class AdapterError(Exception):
    """Raised by adapters for connect/transport failures."""


class SessionState(str, Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"


class VehicleAdapter:
    """Interface every platform adapter implements.

    All methods run on the session worker thread; they may block.
    """

    def connect(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def disconnect(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    @property
    def connected(self) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    @property
    def describe(self) -> str:
        """Human-readable transport info for the status bar."""
        return self.__class__.__name__

    def read_pids(self, pids: List[PIDDef]) -> Dict[str, Optional[float]]:
        """Return {key: value|None} - None = unsupported / no data this cycle."""
        raise NotImplementedError  # pragma: no cover

    def read_status(self) -> Dict[str, Any]:
        """Return {'mil': bool, 'dtc_count': int} or {} if unsupported."""
        return {}

    def read_dtcs(self) -> Dict[str, List[Dict[str, str]]]:
        """Return {'stored': [...], 'pending': [...]} entries with descriptions."""
        return {"stored": [], "pending": []}


# Callbacks receive plain data and are invoked on the session worker thread.
OnState = Callable[[SessionState], None]
OnReading = Callable[[Dict[str, Any], Dict[str, Any]], None]
OnDtcs = Callable[[Dict[str, List[Dict[str, str]]]], None]
OnError = Callable[[str], None]


@dataclass
class _PidHealth:
    misses: int = 0
    dormant_until: float = 0.0


class OBDSession:
    """Owns the polling thread, reconnect policy, health tracking and logging."""

    MISS_THRESHOLD = 3          # consecutive nulls before a PID goes dormant
    DORMANT_SECONDS = 60.0      # ...and how long it sleeps before re-probe
    MAX_BACKOFF = 30.0

    def __init__(
        self,
        adapter: VehicleAdapter,
        defs: Definitions,
        on_state: Optional[OnState] = None,
        on_reading: Optional[OnReading] = None,
        on_dtcs: Optional[OnDtcs] = None,
        on_error: Optional[OnError] = None,
        poll_interval: Optional[float] = None,
    ):
        self.adapter = adapter
        self.defs = defs
        self.on_state = on_state
        self.on_reading = on_reading
        self.on_dtcs = on_dtcs
        self.on_error = on_error
        self.poll_interval = poll_interval or defs.poll_interval_ms / 1000.0

        self.state = SessionState.DISCONNECTED
        self.last_reading: Dict[str, Any] = {}
        self.last_status: Dict[str, Any] = {}
        self.last_dtcs: Dict[str, List[Dict[str, str]]] = {"stored": [], "pending": []}
        self.unsupported_keys: set = set()

        self._thread: Optional[threading.Thread] = None
        self._stop_evt = threading.Event()
        self._logger: Optional[CSVLogger] = None
        self._logger_lock = threading.Lock()
        self._health: Dict[str, _PidHealth] = {}
        self._poll_count = 0

    # -- lifecycle ---------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(
            target=self._run, name="obd-session", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_evt.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=timeout)
        self._thread = None
        try:
            self.adapter.disconnect()
        except Exception:  # noqa: BLE001 - best effort
            logger.debug("adapter disconnect raised", exc_info=True)
        self._set_state(SessionState.DISCONNECTED)

    # -- CSV logging ------------------------------------------------------

    @property
    def logging_active(self) -> bool:
        with self._logger_lock:
            return self._logger is not None

    @property
    def log_path(self) -> Optional[Path]:
        with self._logger_lock:
            return self._logger.path if self._logger else None

    @property
    def log_rows(self) -> int:
        with self._logger_lock:
            return self._logger.rows_written if self._logger else 0

    def start_logging(self, directory: Optional[Path] = None) -> Path:
        with self._logger_lock:
            if self._logger is not None:
                return self._logger.path
            directory = Path(directory or Path.cwd())
            path = make_log_path(directory)
            self._logger = CSVLogger(path, self.defs.csv_columns)
            return path

    def stop_logging(self) -> Optional[Path]:
        with self._logger_lock:
            if self._logger is None:
                return None
            path = self._logger.path
            self._logger.close()
            self._logger = None
            return path

    # -- worker thread ----------------------------------------------------

    def _set_state(self, state: SessionState) -> None:
        if state == self.state:
            return
        self.state = state
        if self.on_state:
            try:
                self.on_state(state)
            except Exception:  # noqa: BLE001 - UI callback must not kill the loop
                logger.exception("on_state callback failed")

    def _emit_error(self, msg: str) -> None:
        logger.error(msg)
        if self.on_error:
            try:
                self.on_error(msg)
            except Exception:  # noqa: BLE001
                logger.exception("on_error callback failed")

    def _run(self) -> None:
        backoff = 2.0
        while not self._stop_evt.is_set():
            # --- connection management ---
            if not self.adapter.connected:
                self._set_state(
                    SessionState.CONNECTING
                    if self.state == SessionState.DISCONNECTED
                    else SessionState.RECONNECTING
                )
                try:
                    self.adapter.connect()
                    backoff = 2.0
                    self._health.clear()
                    self._poll_count = 0
                    self.unsupported_keys.clear()
                    self._set_state(SessionState.CONNECTED)
                    self._refresh_dtcs()  # codes first, before live data
                    self._refresh_status()
                except AdapterError as exc:
                    self._emit_error(f"connection failed: {exc}")
                    self._set_state(SessionState.RECONNECTING)
                    if self._stop_evt.wait(backoff):
                        break
                    backoff = min(backoff * 2, self.MAX_BACKOFF)
                    continue

            # --- one poll cycle ---
            try:
                reading, meta = self._poll_once()
                self._log_row(reading)
                if self.on_reading:
                    try:
                        self.on_reading(reading, meta)
                    except Exception:  # noqa: BLE001
                        logger.exception("on_reading callback failed")
            except AdapterError as exc:
                self._emit_error(f"link lost: {exc}")
                try:
                    self.adapter.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                self._set_state(SessionState.RECONNECTING)
                if self._stop_evt.wait(backoff):
                    break
                backoff = min(backoff * 2, self.MAX_BACKOFF)
                continue

            if self._stop_evt.wait(self.poll_interval):
                break

    # -- polling ----------------------------------------------------------

    def _active_pids(self) -> List[PIDDef]:
        now = time.monotonic()
        active = []
        for pid in self.defs.pids:
            health = self._health.get(pid.key)
            if health and health.dormant_until > now:
                continue
            active.append(pid)
        return active

    def _poll_once(self) -> tuple:
        self._poll_count += 1
        active = self._active_pids()
        values = self.adapter.read_pids(active) if active else {}

        now = time.monotonic()
        unsupported_now = set()
        for pid in active:
            value = values.get(pid.key)
            health = self._health.setdefault(pid.key, _PidHealth())
            if value is None:
                health.misses += 1
                if health.misses >= self.MISS_THRESHOLD:
                    health.dormant_until = now + self.DORMANT_SECONDS
                    unsupported_now.add(pid.key)
            else:
                health.misses = 0
                self.unsupported_keys.discard(pid.key)

        # keys currently dormant (either just now or from an earlier cycle)
        self.unsupported_keys = {
            k for k, h in self._health.items() if h.dormant_until > now
        }

        reading: Dict[str, Any] = {"timestamp_iso": now_iso(), "epoch_ms": epoch_ms()}
        for pid in self.defs.pids:
            if pid.key in values:
                reading[pid.key] = values[pid.key]
            elif pid.key in self.unsupported_keys:
                reading[pid.key] = None  # known unsupported -> blank, no stale data
            else:
                # resting between probes (dormant re-probe pending) -> keep last value
                reading[pid.key] = self.last_reading.get(pid.key)

        apply_derived(self.defs, reading)

        meta = {
            "poll": self._poll_count,
            "unsupported": sorted(self.unsupported_keys),
            "dormant_now": sorted(unsupported_now),
            "probed": [p.key for p in active],
        }

        # status + DTC refresh on a slower cadence (extra CAN traffic)
        if self._poll_count == 1 or self._poll_count % 5 == 0:
            self._refresh_status()
        reading["mil"] = self.last_status.get("mil")
        reading["dtc_count"] = self.last_status.get("dtc_count")
        if self._poll_count == 1 or self._poll_count % max(1, self.defs.dtc_refresh_polls) == 0:
            self._refresh_dtcs()

        self.last_reading = reading
        return reading, meta

    def _refresh_status(self) -> None:
        try:
            status = self.adapter.read_status()
            if status:
                self.last_status = status
        except AdapterError:
            raise
        except Exception:  # noqa: BLE001 - status is non-critical
            logger.debug("status read failed", exc_info=True)

    def _refresh_dtcs(self) -> None:
        try:
            report = self.adapter.read_dtcs()
        except AdapterError:
            raise
        except Exception:  # noqa: BLE001 - DTC read is non-critical
            logger.debug("DTC read failed", exc_info=True)
            return
        self.last_dtcs = report
        if self.on_dtcs:
            try:
                self.on_dtcs(report)
            except Exception:  # noqa: BLE001
                logger.exception("on_dtcs callback failed")

    def _log_row(self, reading: Dict[str, Any]) -> None:
        with self._logger_lock:
            log = self._logger
            if log is None:
                return
            row = dict(reading)
            row["mil"] = self.last_status.get("mil")
            row["dtc_count"] = self.last_status.get("dtc_count")
            row["dtc_stored"] = "; ".join(
                e["code"] for e in self.last_dtcs.get("stored", [])
            )
            row["dtc_pending"] = "; ".join(
                e["code"] for e in self.last_dtcs.get("pending", [])
            )
            log.append(row)
