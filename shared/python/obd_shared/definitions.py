# -*- coding: utf-8 -*-
"""OBD-II PID definitions and raw-byte decoders shared across the project.

The canonical data lives in ``shared/definitions/pids.json`` - the *same file*
the iOS web app fetches, so both platforms decode identical PIDs with
identical scaling. This module implements the decoder functions declared in
that JSON (``fn: linear | percent | percent_centered``).

TDI-specific notes for every PID are stored in the JSON (``tdi_note``) and are
shown in the UIs; extend the car's PID list there, not here.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Definition loading
# ---------------------------------------------------------------------------

# Locations checked (in order) for pids.json / dtc_descriptions.json.
# 1) $OBD_DEFINITIONS_DIR                      (tests / custom installs)
# 2) <package>/data/                           (APK build: tools/sync_shared.py)
# 3) repo layout: shared/definitions/          (running from a git checkout)
# 4) current working directory variants
def _candidate_dirs() -> List[Path]:
    dirs: List[Path] = []
    env = os.environ.get("OBD_DEFINITIONS_DIR")
    if env:
        dirs.append(Path(env))
    pkg = Path(__file__).resolve().parent
    dirs.append(pkg / "data")
    # shared/python/obd_shared -> repo root is four levels up
    repo = pkg.parent.parent.parent
    dirs.append(repo / "shared" / "definitions")
    cwd = Path.cwd()
    dirs.append(cwd / "shared" / "definitions")
    dirs.append(cwd)
    return dirs


def _find_definitions_file(name: str) -> Path:
    for d in _candidate_dirs():
        p = d / name
        if p.is_file():
            return p
    raise FileNotFoundError(
        f"{name} not found. Looked in: "
        + ", ".join(str(d) for d in _candidate_dirs())
    )


@dataclass(frozen=True)
class PIDDef:
    """One live-data PID from pids.json."""

    key: str
    mode: int
    pid: int
    label: str
    unit: str
    data_bytes: int
    decoder: Dict[str, Any]
    group: str = "misc"
    hero: bool = False
    tdi_note: str = ""

    @classmethod
    def from_json(cls, raw: Dict[str, Any]) -> "PIDDef":
        return cls(
            key=raw["key"],
            mode=int(raw["mode"]),
            pid=int(raw["pid"], 16),
            label=raw["label"],
            unit=raw.get("unit", ""),
            data_bytes=int(raw.get("data_bytes", 1)),
            decoder=raw["decoder"],
            group=raw.get("group", "misc"),
            hero=bool(raw.get("hero", False)),
            tdi_note=raw.get("tdi_note", ""),
        )


@dataclass(frozen=True)
class DerivedDef:
    """A value computed from other PIDs (e.g. turbo boost = MAP - ambient)."""

    key: str
    source: str
    fn: str
    ambient_kpa: float = 101.3
    label: str = ""
    unit: str = ""
    tdi_note: str = ""


@dataclass
class Definitions:
    """Parsed contents of pids.json."""

    vehicle: Dict[str, Any] = field(default_factory=dict)
    pids: List[PIDDef] = field(default_factory=list)
    derived: List[DerivedDef] = field(default_factory=list)
    poll_interval_ms: int = 2000
    dtc_refresh_polls: int = 15
    status: Dict[str, Any] = field(default_factory=dict)
    dtc_modes: Dict[str, Any] = field(default_factory=dict)

    def pid(self, key: str) -> Optional[PIDDef]:
        for p in self.pids:
            if p.key == key:
                return p
        return None

    @property
    def keys(self) -> List[str]:
        return [p.key for p in self.pids]

    @property
    def csv_columns(self) -> List[str]:
        """Column order for CSV logging (timestamp + PIDs + derived + DTCs)."""
        cols = ["timestamp_iso", "epoch_ms"]
        cols += self.keys
        cols += [d.key for d in self.derived]
        cols += ["mil", "dtc_count", "dtc_stored", "dtc_pending"]
        return cols

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "Definitions":
        path = path or _find_definitions_file("pids.json")
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        defs = cls(
            vehicle=raw.get("vehicle", {}),
            pids=[PIDDef.from_json(p) for p in raw.get("pids", [])],
            derived=[
                DerivedDef(
                    key=d["key"],
                    source=d["source"],
                    fn=d["fn"],
                    ambient_kpa=float(d.get("ambient_kpa", 101.3)),
                    label=d.get("label", d["key"]),
                    unit=d.get("unit", ""),
                    tdi_note=d.get("tdi_note", ""),
                )
                for d in raw.get("derived", [])
            ],
            poll_interval_ms=int(raw.get("poll_interval_ms", 2000)),
            dtc_refresh_polls=int(raw.get("dtc_refresh_polls", 15)),
            status=raw.get("status", {}),
            dtc_modes=raw.get("dtc_modes", {}),
        )
        logger.debug("loaded %d PIDs from %s", len(defs.pids), path)
        return defs


# ---------------------------------------------------------------------------
# Decoders - mirror obd_web/js/core.js decodeRaw()
# ---------------------------------------------------------------------------

def decode_raw(pid: PIDDef, data: bytes) -> Optional[float]:
    """Decode the data bytes of a mode-01 response payload.

    ``data`` is everything after the echoed ``<mode+0x40> <pid>`` bytes,
    i.e. for ``41 0C 1A F8`` with pid 0x0C, ``data == b'\\x1a\\xf8'``.
    Returns None when the payload is too short for the decoder.
    """
    if not data:
        return None
    dec = pid.decoder
    fn = dec.get("fn")

    if fn == "percent":
        return data[0] * 100.0 / 255.0

    if fn == "percent_centered":
        # SAE J1979: (A - 128) * 100 / 128  -> -100 % .. +99.2 %
        return (data[0] - 128) * 100.0 / 128.0

    if fn == "linear":
        src = dec.get("src", "a")
        if src == "ab":
            if len(data) < 2:
                return None
            raw_val = data[0] * 256 + data[1]
        else:
            raw_val = data[0]
        return raw_val * float(dec.get("scale", 1.0)) + float(dec.get("offset", 0.0))

    logger.warning("unknown decoder fn %r for PID %s", fn, pid.key)
    return None


def apply_derived(defs: Definitions, reading: Dict[str, Optional[float]]) -> Dict[str, Optional[float]]:
    """Compute derived values (turbo boost gauge) in place and return the dict."""
    for d in defs.derived:
        base = reading.get(d.source)
        if base is None:
            reading[d.key] = None
        elif d.fn == "map_minus_ambient":
            reading[d.key] = round(base - d.ambient_kpa, 2)
        else:
            logger.warning("unknown derived fn %r", d.fn)
            reading[d.key] = None
    return reading


def decode_status_byte_a(byte_a: int) -> Dict[str, Any]:
    """Decode PID 0x01 byte A: bit 7 = MIL on, bits 0-6 = DTC count."""
    return {"mil": bool(byte_a & 0x80), "dtc_count": byte_a & 0x7F}
