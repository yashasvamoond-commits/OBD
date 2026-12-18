/* -*- coding: utf-8 -*-
 * transports.js - byte-level adapters for reaching an ELM327 from a browser.
 *
 *   BleTransport       Web Bluetooth GATT (BLE-only ELM327 clones)
 *   WebSocketTransport raw bytes via the local WiFi bridge (bridge/)
 *
 * All transports expose:  write(Uint8Array)  onData(cb)  isOpen()  close()
 * plus static async connect(...) factories.
 */
"use strict";

/* ---------------------------------------------------------- WebSocket */

class WebSocketTransport {
  constructor(ws) {
    this.ws = ws;
    this._cb = null;
    this._closeCbs = [];
    this.closeReason = "";
    this.ws.binaryType = "arraybuffer";
    this.ws.onmessage = (ev) => {
      if (this._cb) this._cb(new Uint8Array(ev.data));
    };
    this.ws.onclose = (ev) => {
      // carries the bridge's close reason, e.g. "adapter unreachable at ..."
      this.closeReason = ev.reason || (ev.code === 1006 ? "connection lost" : "");
      for (const cb of this._closeCbs) {
        try { cb(this.closeReason); } catch (e) { /* listener error */ }
      }
      if (this._cb) this._cb(new Uint8Array(0), { closed: true });
    };
  }

  /** Register a close listener (used by Elm327 to fail fast with the reason). */
  onClose(cb) {
    this._closeCbs.push(cb);
    if (this.ws.readyState === WebSocket.CLOSED) cb(this.closeReason);
  }

  /** @param {string} url e.g. "ws://192.168.4.1:8080/ws" or same-origin "/ws" */
  static connect(url, timeoutMs = 6000) {
    return new Promise((resolve, reject) => {
      let ws;
      try {
        ws = new WebSocket(url);
      } catch (err) {
        reject(new Error(`invalid bridge URL: ${err.message}`));
        return;
      }
      const timer = setTimeout(() => {
        ws.close();
        reject(new Error(`bridge at ${url} did not answer`));
      }, timeoutMs);
      ws.onopen = () => {
        clearTimeout(timer);
        resolve(new WebSocketTransport(ws));
      };
      ws.onerror = () => {
        clearTimeout(timer);
        reject(new Error(`cannot reach bridge at ${url} (is it running on the same network?)`));
      };
    });
  }

  onData(cb) {
    this._cb = cb;
  }

  write(bytes) {
    if (this.ws.readyState !== WebSocket.OPEN) {
      throw new Error(this.closeReason
        ? `bridge closed: ${this.closeReason}`
        : "bridge socket closed");
    }
    this.ws.send(bytes);
  }

  isOpen() {
    return this.ws.readyState === WebSocket.OPEN;
  }

  close() {
    try {
      this.ws.close();
    } catch (err) { /* already closed */ }
  }
}

/* ----------------------------------------------------- Web Bluetooth */

const BLE_UART_SERVICES = [
  { service: "0000fff0-0000-1000-8000-00805f9b34fb",
    notify: "0000fff1-0000-1000-8000-00805f9b34fb",
    write:  "0000fff2-0000-1000-8000-00805f9b34fb" },
  { service: "0000ffe0-0000-1000-8000-00805f9b34fb",
    notify: "0000ffe1-0000-1000-8000-00805f9b34fb",
    write:  "0000ffe1-0000-1000-8000-00805f9b34fb" },
  { service: "000018f0-0000-1000-8000-00805f9b34fb",
    notify: "000018f1-0000-1000-8000-00805f9b34fb",
    write:  "000018f2-0000-1000-8000-00805f9b34fb" },
];

const BLE_NAME_PREFIXES = [
  "ELM", "OBD", "Vgate", "Veepeak", "OBDLink", "V-LINK", "VLINK",
  "THOBD", "YOUCAN", "obd", "elm",
];

const BLE_CHUNK = 20; // conservative ATT payload; most clones reassemble fine

class BleTransport {
  constructor(device, notifyChar, writeChar) {
    this.device = device;
    this.notifyChar = notifyChar;
    this.writeChar = writeChar;
    this._cb = null;
    this._writeChain = Promise.resolve();
    this._closed = false;

    this._onDisconnected = () => {
      this._closed = true;
      if (this._cb) this._cb(new Uint8Array(0), { closed: true });
    };
    device.addEventListener("gattserverdisconnected", this._onDisconnected);

    notifyChar.addEventListener("characteristicvaluechanged", (ev) => {
      const v = ev.target.value; // DataView
      if (this._cb) this._cb(new Uint8Array(v.buffer, v.byteOffset, v.byteLength));
    });
  }

  static isSupported() {
    return typeof navigator !== "undefined" && !!navigator.bluetooth;
  }

  /**
   * Open the device picker (must be called from a user gesture).
   * @param {{acceptAll?: boolean}} opts
   */
  static async connect(opts = {}) {
    if (!BleTransport.isSupported()) {
      throw new Error("Web Bluetooth is not available in this browser");
    }
    const optionalServices = BLE_UART_SERVICES.map((s) => s.service);
    let device;
    if (opts.acceptAll) {
      device = await navigator.bluetooth.requestDevice({
        acceptAllDevices: true,
        optionalServices,
      });
    } else {
      device = await navigator.bluetooth.requestDevice({
        filters: BLE_NAME_PREFIXES.map((namePrefix) => ({ namePrefix })),
        optionalServices,
      });
    }

    const server = await device.gatt.connect();
    const profile = await BleTransport._resolveProfile(server);
    if (!profile) {
      try { device.gatt.disconnect(); } catch (e) { /* ignore */ }
      throw new Error(
        `${device.name || "device"} has no known BLE UART profile ` +
        "(tried FFF0/FFE0/18F0) - this adapter may be classic-BT only"
      );
    }
    await profile.notify.startNotifications();
    return new BleTransport(device, profile.notify, profile.write);
  }

  static async _resolveProfile(server) {
    // 1) preferred vendor profiles, explicit UUIDs
    for (const cand of BLE_UART_SERVICES) {
      try {
        const service = await server.getPrimaryService(cand.service);
        const notify = await service.getCharacteristic(cand.notify);
        const write = cand.write === cand.notify
          ? notify
          : await service.getCharacteristic(cand.write);
        return { notify, write };
      } catch (err) {
        /* try next */
      }
    }
    // 2) generic fallback: first notifying + first writable characteristic
    try {
      const services = await server.getPrimaryServices();
      for (const service of services) {
        const chars = await service.getCharacteristics();
        const notify = chars.find((c) =>
          c.properties.notify || c.properties.indicate);
        const write = chars.find((c) =>
          c.properties.write || c.properties.writeWithoutResponse);
        if (notify && write) return { notify, write };
      }
    } catch (err) {
      console.warn("generic GATT scan failed", err);
    }
    return null;
  }

  /**
   * Re-open GATT to a previously permitted device WITHOUT the picker
   * (works for auto-reconnect; permission is remembered per origin).
   */
  static async reconnect(device) {
    const server = await device.gatt.connect();
    const profile = await BleTransport._resolveProfile(server);
    if (!profile) throw new Error("BLE UART profile not found on reconnect");
    await profile.notify.startNotifications();
    return new BleTransport(device, profile.notify, profile.write);
  }

  onData(cb) {
    this._cb = cb;
  }

  write(bytes) {
    // serialize chunked writes; BLE MTU-safe20-byte payloads
    let offset = 0;
    const chunks = [];
    while (offset < bytes.length) {
      chunks.push(bytes.subarray(offset, offset + BLE_CHUNK));
      offset += BLE_CHUNK;
    }
    this._writeChain = this._writeChain.then(async () => {
      for (const chunk of chunks) {
        if (this._closed) throw new Error("BLE device disconnected");
        // copy: some stacks detach the view
        const buf = chunk.slice().buffer;
        if (this.writeChar.writeValueWithoutResponse) {
          await this.writeChar.writeValueWithoutResponse(buf);
        } else {
          await this.writeChar.writeValue(buf);
        }
      }
    });
    return this._writeChain;
  }

  isOpen() {
    return !this._closed && !!(this.device.gatt && this.device.gatt.connected);
  }

  close() {
    this._closed = true;
    this.device.removeEventListener("gattserverdisconnected", this._onDisconnected);
    try {
      if (this.device.gatt && this.device.gatt.connected) this.device.gatt.disconnect();
    } catch (err) { /* ignore */ }
  }
}

/* -------------------------------------------------------------- shared */

const Transports = { WebSocketTransport, BleTransport, BLE_NAME_PREFIXES };
if (typeof module !== "undefined" && module.exports) {
  module.exports = Transports;
}
