"""Minimal UDS (ISO 14229) client for VW feature unlocking.

Works over *any* transport that can deliver a hex payload to the car and
return the raw text answer - a serial ELM327 (``_ELM327__send``), the web
bridge, or a mock in tests.  The only contract is::

    exchange(payload_hex: str) -> str     # e.g. "220600" -> "728 06 62 06 00 ...\\r\\n>"

Only read services are ever sent by default; writes happen exclusively
through :mod:`obd_shared.coding` after its stage/deploy risk gates.

Services implemented (the subset a safe tuner needs):

========  ==========================================
0x10      DiagnosticSessionControl (extended 0x03)
0x22      ReadDataByIdentifier
0x2E      WriteDataByIdentifier
0x3E      TesterPresent (keep-alive)
========  ==========================================

Everything else raises :class:`UdsNrc` / :class:`UdsError` with the raw
answer attached so the UI can show exactly what the module said.
"""

from __future__ import annotations

from typing import Callable, Dict, Iterable, List, Optional

__all__ = [
    "UdsError",
    "UdsNrc",
    "NRC_NAMES",
    "hex_to_bytes",
    "bytes_to_hex",
    "parse_frames",
    "UdsClient",
    "ElmUdsLink",
]

# ISO 14229-1 Table B.1 (negative response codes we are likely to see).
NRC_NAMES: Dict[int, str] = {
    0x10: "generalReject",
    0x11: "serviceNotSupported",
    0x12: "subFunctionNotSupported",
    0x13: "incorrectMessageLengthOrFormat",
    0x14: "responseTooLong",
    0x21: "busyRepeatRequest",
    0x22: "conditionsNotCorrect",
    0x24: "requestSequenceError",
    0x25: "noResponseFromNetwork",
    0x31: "requestOutOfRange",
    0x32: "securityAccessDenied",
    0x33: "securityAccessDenied",
    0x35: "invalidKey",
    0x36: "exceedNumberOfAttempts",
    0x37: "requiredTimeDelayNotExpired",
    0x70: "uploadDownloadNotAccepted",
    0x71: "transferDataSuspended",
    0x72: "generalProgrammingFailure",
    0x73: "wrongBlockSequenceCounter",
    0x78: "requestCorrectlyReceivedResponsePending",
    0x7E: "subFunctionNotSupportedInCurrentSession",
    0x7F: "serviceNotSupportedInCurrentSession",
}


class UdsError(Exception):
    """Transport-level or unparsable UDS failure. ``raw`` holds the answer."""


class UdsNrc(UdsError):
    """A ``7F <sid> <nrc>`` negative response from the module."""

    def __init__(self, sid: int, nrc: int, raw: str = ""):
        self.sid = sid
        self.nrc = nrc
        self.name = NRC_NAMES.get(nrc, f"nrc_0x{nrc:02X}")
        super().__init__(
            f"NRC 0x{nrc:02X} ({self.name}) for service 0x{sid:02X}"
        )
        self.raw = raw


def hex_to_bytes(text: str) -> bytes:
    """``"41 0F 01"`` / ``"410F01"`` -> ``b'\\x41\\x0f\\x01'``."""
    cleaned = "".join(text.split()).replace(",", "")
    if len(cleaned) % 2:
        raise UdsError(f"odd-length hex string: {text!r}")
    try:
        return bytes.fromhex(cleaned)
    except ValueError as exc:
        raise UdsError(f"invalid hex string: {text!r}") from exc


def bytes_to_hex(data: bytes) -> str:
    return data.hex().upper()


def _tokens(line: str) -> List[str]:
    return [t for t in line.replace(",", " ").split() if t]


_IGNORE_PREFIX = (
    "SEARCHING", "OK", "AT", "ELM", "OBD", "STOPPED", "UNABLE",
    "CAN ERROR", "DATA ERROR", "BUFFER", "NO DATA", "?",
)


def _line_data(line: str) -> Optional[bytes]:
    """Strip an optional 3-hex-digit CAN id token, return the byte tokens."""
    toks = _tokens(line)
    if not toks:
        return None
    if (len(toks[0]) == 3
            and all(c in "0123456789ABCDEF" for c in toks[0].upper())):
        toks = toks[1:]
    if not toks:
        return None
    try:
        return bytes(int(t, 16) for t in toks)
    except ValueError:
        return None


def _wanted(payload: bytes, expect_sid: Optional[int]) -> bool:
    if not payload:
        return False
    if expect_sid is None:
        return True
    if payload[0] == expect_sid:
        return True
    # NRC echoes the *request* sid (response sid - 0x40)
    if payload[0] == 0x7F and len(payload) >= 3:
        request_sid = expect_sid - 0x40 if expect_sid >= 0x40 else expect_sid
        return payload[1] == request_sid
    return False


def parse_frames(text: str, expect_sid: Optional[int] = None) -> List[bytes]:
    """Extract UDS payloads from raw ELM327 answer text.

    ELM327 defaults to CAN auto-formatting (CAF1), which strips the ISO-TP
    PCI byte and reassembles multi-frame responses, so the normal case is::

        headers off :  62 06 00 41 0F
        headers on  :  728 62 06 00 41 0F

    Pass 1 assumes that layout.  Only if nothing matches ``expect_sid``
    does pass 2 assume ``AT CAF0`` framing (explicit ``03``/``10``/``21``
    PCI bytes, multi-frame reassembly by CAN id).

    Echoes, ``SEARCHING...``, ``OK``, ``?`` and ``NO DATA`` lines are
    skipped either way.
    """
    lines: List[bytes] = []
    for raw_line in text.replace("\r", "\n").split("\n"):
        line = raw_line.strip()
        if not line or line.upper().startswith(_IGNORE_PREFIX):
            continue
        data = _line_data(line)
        if data:
            lines.append(data)

    # Pass 1: CAN auto-format on - every line is already a full payload.
    out = [d for d in lines if _wanted(d, expect_sid)]
    if out:
        return out

    # Pass 2: PCI framing (CAF0) - single / first / consecutive frames.
    out = []
    partial: Dict[int, bytes] = {}
    expected: Dict[int, int] = {}
    for idx, data in enumerate(lines):
        # Re-sync on the CAN id we saw in the original line when present;
        # ``lines`` lost the ids, so key by position groups instead: a first
        # frame starts a run, consecutive frames continue it until a line
        # whose first byte is not 0x2N.
        pci = data[0]
        if pci in (0x10, 0x11, 0x12, 0x13) and len(data) >= 2:
            total = ((pci & 0x0F) << 8) | data[1]
            partial[idx] = bytearray(data[2:])
            expected[idx] = total
            continue
        if pci in range(0x20, 0x30):
            # attach to the nearest open first frame
            open_keys = [k for k in partial if k < idx]
            if open_keys:
                key = max(open_keys)
                partial[key] += data[1:]
                if len(partial[key]) >= expected.get(key, 1 << 30):
                    out.append(bytes(partial.pop(key)[:expected.pop(key)]))
            continue
        if pci <= 0x07 and len(data) >= 1 + pci:
            payload = data[1:1 + pci]
            if _wanted(payload, expect_sid):
                out.append(payload)
            continue
        if _wanted(data, expect_sid):
            out.append(data)

    out.extend(bytes(partial[k]) for k in sorted(partial))
    return out


class UdsClient:
    """High-level DID operations on one module.

    ``exchange`` maps a payload hex string to raw answer text.  The module's
    CAN request id is the caller's concern (baked into ``exchange``).
    """

    def __init__(self, exchange: Callable[[str], str],
                 name: str = "module", timeout_hint: float = 2.0):
        self.exchange = exchange
        self.name = name
        self.timeout_hint = timeout_hint

    # -- plumbing ----------------------------------------------------------

    def _roundtrip(self, payload: str, expect_sid: int) -> bytes:
        try:
            text = self.exchange(payload)
        except UdsError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport specifics
            raise UdsError(f"{self.name}: exchange failed: {exc}") from exc
        frames = parse_frames(text, expect_sid=expect_sid)
        if not frames:
            raise UdsError(
                f"{self.name}: no UDS response for {payload} "
                f"(raw: {text.strip()[:120]!r})"
            )
        # Prefer a positive response; fall back to the first NRC frame.
        for frame in frames:
            if frame[0] == expect_sid:
                return frame
        frame = frames[0]
        if frame[0] == 0x7F and len(frame) >= 3:
            raise UdsNrc(frame[1], frame[2], raw=text)
        raise UdsError(f"{self.name}: unexpected response {bytes_to_hex(frame)}")

    # -- services ----------------------------------------------------------

    def session_control(self, mode: int = 0x03) -> bytes:
        """0x10 - extended session (0x03) by default.

        Never use programming session (0x02) from this app: it reboots the
        module into a flash-able state we have no business entering.
        """
        if mode == 0x02:
            raise UdsError("programming session (0x02) is not allowed here")
        resp = self._roundtrip(f"10{mode:02X}", expect_sid=0x50)
        return resp

    def tester_present(self) -> None:
        """0x3E - keep the session alive; ``3E 80`` expects no reply."""
        try:
            self.exchange("3E80")
        except UdsError:
            pass  # silence is the documented answer for suppressPosRsp

    def read_did(self, did: int) -> bytes:
        """0x22 - read one DID; returns the data record (SID+DID stripped)."""
        resp = self._roundtrip(f"22{did:04X}", expect_sid=0x62)
        if len(resp) < 3:
            raise UdsError(f"{self.name}: short read response for DID {did:04X}")
        if resp[1] != (did >> 8) or resp[2] != (did & 0xFF):
            raise UdsError(
                f"{self.name}: DID echo mismatch "
                f"(wanted {did:04X}, got {resp[1]:02X}{resp[2]:02X})"
            )
        return resp[3:]

    def write_did(self, did: int, data: bytes) -> bytes:
        """0x2E - write one DID; returns the echoed data record."""
        if not data:
            raise UdsError("refusing to write an empty record")
        payload = f"2E{did:04X}" + bytes_to_hex(data)
        resp = self._roundtrip(payload, expect_sid=0x6E)
        if len(resp) >= 3 and (resp[1] != (did >> 8) or resp[2] != (did & 0xFF)):
            raise UdsError(f"{self.name}: write DID echo mismatch")
        return resp[3:] if len(resp) > 3 else b""

    def read_dids(self, dids: Iterable[int]) -> Dict[int, Optional[bytes]]:
        """Batch read; unsupported DIDs map to ``None`` instead of raising."""
        out: Dict[int, Optional[bytes]] = {}
        for did in dids:
            try:
                out[did] = self.read_did(did)
            except UdsNrc:
                out[did] = None
            except UdsError:
                out[did] = None
        return out


class ElmUdsLink:
    """Sequences the ELM327 AT state around raw UDS payloads.

    ``raw_send(cmd_bytes) -> list[str]`` is the low-level line sender
    (python-OBD's ``_ELM327__send`` in production, a fake in tests).
    Headers stay ON for the duration of a batch so responses carry the
    CAN id, and the header is re-pointed at the target module before
    every payload.  ``end()`` restores the OBD-II defaults (ATH0, 7DF)
    so the dashboard poll loop keeps working afterwards.
    """

    DEFAULT_HEADER = "7DF"

    def __init__(self, raw_send: Callable[[bytes], List[str]]):
        self._send = raw_send
        self._current: Optional[str] = None

    def begin(self) -> None:
        self._send(b"ATH1")
        self._current = None

    def select(self, req_id: str) -> None:
        rid = req_id.upper().replace("0X", "")
        if self._current != rid:
            self._send(b"ATSH" + rid.encode("ascii"))
            self._current = rid

    def exchange(self, payload_hex: str, req_id: str) -> str:
        self.select(req_id)
        lines = self._send(payload_hex.encode("ascii"))
        return "\n".join(lines)

    def end(self) -> None:
        try:
            self._send(b"ATH0")
            self._send(b"ATSH" + self.DEFAULT_HEADER.encode("ascii"))
        finally:
            self._current = None
