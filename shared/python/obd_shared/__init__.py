# -*- coding: utf-8 -*-
"""obd_shared - cross-platform OBD-II data logic shared by the Android app.

Modules:
    definitions  - PID registry + raw-byte decoders (reads shared/definitions/pids.json)
    dtc          - DTC byte decoding + description lookup
    csv_logger   - timestamped CSV export
    session      - polling/reconnect/unsupported-PID engine (VehicleAdapter interface)
    simulator    - demo vehicle for tests and --demo mode
"""

from .definitions import (  # noqa: F401
    Definitions,
    DerivedDef,
    PIDDef,
    apply_derived,
    decode_raw,
    decode_status_byte_a,
)
from .dtc import (  # noqa: F401
    DTCDatabase,
    decode_dtc_bytes,
    format_dtc_list,
    parse_dtc_payload,
)
from .csv_logger import CSVLogger, make_log_path  # noqa: F401
from .session import (  # noqa: F401
    AdapterError,
    OBDSession,
    SessionState,
    VehicleAdapter,
)

__all__ = [
    "Definitions",
    "DerivedDef",
    "PIDDef",
    "apply_derived",
    "decode_raw",
    "decode_status_byte_a",
    "DTCDatabase",
    "decode_dtc_bytes",
    "format_dtc_list",
    "parse_dtc_payload",
    "CSVLogger",
    "make_log_path",
    "AdapterError",
    "OBDSession",
    "SessionState",
    "VehicleAdapter",
]
