# -*- coding: utf-8 -*-
"""Simulated 1.5 TDI vehicle for demos and tests (no car/adapter needed).

Generates a plausible warm-up + drive cycle so the dashboard, unsupported-PID
handling (STFT/LTFT return None like a real diesel) and the Faults tab can be
exercised end-to-end. Used by ``python main.py --demo`` on desktop and by the
unit tests.
"""

from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional

from .definitions import PIDDef
from .session import VehicleAdapter


class SimulatedAdapter(VehicleAdapter):
    """In-memory ECU stand-in implementing the VehicleAdapter interface."""

    def __init__(self, seed_time: Optional[float] = None):
        self._t0 = seed_time if seed_time is not None else time.monotonic()
        self._connected = False

    # -- adapter interface ------------------------------------------------

    def connect(self) -> None:
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def describe(self) -> str:
        return "Simulated 1.5 TDI (demo)"

    def read_pids(self, pids: List[PIDDef]) -> Dict[str, Optional[float]]:
        if not self._connected:
            raise RuntimeError("simulator not connected")
        t = time.monotonic() - self._t0
        out: Dict[str, Optional[float]] = {}
        for pid in pids:
            out[pid.key] = self._value(pid.key, t)
        return out

    def read_status(self) -> Dict[str, Any]:
        return {"mil": True, "dtc_count": 2}

    def read_dtcs(self) -> Dict[str, List[Dict[str, str]]]:
        # A classic TDI fault pair so the Faults tab has something to show.
        return {
            "stored": [
                {"code": "P0401", "description": "Exhaust Gas Recirculation Flow Insufficient Detected"},
                {"code": "P2002", "description": "Particulate Trap Efficiency Below Threshold"},
            ],
            "pending": [
                {"code": "P0299", "description": "Turbo/Super Charger Underboost"},
            ],
        }

    # -- UDS (demo car answers the VW feature-unlock flow) -----------------

    def uds_raw_send(self, cmd: bytes) -> List[str]:
        """Fake ELM327 line sender for ElmUdsLink (demo mode)."""
        self._init_uds()
        text = cmd.decode("ascii", "ignore").strip().upper()
        if text.startswith("AT"):
            return ["OK"]
        if text.startswith("10"):
            return ["728 02 50 " + text[2:4]]
        if text.startswith("3E"):
            return []
        if text.startswith("22") and len(text) >= 6:
            did = int(text[2:6], 16)
            rec = self._uds_records.get(did)
            if rec is None:
                return ["728 03 7F 22 31"]
            resp = bytes([0x62, (did >> 8) & 0xFF, did & 0xFF]) + bytes(rec)
            return ["728 " + " ".join(f"{b:02X}" for b in resp)]
        if text.startswith("2E") and len(text) >= 6:
            did = int(text[2:6], 16)
            data = bytes.fromhex(text[6:])
            self._uds_records[did] = bytearray(data)
            self._uds_writes.append((did, data))
            resp = bytes([0x6E, (did >> 8) & 0xFF, did & 0xFF]) + data
            return ["728 " + " ".join(f"{b:02X}" for b in resp)]
        return ["?"]

    def _init_uds(self) -> None:
        if not hasattr(self, "_uds_records"):
            self._uds_records = {
                0x0600: bytearray.fromhex("410F01"),
                0xF190: bytearray(b"VWZ0Z0T0000001"),
            }
            self._uds_writes = []

    # -- scenario ---------------------------------------------------------

    @staticmethod
    def _phase(t: float) -> Dict[str, float]:
        """120 s loop: warm idle -> cruise -> acceleration -> decel -> idle."""
        p = t % 120.0
        if p < 20:  # warm idle
            return {"rpm": 880, "speed": 0.0, "thr": 0.0, "load": 28}
        if p < 45:  # city cruise
            return {"rpm": 1750, "speed": 55.0, "thr": 22.0, "load": 45}
        if p < 60:  # pull to highway
            return {"rpm": 3100, "speed": 105.0, "thr": 85.0, "load": 88}
        if p < 90:  # highway
            return {"rpm": 2350, "speed": 120.0, "thr": 38.0, "load": 62}
        if p < 105:  # decel
            return {"rpm": 1150, "speed": 60.0, "thr": 0.0, "load": 18}
        return {"rpm": 870, "speed": 0.0, "thr": 0.0, "load": 27}  # idle again

    def _value(self, key: str, t: float) -> Optional[float]:
        ph = self._phase(t)
        jitter = math.sin(t * 2.1) * 0.4  # tiny sensor noise

        # --- unsupported on the 1.5 TDI (exercises dormancy handling) ---
        if key in ("stft_pct", "ltft_pct"):
            return None

        if key == "rpm":
            return round(ph["rpm"] + jitter * 15, 0)
        if key == "speed_kph":
            return round(ph["speed"] + jitter, 1)
        if key == "coolant_c":
            # warm-up curve: 18 °C ambient -> 92 °C operating temp over ~4 min
            warm = min(1.0, t / 240.0)
            return round(18 + 74 * warm + math.sin(t / 30) * 1.5, 1)
        if key == "map_kpa":
            boost = max(0.0, (ph["thr"] / 100.0) * 115 + jitter)
            return round(101.3 + boost, 1)  # ambient at rest
        if key == "maf_gps":
            return round(8 + (ph["rpm"] - 850) / 40.0 * (1 + ph["thr"] / 60.0) + jitter, 2)
        if key == "egr_pct":
            # EGR active on part load, closed at idle/full load
            load = ph["load"]
            egr = 0.0 if ph["thr"] > 70 or load < 30 else min(45.0, (load - 25) * 1.4)
            return round(egr + max(0.0, jitter), 1)
        if key == "egr_error_pct":
            return round(1.5 + math.sin(t / 7) * 2.0, 1)  # small deviation
        if key == "o2_b1s1_v":
            # lambda feedback oscillation on a warm engine
            return round(0.45 + 0.35 * math.sin(t * 3.0), 3)
        if key == "o2_b1s2_v":
            return round(0.62 + 0.03 * math.sin(t * 0.9), 3)
        if key == "load_pct":
            return round(ph["load"] + jitter, 1)
        if key == "iat_c":
            # intercooler outlet: ambient + heat soak, drops when boosting
            boost_cooling = 6 if ph["thr"] > 40 else 0
            return round(32 + (t / 600) * 8 - boost_cooling + jitter, 1)
        if key == "throttle_pct":
            return round(max(0.0, min(100.0, ph["thr"] + jitter)), 1)
        if key == "fuel_level_pct":
            return round(64.0 - (t / 60.0) * 0.4, 1)  # slow drain
        if key == "timing_adv_deg":
            return round(8 + ph["thr"] / 8 + jitter, 1)
        if key == "rail_pressure_kpa":
            # ~300 bar idle -> ~160 bar... kPa: idle 300 000, load 1 650 000
            base = 295_000 + (ph["load"] / 100.0) * 1_350_000
            return round(base + jitter * 4000, 0)

        return None  # unknown key: treat as unsupported
