"""Decoding vectors shared with tests/js/core.test.mjs - keep in sync!"""

# PID key -> (raw data bytes, expected float)
DECODE_VECTORS = [
    # RPM: (256*A+B)/4 -> 0x1AF8 = 6904 -> 1726.0 rpm
    ("rpm", bytes([0x1A, 0xF8]), 1726.0),
    # Speed: A -> 87 km/h
    ("speed_kph", bytes([87]), 87.0),
    # Coolant: A-40 -> 0x64=100 -> 60.0 °C
    ("coolant_c", bytes([100]), 60.0),
    # MAP: A -> 140 kPa
    ("map_kpa", bytes([140]), 140.0),
    # MAF: (256*A+B)/100 -> 0x04D2=1234 -> 12.34 g/s
    ("maf_gps", bytes([0x04, 0xD2]), 12.34),
    # Load percent: A*100/255 -> 128 -> 50.19607...
    ("load_pct", bytes([128]), 128 * 100 / 255),
    # STFT percent_centered: (A-128)*100/128 -> 160 -> 25.0
    ("stft_pct", bytes([160]), 25.0),
    # EGR error centered: A=0 -> -100.0
    ("egr_error_pct", bytes([0]), -100.0),
    # O2 voltage: A/200 -> 147 -> 0.735
    ("o2_b1s1_v", bytes([147]), 0.735),
    # Timing advance: A/2-64 -> 140 -> 6.0
    ("timing_adv_deg", bytes([140]), 6.0),
    # Rail pressure: (256*A+B)*10 -> 0x4A38=19000 -> 190000 kPa
    ("rail_pressure_kpa", bytes([0x4A, 0x38]), 190000.0),
    # Throttle percent: A=255 -> 100.0
    ("throttle_pct", bytes([255]), 100.0),
]

# DTC byte vectors: ((b1, b2), expected code or None)
DTC_VECTORS = [
    ((0x01, 0x33), "P0133"),
    ((0x43, 0x00), "C0300"),
    ((0x20, 0x01), "P2001"),
    ((0x1A, 0x29), "P1A29"),
    ((0x81, 0x23), "B0123"),
    ((0xC0, 0x01), "U0001"),
    ((0x00, 0x00), None),  # padding
]

# parse_dtc_payload: (payload bytes, expected code list)
PAYLOAD_VECTORS = [
    # CAN layout with count byte: 3 codes
    (bytes([0x43, 0x03, 0x01, 0x33, 0x20, 0x01, 0x1A, 0x29]), ["P0133", "P2001", "P1A29"]),
    # CAN: no codes
    (bytes([0x43, 0x00]), []),
    # Legacy layout without count byte (even body), zero padding ignored
    (bytes([0x43, 0x01, 0x33, 0x00, 0x00]), ["P0133"]),
    # Wrong SID -> ignored
    (bytes([0x41, 0x0C, 0x1A, 0xF8]), []),
    # Empty
    (b"", []),
    # Pending DTCs SID 0x47
    (bytes([0x47, 0x01, 0x02, 0x99]), ["P0299"]),
]
