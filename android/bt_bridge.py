# -*- coding: utf-8 -*-
"""Bluetooth -> pseudo-terminal bridge so python-OBD can talk to an ELM327.

Why this exists
---------------
python-OBD (and pyserial underneath) reads/writes *serial ports*. Android has
no ``/dev/rfcommX`` device nodes, but python-OBD happily opens ``/dev/pts/N``
pseudo-terminals - it even skips its baud-rate probing for them (see
``ELM327.set_baudrate``). So we:

  1. open the ELM327 over Bluetooth Classic RFCOMM (SPP profile), or - for
     BLE-only clones (Vgate iCar Pro, Veepeak BLE, ...) - over GATT using the
     common vendor UART profiles (FFF0 / FFE0 / 18F0),
  2. create a PTY pair with :func:`pty.openpty`,
  3. pump bytes both ways with two threads.

``open_bluetooth_port()`` returns the PTY slave path (e.g. ``/dev/pts/7``)
which is handed straight to ``obd.OBD(path)``.

Everything here is Android-only (pyjnius); desktop users pass a real serial
port or run the simulator instead.
"""

from __future__ import annotations

import logging
import os
import pty
import threading
import time
from typing import Callable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Standard Serial Port Profile UUID used by every classic ELM327 clone.
SPP_UUID = "00001101-0000-1000-8000-00805F9B34FB"

# Vendor BLE UART profiles seen on ELM327 BLE clones (service -> tried as a
# pair of notify/write characteristics, resolved by their GATT properties).
# Order matters: most clones are FFF0, cheap HM-10 style modules are FFE0.
BLE_SERVICE_CANDIDATES = [
    "0000fff0-0000-1000-8000-00805f9b34fb",
    "0000ffe0-0000-1000-8000-00805f9b34fb",
    "000018f0-0000-1000-8000-00805f9b34fb",
]

# Device-name hints used when auto-picking an adapter from paired devices.
NAME_HINTS = (
    "OBD", "ELM", "VGATE", "VEEPEAK", "V-LINK", "VLINK", "THOBD",
    "OBDII", "JDT", "MICRO", "CARBOT", "YOUCAN", "BAANGE",
)

BLE_WRITE_CHUNK = 20  # conservative ATT MTU payload for notifications/writes


class BridgeError(Exception):
    """Transport-level failure while talking to the adapter."""


# ---------------------------------------------------------------------------
# jnius helpers (imported lazily so desktop tests can import this module)
# ---------------------------------------------------------------------------

def _jni():
    from jnius import PythonJavaClass, autoclass, cast, jarray, java_method  # noqa: F401
    return autoclass, cast, jarray, PythonJavaClass, java_method


def _jbytes(data: bytes):
    """Python bytes -> Java byte[] (signed)."""
    _, _, jarray, _, _ = _jni()
    return jarray.array([b - 256 if b > 127 else b for b in data], "b")


def _pybytes(java_buf, n: int) -> bytes:
    """Java byte[] prefix -> Python bytes (unsigned)."""
    try:
        return bytes((b & 0xFF) for b in java_buf[:n])
    except TypeError:  # some pyjnius builds don't support slicing
        return bytes((java_buf[i] & 0xFF) for i in range(n))


def _context():
    autoclass, *_ = _jni()
    # PythonActivity is provided by the python-for-android SDL bootstrap.
    activity = autoclass("org.kivy.android.PythonActivity").mActivity
    return activity.getApplicationContext()


# ---------------------------------------------------------------------------
# PTY endpoint
# ---------------------------------------------------------------------------

class _Pty:
    """A PTY pair exposed as a device path for pyserial."""

    def __init__(self):
        self.master_fd, self.slave_fd = pty.openpty()
        # raw mode on the slave so pyserial sees clean 8N1 semantics
        try:
            import termios

            attrs = termios.tcgetattr(self.slave_fd)
            attrs[0] = 0  # iflag
            attrs[1] = 0  # oflag
            attrs[3] = 0  # lflag (no echo/ICANON on our side; pyserial reconfigures anyway)
            termios.tcsetattr(self.slave_fd, termios.TCSANOW, attrs)
        except Exception:  # noqa: BLE001 - non-fatal, pyserial sets its own termios
            logger.debug("termios preconfig skipped", exc_info=True)
        self.path = os.ttyname(self.slave_fd)
        self._closed = threading.Event()

    def write_to_slave(self, data: bytes) -> None:
        """Bytes from the car -> readable by pyserial on the slave."""
        if self._closed.is_set():
            raise OSError("pty closed")
        os.write(self.master_fd, data)

    def read_from_slave(self, size: int = 4096) -> bytes:
        """Bytes pyserial wrote (AT/OBD commands) -> towards the car."""
        if self._closed.is_set():
            raise OSError("pty closed")
        return os.read(self.master_fd, size)

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        for fd in (self.master_fd, self.slave_fd):
            try:
                os.close(fd)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Classic Bluetooth (SPP/RFCOMM)
# ---------------------------------------------------------------------------

def _connect_rfcomm(mac: str, timeout: float = 12.0):
    """Open an RFCOMM socket (blocking connect with a hard timeout)."""
    autoclass, cast, *_ = _jni()
    BluetoothAdapter = autoclass("android.bluetooth.BluetoothAdapter")
    UUID = autoclass("java.util.UUID")

    adapter = BluetoothAdapter.getDefaultAdapter()
    if adapter is None or not adapter.isEnabled():
        raise BridgeError("Bluetooth is off - enable it first")

    adapter.cancelDiscovery()  # discovery makes RFCOMM connect unreliable
    device = adapter.getRemoteDevice(mac)
    sock = device.createRfcommSocketToServiceRecord(UUID.fromString(SPP_UUID))

    err: List[BaseException] = []

    def _do_connect():
        try:
            sock.connect()
        except BaseException as e:  # noqa: BLE001 - re-raised in caller thread
            err.append(e)

    t = threading.Thread(target=_do_connect, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        try:
            sock.close()  # unblocks connect()
        except Exception:  # noqa: BLE001
            pass
        t.join(2.0)
        raise BridgeError(f"RFCOMM connect to {mac} timed out")
    if err:
        raise BridgeError(f"RFCOMM connect to {mac} failed: {err[0]}")
    return sock


class _ClassicBridge:
    """RFCOMM socket <-> PTY pump."""

    def __init__(self, mac: str, timeout: float = 12.0):
        self.mac = mac
        self.pty = _Pty()
        self.sock = _connect_rfcomm(mac, timeout)
        autoclass, cast, *_ = _jni()
        self._in = self.sock.getInputStream()
        self._out = self.sock.getOutputStream()
        self._threads: List[threading.Thread] = []
        self._alive = True
        self._start()

    def _start(self):
        t1 = threading.Thread(target=self._car_to_pty, name="spp-rx", daemon=True)
        t2 = threading.Thread(target=self._pty_to_car, name="spp-tx", daemon=True)
        self._threads = [t1, t2]
        t1.start()
        t2.start()

    def _car_to_pty(self):
        buf = _jni()[2].zeros(4096, "b")
        while self._alive:
            try:
                n = self._in.read(buf)
                if n < 0:
                    raise EOFError("RFCOMM EOF")
                if n == 0:
                    continue
                self.pty.write_to_slave(_pybytes(buf, n))
            except Exception as e:  # noqa: BLE001
                if self._alive:
                    logger.info("SPP rx stopped: %s", e)
                    self._fail()
                return

    def _pty_to_car(self):
        while self._alive:
            try:
                data = self.pty.read_from_slave(4096)
                if not data:
                    continue
                self._out.write(_jbytes(data))
                self._out.flush()
            except Exception as e:  # noqa: BLE001
                if self._alive:
                    logger.info("SPP tx stopped: %s", e)
                    self._fail()
                return

    def _fail(self):
        self._alive = False
        self.close()

    @property
    def port_path(self) -> str:
        return self.pty.path

    def close(self):
        self._alive = False
        try:
            self.sock.close()
        except Exception:  # noqa: BLE001
            pass
        self.pty.close()


# ---------------------------------------------------------------------------
# Bluetooth Low Energy (BLE-only ELM327 clones)
# ---------------------------------------------------------------------------

def _gatt_classes():
    """Build the GATT callback class once (needs jnius decorators)."""
    autoclass, cast, jarray, PythonJavaClass, java_method = _jni()

    class _GattCallback(PythonJavaClass):
        __javainterfaces__ = ["android.bluetooth.BluetoothGattCallback"]

        def __init__(self, owner):  # owner: _BleBridge (forward ref avoided for pyjnius)
            super().__init__()
            self.owner = owner

        @java_method("(Landroid/bluetooth/BluetoothGatt;II)V")
        def onConnectionStateChange(self, gatt, status, newState):
            # newState: 2 = connected, 0 = disconnected
            self.owner._on_state_change(status, newState)

        @java_method("(Landroid/bluetooth/BluetoothGatt;I)V")
        def onServicesDiscovered(self, gatt, status):
            self.owner._on_services_discovered(status)

        @java_method("(Landroid/bluetooth/BluetoothGatt;Landroid/bluetooth/BluetoothGattCharacteristic;)V")
        def onCharacteristicChanged(self, gatt, characteristic):
            # Legacy signature: Android's newer overload delegates here and
            # getValue() still carries the notification payload.
            try:
                value = characteristic.getValue()
                if value is not None:
                    self.owner._on_notify(_pybytes(value, len(value)))
            except Exception as e:  # noqa: BLE001
                logger.debug("notify read failed: %s", e)

        @java_method("(Landroid/bluetooth/BluetoothGatt;Landroid/bluetooth/BluetoothGattCharacteristic;I)V")
        def onCharacteristicWrite(self, gatt, characteristic, status):
            self.owner._on_write_done(status)

        @java_method("(Landroid/bluetooth/BluetoothGatt;Landroid/bluetooth/BluetoothGattDescriptor;I)V")
        def onDescriptorWrite(self, gatt, descriptor, status):
            self.owner._on_descriptor_written(status)

    return _GattCallback


class _BleBridge:
    """GATT UART session <-> PTY pump (vendor profiles, see module docstring)."""

    CCCD_UUID = "00002902-0000-1000-8000-00805f9b34fb"

    def __init__(self, mac: str, timeout: float = 12.0):
        autoclass, cast, *_ = _jni()
        self.mac = mac
        self.pty = _Pty()
        self._alive = True
        self._connected_evt = threading.Event()
        self._services_evt = threading.Event()
        self._ready_evt = threading.Event()
        self._dead_evt = threading.Event()
        self._write_done_evt = threading.Event()
        self._write_ok = True
        self._notify_char = None
        self._write_char = None
        self._gatt = None

        Callback = _gatt_classes()
        self._cb = Callback(self)

        BluetoothDevice = autoclass("android.bluetooth.BluetoothDevice")
        device = BluetoothDevice.getRemoteDevice(mac)
        context = _context()
        try:
            # API 23+ overload with explicit LE transport
            TRANSPORT_LE = 2
            self._gatt = device.connectGatt(context, False, self._cb, TRANSPORT_LE)
        except Exception:  # noqa: BLE001 - pre-23 devices
            self._gatt = device.connectGatt(context, False, self._cb)
        if self._gatt is None:
            self.pty.close()
            raise BridgeError(f"connectGatt({mac}) returned null")

        if not self._connected_evt.wait(timeout) or self._dead_evt.is_set():
            self.close()
            raise BridgeError(f"BLE connect to {mac} failed or dropped")

        self._gatt.discoverServices()
        if not self._services_evt.wait(timeout) or self._dead_evt.is_set():
            self.close()
            raise BridgeError("BLE service discovery timed out")

        if not self._ready_evt.is_set():
            self.close()
            raise BridgeError(
                "no BLE UART profile found (tried FFF0/FFE0/18F0 + fallback scan)"
            )

        self._threads = [
            threading.Thread(target=self._pty_to_ble, name="ble-tx", daemon=True)
        ]
        self._threads[0].start()

    # -- GATT callbacks (binder threads) ----------------------------------

    def _on_state_change(self, status: int, newState: int):
        if newState == 2:
            self._connected_evt.set()
        else:
            # link dropped -> wake every waiter so close()/pumps unwind.
            # NOTE: deliberately does NOT set _ready_evt - that flag must only
            # mean "UART profile resolved".
            self._dead_evt.set()
            self._connected_evt.set()
            self._services_evt.set()
            self._fail()

    def _on_services_discovered(self, status: int):
        if status != 0:
            self._services_evt.set()
            return
        try:
            if self._alive:
                self._pick_uart_profile()
        finally:
            self._services_evt.set()

    def _pick_uart_profile(self):
        autoclass, cast, *_ = _jni()
        BluetoothGattDescriptor = autoclass("android.bluetooth.BluetoothGattDescriptor")
        gatt = self._gatt
        services = gatt.getServices()

        # 1) preferred vendor services first, then a generic fallback pass
        ordered = []
        for uuid in BLE_SERVICE_CANDIDATES:
            svc = gatt.getService(autoclass("java.util.UUID").fromString(uuid))
            if svc is not None:
                ordered.append(svc)
        ordered += [s for s in services if s not in ordered]

        chosen = None
        for svc in ordered:
            notify_c = write_c = None
            for ch in svc.getCharacteristics():
                props = ch.getProperties()
                if notify_c is None and (props & 0x10 or props & 0x20):  # NOTIFY|INDICATE
                    notify_c = ch
                if write_c is None and (props & 0x08 or props & 0x04):   # WRITE|WRITE_NR
                    write_c = ch
            if notify_c is not None and write_c is not None:
                chosen = (notify_c, write_c)
                break

        if chosen is None:
            return  # ready_evt stays unset -> BridgeError in __init__

        self._notify_char, self._write_char = chosen
        gatt.setCharacteristicNotification(self._notify_char, True)

        cccd = self._notify_char.getDescriptor(
            autoclass("java.util.UUID").fromString(self.CCCD_UUID)
        )
        if cccd is not None:
            # ENABLE_NOTIFICATION_VALUE = {0x01, 0x00}
            cccd.setValue(_jbytes(bytes([0x01, 0x00])))
            self._write_done_evt.clear()
            gatt.writeDescriptor(cccd)
            self._write_done_evt.wait(3.0)
        # Some clones notify without a CCCD; ready either way.
        self._ready_evt.set()

    def _on_notify(self, data: bytes):
        if self._alive:
            try:
                self.pty.write_to_slave(data)
            except Exception:  # noqa: BLE001
                self._fail()

    def _on_write_done(self, status: int):
        self._write_ok = status == 0
        self._write_done_evt.set()

    def _on_descriptor_written(self, status: int):
        self._write_done_evt.set()

    # -- PTY -> GATT ------------------------------------------------------

    def _pty_to_ble(self):
        while self._alive:
            try:
                data = self.pty.read_from_slave(BLE_WRITE_CHUNK)
            except Exception:  # noqa: BLE001 - pty closed
                return
            if not data:
                continue
            try:
                self._write_done_evt.clear()
                self._write_char.setValue(_jbytes(data))
                ok = self._gatt.writeCharacteristic(self._write_char)
                if not ok or not self._write_done_evt.wait(3.0) or not self._write_ok:
                    logger.debug("BLE write failed/chunk timeout")
                    self._fail()
                    return
            except Exception as e:  # noqa: BLE001
                logger.debug("BLE tx stopped: %s", e)
                self._fail()
                return

    def _fail(self):
        if not self._alive:
            return
        self._alive = False
        # unblock any waiter
        self._write_done_evt.set()
        try:
            self.pty.close()
        except Exception:  # noqa: BLE001
            pass

    @property
    def port_path(self) -> str:
        return self.pty.path

    def close(self):
        self._alive = False
        self._write_done_evt.set()
        try:
            if self._gatt is not None:
                self._gatt.disconnect()
                self._gatt.close()
        except Exception:  # noqa: BLE001
            pass
        self.pty.close()


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

def list_paired_devices() -> List[Tuple[str, str]]:
    """[(name, mac)] of bonded devices."""
    autoclass, *_ = _jni()
    adapter = autoclass("android.bluetooth.BluetoothAdapter").getDefaultAdapter()
    if adapter is None:
        return []
    out = []
    for d in adapter.getBondedDevices():
        name = d.getName() or "?"
        out.append((name, d.getAddress()))
    return sorted(out)


def find_elm_candidate(devices: Optional[List[Tuple[str, str]]] = None) -> Optional[Tuple[str, str]]:
    """Pick the most plausible paired ELM327 (name-hint match)."""
    devices = devices if devices is not None else list_paired_devices()
    for name, mac in devices:
        upper = name.upper()
        if any(h in upper for h in NAME_HINTS):
            return (name, mac)
    return None


def scan_devices(duration: float = 8.0) -> List[Tuple[str, str]]:
    """Active scan: classic inquiry + BLE scan, merged and de-duplicated."""
    autoclass, cast, jarray, PythonJavaClass, java_method = _jni()
    BluetoothAdapter = autoclass("android.bluetooth.BluetoothAdapter")
    IntentFilter = autoclass("android.content.IntentFilter")
    adapter = BluetoothAdapter.getDefaultAdapter()
    if adapter is None or not adapter.isEnabled():
        raise BridgeError("Bluetooth is off - enable it first")

    found: dict = {}
    lock = threading.Lock()

    class _FoundReceiver(PythonJavaClass):
        __javainterfaces__ = ["android.content.BroadcastReceiver"]

        @java_method("(Landroid/content/Context;Landroid/content/Intent;)V")
        def onReceive(self, context, intent):
            try:
                device = intent.getParcelableExtra(
                    "android.bluetooth.device.extra.DEVICE"
                )
                if device is not None:
                    with lock:
                        found[device.getAddress()] = device.getName() or "?"
            except Exception as e:  # noqa: BLE001
                logger.debug("FOUND broadcast parse error: %s", e)

    receiver = _FoundReceiver()
    context = _context()
    flt = IntentFilter("android.bluetooth.device.action.FOUND")
    context.registerReceiver(receiver, flt)

    # BLE side
    le_cb = None
    scanner = adapter.getBluetoothLeScanner()

    if scanner is not None:
        class _LeScanCb(PythonJavaClass):
            __javainterfaces__ = ["android.bluetooth.le.ScanCallback"]

            @java_method("(Landroid/bluetooth/le/ScanResult;)V")
            def onScanResult(self, result):
                try:
                    dev = result.getDevice()
                    name = dev.getName()
                    if name is None and result.getScanRecord() is not None:
                        name = result.getScanRecord().getDeviceName()
                    if name:
                        with lock:
                            found[dev.getAddress()] = name
                except Exception as e:  # noqa: BLE001
                    logger.debug("LE scan parse error: %s", e)

            @java_method("(I)V")
            def onScanFailed(self, errorCode):
                logger.info("BLE scan failed: %s", errorCode)

        le_cb = _LeScanCb()
        try:
            adapter.cancelDiscovery()
            scanner.startScan(le_cb)
        except Exception as e:  # noqa: BLE001
            logger.debug("LE scan not started: %s", e)
            le_cb = None

    try:
        adapter.startDiscovery()
    except Exception as e:  # noqa: BLE001
        logger.debug("classic discovery not started: %s", e)

    time.sleep(duration)

    try:
        adapter.cancelDiscovery()
    except Exception:  # noqa: BLE001
        pass
    if scanner is not None and le_cb is not None:
        try:
            scanner.stopScan(le_cb)
        except Exception:  # noqa: BLE001
            pass
    try:
        context.unregisterReceiver(receiver)
    except Exception:  # noqa: BLE001
        pass

    with lock:
        items = sorted(((name, mac) for mac, name in found.items()),
                       key=lambda x: x[0].upper())
    logger.info("scan found %d devices", len(items))
    return items


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def open_bluetooth_port(
    mac: Optional[str] = None,
    timeout: float = 12.0,
    on_status: Optional[Callable[[str], None]] = None,
) -> Tuple[str, object]:
    """Connect to the ELM327 and return ``(pty_path, bridge)``.

    Tries Classic SPP first (the usual ELM327), then BLE (clones without
    SPP). Raises :class:`BridgeError` with a human-readable reason.
    """
    def status(msg: str):
        logger.info(msg)
        if on_status:
            on_status(msg)

    if mac is None:
        candidate = find_elm_candidate()
        if candidate is None:
            devices = list_paired_devices()
            if not devices:
                raise BridgeError(
                    "No paired Bluetooth devices. Pair your ELM327 in Android "
                    "settings first (PIN is usually 1234 or 0000)."
                )
            raise BridgeError(
                "No ELM327-like device among paired devices: "
                + ", ".join(n for n, _ in devices)
            )
        name, mac = candidate
        status(f"auto-selected paired adapter {name} ({mac})")

    # 1) Classic SPP
    try:
        status(f"trying Classic SPP on {mac} ...")
        bridge = _ClassicBridge(mac, timeout=timeout)
        status(f"Classic SPP connected on {bridge.port_path}")
        return bridge.port_path, bridge
    except BridgeError as exc:
        logger.info("SPP attempt failed: %s", exc)
        spp_error = exc
    except Exception as exc:  # noqa: BLE001
        logger.info("SPP attempt failed unexpectedly: %s", exc)
        spp_error = BridgeError(str(exc))

    # 2) BLE fallback
    try:
        status(f"trying Bluetooth LE on {mac} ...")
        bridge = _BleBridge(mac, timeout=timeout)
        status(f"BLE UART connected on {bridge.port_path}")
        return bridge.port_path, bridge
    except BridgeError as exc:
        raise BridgeError(f"{spp_error}; BLE fallback failed: {exc}") from exc
