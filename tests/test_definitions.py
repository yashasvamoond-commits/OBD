"""Definition loading + raw-byte decoder tests (shared with JS via vectors.py)."""

import pytest

from obd_shared.definitions import (
    Definitions,
    apply_derived,
    decode_raw,
    decode_status_byte_a,
)
from vectors import DECODE_VECTORS


@pytest.fixture(scope="module")
def defs() -> Definitions:
    return Definitions.load()


def test_loads_expected_pids(defs):
    keys = set(defs.keys)
    # every PID from the requirements is registered
    for required in (
        "rpm", "coolant_c", "speed_kph", "maf_gps", "map_kpa",
        "egr_pct", "egr_error_pct", "stft_pct", "ltft_pct",
        "o2_b1s1_v", "o2_b1s2_v", "rail_pressure_kpa",
    ):
        assert required in keys, required
    assert defs.poll_interval_ms == 2000
    assert defs.derived and defs.derived[0].key == "boost_kpa"


def test_decode_vectors(defs):
    for key, raw, expected in DECODE_VECTORS:
        pid = defs.pid(key)
        assert pid is not None, key
        got = decode_raw(pid, raw)
        assert got == pytest.approx(expected, rel=1e-9), key


def test_decode_short_payload_returns_none(defs):
    pid = defs.pid("rpm")  # needs 2 bytes
    assert decode_raw(pid, b"\x1a") is None
    assert decode_raw(pid, b"") is None


def test_derived_boost(defs):
    reading = {"map_kpa": 181.3}
    apply_derived(defs, reading)
    assert reading["boost_kpa"] == pytest.approx(80.0, abs=1e-6)

    reading = {"map_kpa": None}
    apply_derived(defs, reading)
    assert reading["boost_kpa"] is None


def test_status_byte():
    # MIL on, 2 DTCs
    assert decode_status_byte_a(0x80 | 2) == {"mil": True, "dtc_count": 2}
    assert decode_status_byte_a(0x00) == {"mil": False, "dtc_count": 0}


def test_csv_columns_order(defs):
    cols = defs.csv_columns
    assert cols[:2] == ["timestamp_iso", "epoch_ms"]
    assert "rpm" in cols and "boost_kpa" in cols
    assert cols[-3:] == ["mil", "dtc_count", "dtc_stored"] or cols[-1] == "dtc_pending"
    assert "dtc_pending" in cols
    # no duplicates
    assert len(cols) == len(set(cols))


def test_tdi_notes_present_for_tdi_pids(defs):
    """The user asked for extendable TDI-specific comments on PIDs."""
    for key in ("rail_pressure_kpa", "egr_pct", "stft_pct", "maf_gps"):
        assert defs.pid(key).tdi_note, key
