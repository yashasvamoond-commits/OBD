"""CSV logger tests."""

import csv

from obd_shared.csv_logger import CSVLogger


def test_header_and_rows(tmp_path):
    path = tmp_path / "log.csv"
    cols = ["timestamp_iso", "epoch_ms", "rpm", "coolant_c", "mil", "dtc_stored"]
    with CSVLogger(path, cols) as log:
        log.append({"timestamp_iso": "t1", "epoch_ms": 1, "rpm": 900.0, "coolant_c": 88.5, "mil": False})
        log.append({"timestamp_iso": "t2", "epoch_ms": 2, "rpm": None, "coolant_c": 89.0, "mil": True,
                    "dtc_stored": "P0401: EGR", "extra": "ignored"})
        assert log.rows_written == 2

    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2
    assert rows[0]["rpm"] == "900"
    assert rows[0]["mil"] == "0"
    # unsupported PID -> empty cell, not "None"
    assert rows[1]["rpm"] == ""
    assert rows[1]["dtc_stored"] == "P0401: EGR"
    assert "extra" not in rows[0]


def test_close_idempotent(tmp_path):
    log = CSVLogger(tmp_path / "l.csv", ["a"])
    log.append({"a": 1})
    log.close()
    log.close()  # must not raise
    assert log.rows_written == 1
