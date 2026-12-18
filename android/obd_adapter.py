# -*- coding: utf-8 -*-
"""python-OBD backed :class:`~obd_shared.session.VehicleAdapter`.

This is the Android/desktop backend required by the project brief: it drives
the ELM327 through the ``obd`` (python-OBD) library. The serial endpoint is
either:

* a Bluetooth PTY path produced by :mod:`bt_bridge` (Android), or
* an explicit serial device (``--port /dev/rfcomm0`` etc. on a desktop).

TDI extension point: to add VAG/UDS manufacturer PIDs (Mode 22) append
``obd.OBDCommand`` objects to :data:`CUSTOM_COMMANDS` and register matching
entries in ``shared/definitions/pids.json`` (see ``custom_pid_example``).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from obd_shared import AdapterError, DTCDatabase, PIDDef, VehicleAdapter

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# TDI / VAG extension point
# ---------------------------------------------------------------------------
# Example (DID is a placeholder - verify against a VCDS/OBD11 label file!):
#
#   import obd
#   CUSTOM_COMMANDS.append(obd.OBDCommand(
#       "DPF_SOOT", "DPF soot load", b"22XXYY", 4,
#       obd.decoders.uas(0x00), obd.ECU.ENGINE, False))
#
# Then add the PID to shared/definitions/pids.json with mode 34 (0x22) and the
# same DID. Mode-22 reads are always sent with force=True (they never appear
# in the standard PID bitmap).
CUSTOM_COMMANDS: List[Any] = []


def _as_float(value: Any) -> Optional[float]:
    """python-OBD values are either plain floats or pint Quantities."""
    if value is None:
        return None
    magnitude = getattr(value, "magnitude", value)  # pint Quantity -> scalar
    try:
        return float(magnitude)
    except (TypeError, ValueError):
        return None


class PythonOBDAdapter(VehicleAdapter):
    """Talks to the car through python-OBD over a serial endpoint."""

    def __init__(
        self,
        mac: Optional[str] = None,
        port: Optional[str] = None,
        on_status: Optional[Any] = None,
    ):
        if not mac and not port:
            raise AdapterError("PythonOBDAdapter needs a Bluetooth MAC or serial port")
        self.mac = mac
        self.port = port
        self._on_status = on_status  # human-readable progress strings
        self._conn: Any = None
        self._bridge: Any = None
        self._endpoint: str = port or mac or "?"
        self.db = DTCDatabase.load()

    # -- lifecycle ---------------------------------------------------------

    def _status(self, msg: str) -> None:
        logger.info(msg)
        if self._on_status:
            try:
                self._on_status(msg)
            except Exception:  # noqa: BLE001
                logger.debug("status callback failed", exc_info=True)

    @property
    def connected(self) -> bool:
        return self._conn is not None and self._conn.is_connected()

    @property
    def describe(self) -> str:
        return f"python-OBD · {self._endpoint}"

    def connect(self) -> None:
        import obd  # deferred so --demo works without the package installed

        self.disconnect()  # clean slate (idempotent)

        if self.port:
            path = self.port
            self._status(f"opening serial port {path}")
        else:
            from bt_bridge import open_bluetooth_port  # Android-only module

            self._status("connecting over Bluetooth ...")
            path, self._bridge = open_bluetooth_port(
                self.mac, on_status=self._status
            )

        try:
            conn = obd.OBD(path, check_voltage=True)
        except Exception as exc:  # noqa: BLE001 - pyserial/ELM init failures
            self._teardown()
            raise AdapterError(f"python-OBD init failed: {exc}") from exc

        if not conn.is_connected():
            status = conn.status()
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._teardown()
            if status in (obd.OBDStatus.ELM_CONNECTED, obd.OBDStatus.OBD_CONNECTED):
                raise AdapterError(
                    "ELM327 answered but the car did not - "
                    "turn the ignition ON (engine can stay off)"
                )
            raise AdapterError(
                "could not initialise the ELM327 (no/bad response on the link)"
            )

        self._conn = conn
        self._status(
            f"connected: {conn.protocol_name()} via {self._endpoint}"
        )
        # Register any Mode-22 custom commands with the supported set so the
        # session can query them (TDI extension point, see module docstring).
        for cmd in CUSTOM_COMMANDS:
            try:
                conn.supported_commands.add(cmd)
            except Exception:  # noqa: BLE001
                logger.debug("custom command registration failed", exc_info=True)

    def disconnect(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()  # sends ATZ; may raise if the link is already gone
            except Exception:  # noqa: BLE001
                logger.debug("obd close raised", exc_info=True)
        self._teardown()

    def _teardown(self) -> None:
        bridge, self._bridge = self._bridge, None
        if bridge is not None:
            try:
                bridge.close()
            except Exception:  # noqa: BLE001
                logger.debug("bridge close raised", exc_info=True)

    def _require(self):
        if self._conn is None or not self._conn.is_connected():
            raise AdapterError("not connected")
        return self._conn

    # -- reads -------------------------------------------------------------

    def _command_for(self, pid: PIDDef):
        import obd

        if pid.mode == 0x22:
            # manufacturer/UDS PID: match a user-registered custom command
            for cmd in CUSTOM_COMMANDS:
                if getattr(cmd, "pid", None) == pid.pid:
                    return cmd
            return None
        try:
            return obd.commands[pid.mode][pid.pid]
        except (KeyError, TypeError):
            logger.debug("no python-OBD command for mode %s pid %s", pid.mode, hex(pid.pid))
            return None

    def read_pids(self, pids: List[PIDDef]) -> Dict[str, Optional[float]]:
        conn = self._require()
        out: Dict[str, Optional[float]] = {}
        for pid in pids:
            cmd = self._command_for(pid)
            if cmd is None:
                out[pid.key] = None
                continue
            try:
                # Standard PIDs respect python-OBD's supported-PID bitmap
                # (unsupported ones cost zero bus traffic). Custom Mode-22
                # commands are always forced.
                resp = conn.query(cmd, force=(pid.mode == 0x22))
                out[pid.key] = None if resp.is_null() else _as_float(resp.value)
            except Exception as exc:  # noqa: BLE001 - never kill the poll loop
                logger.debug("query %s failed: %s", pid.key, exc)
                out[pid.key] = None
        if not conn.is_connected():
            raise AdapterError("link to the adapter dropped mid-read")
        return out

    def read_status(self) -> Dict[str, Any]:
        import obd

        conn = self._require()
        resp = conn.query(obd.commands.STATUS)
        if resp.is_null() or resp.value is None:
            return {}
        status = resp.value  # obd.OBDResponse.Status
        return {
            "mil": bool(getattr(status, "MIL", False)),
            "dtc_count": int(getattr(status, "DTC_count", 0) or 0),
        }

    def read_dtcs(self) -> Dict[str, List[Dict[str, str]]]:
        import obd

        conn = self._require()

        def norm(resp) -> List[Dict[str, str]]:
            if resp.is_null() or not resp.value:
                return []
            # python-OBD yields [(code, description), ...]; fill blanks from
            # the shared description table so both platforms show the same text.
            return self.db.describe_pairs(resp.value)

        stored = norm(conn.query(obd.commands.GET_DTC))
        pending = norm(conn.query(obd.commands.GET_CURRENT_DTC))
        if not conn.is_connected():
            raise AdapterError("link to the adapter dropped during DTC read")
        return {"stored": stored, "pending": pending}

    # -- raw UDS (VW feature unlocking) ------------------------------------

    def uds_raw_send(self, cmd: bytes) -> List[str]:
        """Send one raw AT/UDS line to the ELM327, return answer lines.

        Used by :class:`obd_shared.uds.ElmUdsLink`; bypasses python-OBD's
        OBD parsing on purpose (the answers are UDS frames, not PIDs).
        ``_ELM327__send`` is python-OBD's internal write+read-to-prompt.
        """
        conn = self._require()
        elm = getattr(conn, "interface", None)
        sender = getattr(elm, "_ELM327__send", None)
        if sender is None:
            raise AdapterError(
                "this python-OBD build exposes no raw sender for UDS"
            )
        lines = sender(cmd)
        return list(lines or [])
