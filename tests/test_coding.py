"""Stage -> tune -> deploy -> rollback workflow tests with a fake module."""

from __future__ import annotations

import pytest

from obd_shared.coding import (
    Catalog,
    RiskViolation,
    StageError,
    StageManager,
    TuneStore,
    apply_bit_change,
    apply_enum_change,
    diff_hex,
    load_catalog,
)
from obd_shared.uds import ElmUdsLink, UdsClient, hex_to_bytes
from obd_shared.simulator import SimulatedAdapter


# -- fake module -----------------------------------------------------------

class FakeModule:
    """In-memory DID store behaving like one ECU."""

    def __init__(self, records: dict):
        self.records = {k: bytearray(v) for k, v in records.items()}
        self.writes = []
        self.reject_writes = False
        self.session_calls = 0

    def exchange_for(self, req_id: str):
        def exchange(payload: str) -> str:
            return self.handle(payload)
        return exchange

    def handle(self, payload: str) -> str:
        if payload.startswith("10"):
            self.session_calls += 1
            return "728 02 50 " + payload[2:] + "\r\n>"
        if payload.startswith("3E"):
            return ""
        if payload.startswith("22"):
            did = int(payload[2:6], 16)
            if did not in self.records:
                return "728 03 7F 22 31\r\n>"
            rec = bytes(self.records[did])
            resp = bytes([0x62, did >> 8, did & 0xFF]) + rec
            return "728 " + " ".join(f"{b:02X}" for b in resp) + "\r\n>"
        if payload.startswith("2E"):
            did = int(payload[2:6], 16)
            data = hex_to_bytes(payload[6:])
            if self.reject_writes:
                return "728 03 7F 2E 33\r\n>"
            self.writes.append((did, bytes(data)))
            self.records[did] = bytearray(data)
            resp = bytes([0x6E, did >> 8, did & 0xFF]) + data
            return "728 " + " ".join(f"{b:02X}" for b in resp) + "\r\n>"
        return "?"


# -- fixtures --------------------------------------------------------------

@pytest.fixture()
def store(tmp_path):
    return TuneStore(tmp_path / "vw_tunes")


@pytest.fixture()
def catalog():
    return Catalog(load_catalog())


@pytest.fixture()
def fake():
    # 0x0600 long coding record on module 0x17: Byte0=0x41, Byte1=0x0F
    return FakeModule({0x0600: bytes.fromhex("410F01"), 0xF190: b"VWZ000000000001"})


@pytest.fixture()
def manager(catalog, store, fake):
    def factory(module_id: str) -> UdsClient:
        return UdsClient(fake.exchange_for("720"), name=module_id)
    return StageManager(catalog, store, factory)


# -- pure byte math --------------------------------------------------------

def test_apply_bit_change_sets_and_clears():
    orig = bytes.fromhex("410F01")
    # 0x0F = 0000_1111 already has bit0 set -> setting is a no-op
    assert apply_bit_change(orig, 1, 0, True) == bytes.fromhex("410F01")
    clear = apply_bit_change(orig, 1, 0, False)
    assert clear == bytes.fromhex("410E01")
    set2 = apply_bit_change(clear, 1, 0, True)
    assert set2 == orig


def test_apply_bit_change_range_errors():
    with pytest.raises(StageError):
        apply_bit_change(b"\x01", 5, 0, True)
    with pytest.raises(StageError):
        apply_bit_change(b"\x01", 0, 9, True)


def test_apply_enum_change():
    orig = bytes.fromhex("0000")
    assert apply_enum_change(orig, {"offset": 1, "width": 1}, 1) == bytes.fromhex("0001")
    with pytest.raises(StageError):
        apply_enum_change(orig, {"offset": 1, "width": 1}, 256)


def test_diff_hex():
    assert diff_hex(b"\x41\x0F", b"\x41\x0E") == "410F -> 410E"
    assert "no change" in diff_hex(b"\x01", b"\x01")


# -- catalog ---------------------------------------------------------------

def test_catalog_loads_with_polo_features(catalog):
    keys = {f["key"] for f in catalog.features}
    assert "cluster_needle_sweep" in keys
    assert "engine_power_tune" in keys
    assert catalog.feature("engine_power_tune")["tier"] == "restricted"
    assert any(m["id"] == "0x17" for m in catalog.modules)


def test_catalog_groups_by_tier(catalog):
    groups = catalog.features_by_tier()
    assert any(f["key"] == "odometer_adjust" for f in groups["restricted"])
    assert any(f["key"] == "cluster_needle_sweep" for f in groups["safe"])


# -- risk gates ------------------------------------------------------------

def test_restricted_feature_cannot_stage(manager):
    with pytest.raises(RiskViolation):
        manager.stage("engine_power_tune")


def test_read_only_feature_cannot_stage(manager):
    with pytest.raises(RiskViolation):
        manager.stage("read_vin")


def test_missing_did_raises_helpful_error(manager, tmp_path):
    # channel path of needle sweep has did=null and no override yet
    with pytest.raises(StageError) as ei:
        manager.stage("cluster_needle_sweep", path_index=1)
    assert "DID not set" in str(ei.value)


# -- stage/tune/deploy/rollback happy path --------------------------------

def test_full_cycle_bit_feature(manager, store, fake):
    # stage (record 410F01)
    p = manager.stage("cluster_needle_sweep", path_index=0)
    assert p.original_hex == "410F01"
    assert p.did == 0x0600

    # tune: clear byte1 bit0 (0x0F -> 0x0E)
    p = manager.tune("cluster_needle_sweep", byte_idx=1, bit=0, on=False)
    assert p.new_hex == "410E01"
    # nothing written to the car yet
    assert fake.writes == []

    # deploy: CAS check + write + read-back
    res = manager.deploy("cluster_needle_sweep")
    assert res.verified
    assert res.backup_hex == "410F01"
    assert fake.writes == [(0x0600, bytes.fromhex("410E01"))]

    # audit trail exists
    actions = [e["action"] for e in store.tail_audit(10)]
    assert actions == ["stage", "tune", "deploy"]


def test_deploy_refused_when_record_changed(manager, fake):
    manager.stage("cluster_needle_sweep")
    manager.tune("cluster_needle_sweep", byte_idx=1, bit=0, on=False)
    # someone else rewrites the record between stage and deploy
    fake.records[0x0600] = bytearray.fromhex("410E01")
    with pytest.raises(StageError) as ei:
        manager.deploy("cluster_needle_sweep")
    assert "changed since it was staged" in str(ei.value)
    assert fake.writes == []  # never wrote


def test_deploy_readback_mismatch_reports_backup(manager, fake):
    manager.stage("cluster_needle_sweep")
    manager.tune("cluster_needle_sweep", byte_idx=1, bit=0, on=False)

    # write "succeeds" but module keeps a different value
    original_write = fake.handle

    def flaky(payload: str) -> str:
        out = original_write(payload)
        if payload.startswith("2E"):
            fake.records[0x0600] = bytearray.fromhex("410F01")  # revert silently
        return out

    fake.handle = flaky
    with pytest.raises(StageError) as ei:
        manager.deploy("cluster_needle_sweep")
    assert "410F01" in str(ei.value)  # backup preserved in message


def test_rollback_restores_original(manager, fake, store):
    manager.stage("cluster_needle_sweep")
    manager.tune("cluster_needle_sweep", byte_idx=1, bit=0, on=False)
    manager.deploy("cluster_needle_sweep")
    assert bytes(fake.records[0x0600]) == bytes.fromhex("410E01")

    res = manager.rollback("cluster_needle_sweep")
    assert res.verified
    assert bytes(fake.records[0x0600]) == bytes.fromhex("410F01")
    assert store.list_profiles() == []  # profile dropped after rollback
    actions = [e["action"] for e in store.tail_audit(10)]
    assert "rollback" in actions


def test_rollback_noop_when_already_original(manager, fake):
    manager.stage("cluster_needle_sweep")
    manager.tune("cluster_needle_sweep", byte_idx=1, bit=0, on=False)
    # record never deployed; roll back anyway
    res = manager.rollback("cluster_needle_sweep")
    assert res.verified
    assert fake.writes == []


# -- caution gate ----------------------------------------------------------

def test_caution_tune_needs_confirm(manager, catalog):
    # cornering_lights is caution; stage first (its path did is 0x0600)
    manager.stage("cornering_lights")
    with pytest.raises(RiskViolation):
        manager.tune("cornering_lights", byte_idx=0, bit=3, on=True)
    p = manager.tune("cornering_lights", byte_idx=0, bit=3, on=True,
                     confirm=True)
    assert p.tuned
    with pytest.raises(RiskViolation):
        manager.deploy("cornering_lights")
    res = manager.deploy("cornering_lights", confirm=True)
    assert res.verified


# -- enum (channel) path with DID override --------------------------------

def test_channel_path_with_did_override(manager, store, fake, catalog):
    # remember the label-file DID for the channel variant
    store.set_override("cluster_needle_sweep", 0x0600)
    fake.records[0x0600] = bytearray.fromhex("00410F")
    p = manager.stage("cluster_needle_sweep", path_index=1)
    assert p.via == "channel"
    assert p.original_hex == "00410F"
    p = manager.tune("cluster_needle_sweep", value=1)
    assert p.new_hex == "01410F"
    res = manager.deploy("cluster_needle_sweep")
    assert res.verified
    assert bytes(fake.records[0x0600]) == bytes.fromhex("01410F")


def test_did_override_persists(store):
    store.set_override("foo", 0xF400)
    again = TuneStore(store.dir)
    assert again.get_override("foo") == 0xF400


# -- write rejection -------------------------------------------------------

def test_deploy_surfaces_nrc(manager, fake):
    manager.stage("cluster_needle_sweep")
    manager.tune("cluster_needle_sweep", byte_idx=1, bit=0, on=False)
    fake.reject_writes = True
    with pytest.raises(StageError) as ei:
        manager.deploy("cluster_needle_sweep")
    assert "securityAccessDenied" in str(ei.value)
    actions = [e["action"] for e in manager.store.tail_audit(5)]
    assert "deploy_failed" in actions


# -- read-only helpers -----------------------------------------------------

def test_read_record_and_scan(manager, fake):
    rec = manager.read_record("cluster_needle_sweep", path_index=0)
    assert rec == bytes.fromhex("410F01")

    found = manager.scan_dids("0x17")
    assert found[0x0600] == bytes.fromhex("410F01")
    assert found[0xF180] is None  # not present -> NRC -> None


def test_demo_adapter_full_cycle(tmp_path, catalog):
    """SimulatedAdapter + ElmUdsLink: the exact wiring android/main.py uses
    in --demo mode, end to end."""
    sim = SimulatedAdapter()
    link = ElmUdsLink(sim.uds_raw_send)
    store = TuneStore(tmp_path / "vw_tunes")
    mgr = StageManager(catalog, store, lambda mid: UdsClient(
        lambda p: link.exchange(p, "0x720"), name=mid))

    link.begin()
    try:
        p = mgr.stage("cluster_needle_sweep", 0)
        assert p.original_hex == "410F01"
        mgr.tune("cluster_needle_sweep", byte_idx=1, bit=0, on=False)
        res = mgr.deploy("cluster_needle_sweep")
        assert res.verified
        rb = mgr.rollback("cluster_needle_sweep")
        assert rb.verified
        assert store.list_profiles() == []
    finally:
        link.end()
