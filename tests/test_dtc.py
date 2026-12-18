"""DTC decoding tests (vectors shared with tests/js/core.test.mjs)."""

from obd_shared.dtc import DTCDatabase, decode_dtc_bytes, format_dtc_list, parse_dtc_payload
from vectors import DTC_VECTORS, PAYLOAD_VECTORS


def test_decode_dtc_bytes():
    for (b1, b2), expected in DTC_VECTORS:
        assert decode_dtc_bytes(b1, b2) == expected, (hex(b1), hex(b2))


def test_parse_payloads():
    for payload, expected in PAYLOAD_VECTORS:
        sid = 0x47 if payload and payload[0] == 0x47 else 0x43
        assert parse_dtc_payload(payload, response_sid=sid) == expected, payload.hex()


def test_parse_pending_sid():
    # 0x43 payload must be rejected when asking for pending (0x47) and vice versa
    stored = bytes([0x43, 0x01, 0x02, 0x99])
    assert parse_dtc_payload(stored, response_sid=0x47) == []


def test_database_descriptions():
    db = DTCDatabase.load()
    # a couple of TDI-relevant codes from the shared table
    assert "Exhaust Gas Recirculation" in db.describe("P0401")
    assert db.describe("P0299").lower().startswith("turbo")
    # unknown codes fall back to empty string (UI then shows the bare code)
    assert db.describe("P9999") == ""


def test_describe_pairs_uses_db_when_adapter_gave_no_desc():
    db = DTCDatabase.load()
    out = db.describe_pairs([("P0401", ""), ("P0401", "custom desc")])
    assert out[0]["description"]  # filled from shared DB
    assert out[1]["description"] == "custom desc"


def test_format_dtc_list():
    assert format_dtc_list([]) == ""
    s = format_dtc_list([{"code": "P0401", "description": "EGR flow"}])
    assert s == "P0401: EGR flow"
