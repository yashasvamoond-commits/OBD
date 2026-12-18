"""UDS client tests - framing, services, NRCs. No car required."""

from __future__ import annotations

import pytest

from obd_shared.uds import (
    ElmUdsLink,
    UdsClient,
    UdsError,
    UdsNrc,
    bytes_to_hex,
    hex_to_bytes,
    parse_frames,
)


# -- helpers ---------------------------------------------------------------

def hx(s: str) -> bytes:
    return hex_to_bytes(s)


# -- parse_frames ----------------------------------------------------------

def test_parse_caf_headers_on():
    text = "728 62 06 00 41 0F 01\r\n>"
    frames = parse_frames(text, expect_sid=0x62)
    assert frames == [hx("62 06 00 41 0F 01")]


def test_parse_caf_headers_off():
    text = "62 F1 90 56 57 4F 30 30 30 30 30 30 30 30 30 30 30 30 30 31\r\n>"
    frames = parse_frames(text, expect_sid=0x62)
    assert frames and frames[0][:3] == hx("62 F1 90")
    assert frames[0][3:6] == b"VWO"


def test_parse_pci_single_frame_fallback():
    # CAF0 style: PCI byte present, headers on
    text = "720 03 62 06 00\r\n>"
    frames = parse_frames(text, expect_sid=0x62)
    assert frames == [hx("62 06 00")]


def test_parse_pci_multiframe_fallback():
    # CAF0: first frame (0x10, total 0x0D = 13 bytes) + consecutive frame
    text = ("728 10 0D 62 F1 90 56 57 4F\r\n"
            "728 21 30 30 30 30 30 30 30\r\n>")
    frames = parse_frames(text, expect_sid=0x62)
    assert frames, "multi-frame response should reassemble"
    assert frames[0] == hx("62 F1 90 56 57 4F 30 30 30 30 30 30 30")


def test_parse_skips_banners_and_echo():
    text = "SEARCHING...\r\n220600\r\nOK\r\n728 03 62 06 00\r\n>"
    frames = parse_frames(text, expect_sid=0x62)
    assert frames == [hx("62 06 00")]


def test_parse_filters_foreign_ecu():
    text = ("7E8 03 41 0C 1A\r\n"       # engine RPM chatter
            "728 03 62 06 00\r\n>")
    frames = parse_frames(text, expect_sid=0x62)
    assert frames == [hx("62 06 00")]


def test_parse_keeps_nrc_for_expect_sid():
    text = "728 03 7F 22 31\r\n>"
    frames = parse_frames(text, expect_sid=0x22)
    assert frames == [hx("7F 22 31")]


# -- UdsClient over a fake exchange ---------------------------------------

def make_client(handler):
    return UdsClient(handler, name="test-module")


def test_read_did_ok():
    def exchange(payload):
        assert payload == "220600"
        return "728 06 62 06 00 41 0F 01\r\n>"

    client = make_client(exchange)
    assert client.read_did(0x0600) == hx("41 0F 01")


def test_read_did_strips_did_echo_only():
    def exchange(payload):
        return "62 F1 90 56 57 4F 30 30 30 31\r\n>"

    client = make_client(exchange)
    assert client.read_did(0xF190).startswith(b"VW")


def test_read_did_nrc_raises_typed_error():
    def exchange(payload):
        return "728 03 7F 22 33\r\n>"

    client = make_client(exchange)
    with pytest.raises(UdsNrc) as ei:
        client.read_did(0x0600)
    assert ei.value.nrc == 0x33
    assert ei.value.name == "securityAccessDenied"
    assert ei.value.sid == 0x22


def test_write_did_roundtrip():
    seen = []

    def exchange(payload):
        seen.append(payload)
        # echo back 6E + did + data
        return "728 06 6E 06 00 41 01 01\r\n>"

    client = make_client(exchange)
    out = client.write_did(0x0600, hx("41 01 01"))
    assert seen == ["2E0600410101"]
    assert out == hx("41 01 01")


def test_write_did_rejects_empty():
    client = make_client(lambda p: "")
    with pytest.raises(UdsError):
        client.write_did(0x0600, b"")


def test_no_response_raises_with_raw():
    def exchange(payload):
        return "SEARCHING...\r\nNO DATA\r\n>"

    client = make_client(exchange)
    with pytest.raises(UdsError) as ei:
        client.read_did(0x0600)
    assert "NO DATA" in str(ei.value)


def test_session_control_refuses_programming():
    client = make_client(lambda p: "50 02\r\n>")
    with pytest.raises(UdsError):
        client.session_control(0x02)


def test_session_control_extended():
    seen = []

    def exchange(payload):
        seen.append(payload)
        return "728 02 50 03\r\n>"

    client = make_client(exchange)
    client.session_control(0x03)
    assert seen == ["1003"]


def test_read_dids_batch_maps_nrc_to_none():
    def exchange(payload):
        if payload == "22F186":
            return "728 04 62 F1 86 03\r\n>"  # CAF0: PCI 04 + 4 payload bytes
        return "728 03 7F 22 31\r\n>"

    client = make_client(exchange)
    out = client.read_dids([0xF186, 0xF400])
    assert out[0xF186] == hx("03")
    assert out[0xF400] is None


# -- ElmUdsLink AT sequencing ---------------------------------------------

def test_link_sequences_headers_and_payload():
    sent = []

    def raw_send(cmd: bytes):
        sent.append(cmd)
        if cmd.startswith(b"22"):
            return ["728 03 62 06 00"]
        return ["OK"]

    link = ElmUdsLink(raw_send)
    link.begin()
    out = link.exchange("220600", "0x720")
    link.end()

    assert sent[0] == b"ATH1"
    assert b"ATSH720" in sent
    assert b"220600" in sent
    assert sent[-2] == b"ATH0"
    assert sent[-1] == b"ATSH7DF"
    assert out == "728 03 62 06 00"


def test_link_skips_redundant_header_change():
    sent = []

    def raw_send(cmd: bytes):
        sent.append(cmd)
        return ["OK"]

    link = ElmUdsLink(raw_send)
    link.begin()
    link.exchange("220600", "0x720")
    link.exchange("3E80", "0x720")
    sh_count = sum(1 for c in sent if c.startswith(b"ATSH"))
    assert sh_count == 1  # header set once for the batch


def test_hex_helpers_roundtrip():
    assert bytes_to_hex(hx("41 0F 01")) == "410F01"
    assert hex_to_bytes("410f01") == hx("41 0F 01")
    with pytest.raises(UdsError):
        hex_to_bytes("abc")  # odd length
    with pytest.raises(UdsError):
        hex_to_bytes("zz")
