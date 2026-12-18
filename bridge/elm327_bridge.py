#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-dependency WiFi bridge for the web OBD dashboard (iOS path).

Why this exists
---------------
WiFi ELM327 adapters expose a **raw TCP socket** (typically
``192.168.0.10:35000``) and *no browser can open raw TCP sockets* - that is a
platform limitation, not a page limitation. This script runs on any machine
that shares the adapter's network (laptop, Raspberry Pi, Termux phone) and
provides:

  * **HTTP** - serves this repository so the iPhone can open the dashboard
    at ``http://<bridge-ip>:8080/obd_web/`` (plain HTTP on the LAN keeps
    ``ws://`` allowed - an ``https://`` host would block insecure WebSockets)
  * **WebSocket /ws** - relayed byte-for-byte to the ELM327's TCP port

Only Python stdlib is used on purpose: it must run in a car with no internet.

Usage
-----
    python3 bridge/elm327_bridge.py                       # defaults
    python3 bridge/elm327_bridge.py --obd-host 192.168.4.1 \
                                   --obd-port 35000 --port 8080

Then on the iPhone (same network):  http://<printed-ip>:8080/obd_web/
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import socket
import struct
import sys
import threading
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# WebSocket opcodes
OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x1, 0x2, 0x8, 0x9, 0xA


# ----------------------------------------------------------------- frames

def _read_exact(stream, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            raise ConnectionError("peer closed")
        buf.extend(chunk)
    return bytes(buf)


def _read_frame(stream) -> Tuple[int, bytes, bool]:
    """Read one (unmasked-after-processing) WebSocket frame."""
    head = _read_exact(stream, 2)
    fin_op, b1 = head[0], head[1]
    opcode = fin_op & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack(">H", _read_exact(stream, 2))[0]
    elif length == 127:
        length = struct.unpack(">Q", _read_exact(stream, 8))[0]
    mask = _read_exact(stream, 4) if masked else None
    payload = _read_exact(stream, length) if length else b""
    if mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload, bool(fin_op & 0x80)


def _send_frame(sock: socket.socket, payload: bytes, opcode: int = OP_BINARY) -> None:
    header = bytes([0x80 | opcode])
    n = len(payload)
    if n < 126:
        header += bytes([n])
    elif n < 65536:
        header += bytes([126]) + struct.pack(">H", n)
    else:
        header += bytes([127]) + struct.pack(">Q", n)
    sock.sendall(header + payload)


def _send_close(sock: socket.socket, code: int, reason: str) -> None:
    payload = struct.pack(">H", code) + reason.encode("utf-8", "replace")
    try:
        _send_frame(sock, payload, OP_CLOSE)
    except OSError:
        pass


# ---------------------------------------------------------------- handler

class BridgeHandler(SimpleHTTPRequestHandler):
    """Static files from the repo root + /ws TCP relay."""

    obd_host = "192.168.0.10"
    obd_port = 35000

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(REPO_ROOT), **kwargs)

    def log_message(self, fmt, *args):  # noqa: A003 - stdlib name
        sys.stderr.write("[bridge] %s - %s\n" % (self.address_string(), fmt % args))

    # -- routing ---------------------------------------------------------

    def do_GET(self):  # noqa: N802 - stdlib name
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/ws", "/elm"):
            self._serve_ws()
            return
        if parsed.path in ("/", ""):
            self.send_response(302)
            self.send_header("Location", "/obd_web/")
            self.end_headers()
            return
        super().do_GET()

    def do_HEAD(self):  # noqa: N802
        super().do_HEAD()

    # -- websocket -------------------------------------------------------

    def _serve_ws(self) -> None:
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self.send_error(400, "expected a WebSocket upgrade")
            return
        accept = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n"
            "\r\n"
        )
        try:
            self.connection.sendall(handshake.encode("ascii"))
        except OSError:
            return
        self.close_connection = True

        # 1) reach the adapter first; on failure close the WS with a reason
        #    the UI can show verbatim.
        try:
            tcp = socket.create_connection(
                (self.obd_host, self.obd_port), timeout=5.0
            )
        except OSError as exc:
            reason = (
                f"adapter unreachable at {self.obd_host}:{self.obd_port} "
                f"({exc.strerror or exc}) - check the ELM327 WiFi + IP"
            )
            sys.stderr.write(f"[bridge] {reason}\n")
            _send_close(self.connection, 1011, reason)
            return

        tcp.settimeout(None)
        sys.stderr.write(
            f"[bridge] relaying {self.client_address[0]} <-> "
            f"{self.obd_host}:{self.obd_port}\n"
        )
        try:
            self._relay(tcp)
        finally:
            try:
                tcp.close()
            except OSError:
                pass
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _relay(self, tcp: socket.socket) -> None:
        """Two-way pump: WebSocket frames (self.rfile) <-> TCP bytes."""
        ws_closed = threading.Event()
        frag_buf = bytearray()
        frag_op = 0

        def ws_to_tcp() -> None:
            nonlocal frag_buf, frag_op
            try:
                while not ws_closed.is_set():
                    opcode, payload, fin = _read_frame(self.rfile)
                    if opcode == OP_CLOSE:
                        _send_close(self.connection, 1000, "")
                        break
                    if opcode == OP_PING:
                        _send_frame(self.connection, payload, OP_PONG)
                        continue
                    if opcode in (OP_TEXT, OP_BINARY):
                        if fin:
                            tcp.sendall(payload)
                        else:
                            frag_buf = bytearray(payload)
                            frag_op = opcode
                        continue
                    if opcode == 0x0:  # continuation
                        frag_buf.extend(payload)
                        if fin:
                            tcp.sendall(bytes(frag_buf))
                            frag_buf = bytearray()
                            frag_op = 0
                        continue
                    # ignore pong/unknown
            except (ConnectionError, OSError, ValueError) as exc:
                sys.stderr.write(f"[bridge] ws->tcp ended: {exc}\n")
            finally:
                ws_closed.set()
                try:
                    tcp.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        def tcp_to_ws() -> None:
            try:
                while not ws_closed.is_set():
                    data = tcp.recv(4096)
                    if not data:
                        _send_close(self.connection, 1000, "adapter closed the link")
                        break
                    _send_frame(self.connection, data, OP_BINARY)
            except (ConnectionError, OSError) as exc:
                sys.stderr.write(f"[bridge] tcp->ws ended: {exc}\n")
            finally:
                ws_closed.set()
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        t1 = threading.Thread(target=ws_to_tcp, daemon=True)
        t2 = threading.Thread(target=tcp_to_ws, daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()


# ------------------------------------------------------------------ main

def local_ips() -> list:
    ips = {"127.0.0.1"}
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    # best-effort: UDP connect trick for the default-route IP
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.0.1", 80))  # never actually sends
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ips)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--obd-host", default="192.168.0.10",
                        help="WiFi ELM327 IP (default %(default)s)")
    parser.add_argument("--obd-port", type=int, default=35000,
                        help="ELM327 TCP port (default %(default)s)")
    parser.add_argument("--port", type=int, default=8080,
                        help="bridge HTTP/WS port (default %(default)s)")
    parser.add_argument("--host", default="0.0.0.0",
                        help="bridge listen address (default %(default)s)")
    args = parser.parse_args()

    BridgeHandler.obd_host = args.obd_host
    BridgeHandler.obd_port = args.obd_port

    server = ThreadingHTTPServer((args.host, args.port), BridgeHandler)
    server.daemon_threads = True

    print("OBD2 WiFi bridge")
    print(f"  serving  : {REPO_ROOT}")
    print(f"  ELM327   : tcp://{args.obd_host}:{args.obd_port}")
    print(f"  listening: {args.host}:{args.port}")
    print()
    print("Open on your iPhone (same network):")
    for ip in local_ips():
        if ip.startswith("127."):
            continue
        print(f"    http://{ip}:{args.port}/obd_web/")
    print("\nCtrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
