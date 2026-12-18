# -*- coding: utf-8 -*-
"""DTC (diagnostic trouble code) decoding shared across platforms.

Byte-level decoding mirrors ``obd_web/js/core.js`` decodeDtc()/parseDtcPayload()
exactly - keep the two implementations in step (tests/js and tests/ do this
with shared vectors).

Descriptions come from ``shared/definitions/dtc_descriptions.json`` (the same
file the web app fetches), which is generated from python-OBD's table by
``tools/gen_dtc_json.py``.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .definitions import _find_definitions_file

logger = logging.getLogger(__name__)

# First two bits of DTC byte A -> system letter (SAE J2012 / ISO 15031-6).
_SYSTEM_LETTERS = ("P", "C", "B", "U")


def decode_dtc_bytes(byte_a: int, byte_b: int) -> Optional[str]:
    """Convert the two raw DTC bytes into e.g. ``'P0123'``.

    Layout: AAABBCCC CCCCCCCC -> letter (2 bits), first digit (2 bits),
    remaining three hex digits.  Padding pair (0, 0) -> None.
    """
    if byte_a == 0 and byte_b == 0:
        return None  # ECU padding / empty slot
    letter = _SYSTEM_LETTERS[(byte_a >> 6) & 0b11]
    first_digit = (byte_a >> 4) & 0b11
    return f"{letter}{first_digit}{byte_a & 0x0F:01X}{byte_b >> 4:01X}{byte_b & 0x0F:01X}"


def parse_dtc_payload(payload: bytes, response_sid: int = 0x43) -> List[str]:
    """Parse a mode-03/07 response payload into an ordered list of codes.

    ``payload`` starts at the response SID (0x43 stored / 0x47 pending).

    Frame layouts handled:
      * CAN (ISO-TP): ``43 <count> <2B per DTC>`` - odd body length signals
        the count byte (parity trick: body without count is always even).
      * Legacy (J1850/ISO): ``43 <2B per DTC> ...`` with zero padding.
      * Both may be followed by 0x00 padding, which decode_dtc_bytes drops.
    """
    if not payload or payload[0] != response_sid:
        return []

    body = payload[1:]
    if len(body) % 2 == 1:
        # count byte present (CAN): trim to the announced number of codes
        count = body[0]
        pairs = body[1 : 1 + count * 2]
    else:
        pairs = body  # legacy layout, no count byte

    codes: List[str] = []
    for i in range(0, len(pairs) - 1, 2):
        code = decode_dtc_bytes(pairs[i], pairs[i + 1])
        if code and code not in codes:
            codes.append(code)
    return codes


class DTCDatabase:
    """Code -> description lookup backed by the shared JSON table."""

    def __init__(self, codes: Dict[str, str]):
        self._codes = codes

    @classmethod
    def load(cls) -> "DTCDatabase":
        try:
            path = _find_definitions_file("dtc_descriptions.json")
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            return cls(raw.get("codes", {}))
        except FileNotFoundError:
            logger.warning("dtc_descriptions.json missing - descriptions disabled")
            return cls({})

    def describe(self, code: str) -> str:
        return self._codes.get(code, "")

    def describe_pairs(self, pairs: Iterable[Tuple[str, str]]) -> List[Dict[str, str]]:
        """Normalise (code, desc) tuples (python-OBD's format) for the UI."""
        out = []
        for code, desc in pairs:
            out.append({"code": code, "description": desc or self.describe(code)})
        return out

    def decorate(self, codes: Iterable[str]) -> List[Dict[str, str]]:
        return [{"code": c, "description": self.describe(c)} for c in codes]


def format_dtc_list(entries: Iterable[Dict[str, str]]) -> str:
    """CSV helper: 'P0401: desc; P2002: desc' (empty string when no codes)."""
    return "; ".join(
        f"{e['code']}: {e['description']}" if e.get("description") else e["code"]
        for e in entries
    )
