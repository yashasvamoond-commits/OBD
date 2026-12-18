"""Session engine tests with a scripted fake adapter.

Covers: connect flow, polling cadence, unsupported-PID dormancy, reconnect
after link loss, DTC/status callbacks and CSV logging.
"""

import threading
import time

import pytest

from obd_shared.definitions import Definitions, PIDDef
from obd_shared.session import AdapterError, OBDSession, SessionState, VehicleAdapter


def _pid(key, mode=1, pid="0C", **kw):
    return PIDDef(
        key=key, mode=mode, pid=int(pid, 16), label=key, unit="u",
        data_bytes=2, decoder={"fn": "linear", "scale": 1, "offset": 0, "src": "a"},
        **kw,
    )


class FakeAdapter(VehicleAdapter):
    """Scriptable adapter: per-key value callables + optional link failures."""

    def __init__(self):
        self.connect_calls = 0
        self.fail_connect_times = 0
        self.fail_read_after = None  # one-shot: poll index after which read raises
        self.values = {"rpm": lambda i: 900.0 + i, "coolant_c": lambda i: 88.0}
        self.read_count = 0
        self._connected = False

    def connect(self):
        if self.fail_connect_times > 0:
            self.fail_connect_times -= 1
            raise AdapterError("no adapter")
        self.connect_calls += 1
        self._connected = True

    def disconnect(self):
        self._connected = False

    @property
    def connected(self):
        return self._connected

    @property
    def describe(self):
        return "fake"

    def read_pids(self, pids):
        if not self._connected:
            raise AdapterError("link down")
        if self.fail_read_after is not None and self.read_count >= self.fail_read_after:
            self.fail_read_after = None  # one-shot fault, next cycle recovers
            raise AdapterError("link lost")
        self.read_count += 1
        out = {}
        for p in pids:
            fn = self.values.get(p.key)
            out[p.key] = fn(self.read_count) if fn else None
        return out

    def read_status(self):
        return {"mil": True, "dtc_count": 1}

    def read_dtcs(self):
        return {"stored": [{"code": "P0401", "description": "EGR"}], "pending": []}


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def defs():
    # tiny 2-PID definitions set for fast tests
    d = Definitions()
    d.pids = [_pid("rpm"), _pid("coolant_c", pid="05")]
    d.poll_interval_ms = 10
    return d


def test_connect_poll_and_callbacks(defs):
    adapter = FakeAdapter()
    states, readings, dtcs, errors = [], [], [], []

    session = OBDSession(
        adapter, defs,
        on_state=states.append,
        on_reading=lambda r, m: readings.append(r),
        on_dtcs=dtcs.append,
        on_error=errors.append,
        poll_interval=0.01,
    )
    session.start()
    assert _wait(lambda: len(readings) >= 3)
    session.stop()

    assert adapter.connect_calls == 1
    assert states[0] == SessionState.CONNECTING
    assert SessionState.CONNECTED in states
    assert states[-1] == SessionState.DISCONNECTED
    r = readings[0]
    assert r["rpm"] is not None and r["coolant_c"] == 88.0
    assert r["mil"] is True and r["dtc_count"] == 1
    assert "boost_kpa" not in r  # no map_kpa in this tiny defs set -> nothing derived
    assert dtcs and dtcs[0]["stored"][0]["code"] == "P0401"
    assert errors == []
    assert not session.running


def test_unsupported_pid_goes_dormant(defs):
    adapter = FakeAdapter()
    defs.pids.append(_pid("ghost", pid="99"))  # nobody ever answers this key
    seen = []
    session = OBDSession(adapter, defs, on_reading=lambda r, m: seen.append((r, m)),
                         poll_interval=0.01)
    session.start()
    # after 3 misses the key must be flagged as unsupported...
    assert _wait(lambda: any("ghost" in m.get("unsupported", []) for _, m in seen))
    # ...and from the next cycle on it is no longer probed
    assert _wait(lambda: any(
        "ghost" in m.get("unsupported", []) and "ghost" not in m.get("probed", [])
        for _, m in seen
    ))
    session.stop()
    # its value column stays blank rather than stale
    assert seen[-1][0]["ghost"] is None


def test_reconnect_after_link_loss(defs):
    adapter = FakeAdapter()
    adapter.fail_read_after = 3  # third read blows up
    states, readings, errors = [], [], []
    session = OBDSession(adapter, defs, on_state=states.append,
                         on_reading=lambda r, m: readings.append(r),
                         on_error=errors.append, poll_interval=0.01)
    session.start()
    assert _wait(lambda: SessionState.RECONNECTING in states and adapter.connect_calls >= 2)
    assert _wait(lambda: len(readings) > 3)  # data flows again after reconnect
    session.stop()
    assert any("link lost" in e for e in errors)
    # connect succeeded again after the failure
    assert adapter.connect_calls >= 2


def test_backoff_when_adapter_missing(defs):
    adapter = FakeAdapter()
    adapter.fail_connect_times = 1  # first attempt fails, backoff, then succeeds
    states = []
    session = OBDSession(adapter, defs, on_state=states.append, poll_interval=0.01)
    session.start()
    assert _wait(lambda: SessionState.RECONNECTING in states, timeout=3)
    assert _wait(lambda: SessionState.CONNECTED in states, timeout=6)  # after backoff
    session.stop()


def test_csv_logging_via_session(defs, tmp_path):
    adapter = FakeAdapter()
    session = OBDSession(adapter, defs, poll_interval=0.01)
    path = session.start_logging(tmp_path)
    session.start()
    assert _wait(lambda: session.log_rows >= 3)
    session.stop()
    stopped = session.stop_logging()
    assert stopped == path and path.exists()
    text = path.read_text(encoding="utf-8")
    header, *rows = text.strip().splitlines()
    assert "timestamp_iso" in header and "rpm" in header and "dtc_stored" in header
    assert len(rows) >= 3
    assert "P0401" in text  # DTC snapshot made it into the log
