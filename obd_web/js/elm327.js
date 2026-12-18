/* -*- coding: utf-8 -*-
 * elm327.js - minimal ELM327 AT/PID command engine over a byte transport.
 *
 * Works with any transport that implements:
 *    write(Uint8Array)      - send raw bytes to the adapter
 *    onData((Uint8Array))   - receive raw bytes (register once at construction)
 *    close()
 * used by both WebBluetoothTransport and WebSocketTransport.
 *
 * The ELM327 is strictly single-threaded: commands are serialized on an
 * internal promise chain and each resolves when the '>' prompt arrives.
 */
"use strict";

class Elm327Error extends Error {
  constructor(message, kind) {
    super(message);
    this.name = "Elm327Error";
    this.kind = kind || "error"; // "nodata" | "timeout" | "closed" | "error"
  }
}

class Elm327 {
  constructor(transport) {
    this.transport = transport;
    this.buf = "";
    this.waiter = null;      // {resolve, reject, timer, lines, expectPrompt}
    this.chain = Promise.resolve();
    this.protocolId = "";
    this.adapterId = "";
    transport.onData((bytes, meta) => this._onData(bytes, meta));
    if (typeof transport.onClose === "function") {
      transport.onClose((reason) => this._failWaiter(
        new Elm327Error(`connection closed${reason ? ": " : ""}${reason}`, "closed")));
    }
  }

  /* ------------------------------------------------------------ plumbing */

  /** Reject any in-flight command immediately (transport died). */
  _failWaiter(err) {
    const w = this.waiter;
    this.buf = "";
    if (w) {
      clearTimeout(w.timer);
      this.waiter = null;
      w.reject(err);
    }
  }

  _onData(bytes, meta) {
    if (meta && meta.closed) {
      this._failWaiter(new Elm327Error("device disconnected", "closed"));
      return;
    }
    this.buf += new TextDecoder().decode(bytes);
    // strip NULs some clones emit
    this.buf = this.buf.replace(/\0/g, "");
    if (this.buf.includes(">")) {
      const raw = this.buf;
      this.buf = "";
      const w = this.waiter;
      if (w) {
        w.lines = this._splitLines(raw);
        clearTimeout(w.timer);
        this.waiter = null;
        w.resolve(w.lines);
      }
    }
  }

  _splitLines(raw) {
    return raw
      .replace(/>/g, "")
      .split(/[\r\n]+/)
      .map((s) => s.trim())
      .filter((s) => s.length > 0);
  }

  /** Queue one AT/OBD command; resolves with response lines (prompt stripped). */
  command(cmd, timeoutMs = 4000) {
    const run = () =>
      new Promise((resolve, reject) => {
        if (!this.transport.isOpen || !this.transport.isOpen()) {
          reject(new Elm327Error("transport closed", "closed"));
          return;
        }
        this.buf = "";
        const timer = setTimeout(() => {
          this.waiter = null;
          reject(new Elm327Error(`timeout waiting for prompt after '${cmd}'`, "timeout"));
        }, timeoutMs);
        this.waiter = { resolve, reject, timer, lines: [] };
        try {
          const payload = new TextEncoder().encode(cmd + "\r");
          this.transport.write(payload);
        } catch (err) {
          clearTimeout(timer);
          this.waiter = null;
          reject(new Elm327Error(`write failed: ${err.message}`, "closed"));
        }
      });
    const p = this.chain.then(run, run);
    this.chain = p.catch(() => {}); // keep the chain alive after failures
    return p;
  }

  /* ------------------------------------------------------------ AT setup */

  async init() {
    // Reset can echo garbage; give clones their full second to boot.
    await this.command("ATZ", 5000).catch(() => []);
    const idLines = await this.command("ATI", 2500).catch(() => []);
    this.adapterId = idLines.join(" ");

    // echo/linefeeds/spaces/headers off, auto protocol, adaptive timing.
    // Every clone answers OK here; failures are non-fatal except echo,
    // which would corrupt every later parse.
    const echo = await this.command("ATE0", 2500);
    if (!echo.some((l) => /OK/i.test(l)) && !echo.some((l) => /ELM/i.test(l))) {
      throw new Elm327Error("adapter did not answer ATE0 - is it powered?", "error");
    }
    await this.command("ATL0", 2500).catch(() => []);
    await this.command("ATS0", 2500).catch(() => []);
    await this.command("ATH0", 2500).catch(() => []);
    await this.command("ATSP0", 2500).catch(() => []);
    await this.command("ATAT1", 2500).catch(() => []);

    // probe the protocol + car (VW Polo: usually ISO 15765-4 CAN 11/500)
    for (let attempt = 0; attempt < 2; attempt++) {
      const lines = await this.command("0100", 8000).catch((e) => {
        if (e.kind === "nodata") return [];
        throw e;
      });
      if (lines.some((l) => /^41\s*00/i.test(l.replace(/\s/g, "")) || /^4100/i.test(l))) {
        const dpn = await this.command("ATDPN", 2000).catch(() => []);
        this.protocolId = (dpn[0] || "").replace(/^A/, "");
        return;
      }
      if (lines.some((l) => /UNABLE TO CONNECT/i.test(l))) {
        throw new Elm327Error(
          "ELM327 reached the car but got no answer - turn the ignition ON",
          "error"
        );
      }
    }
    throw new Elm327Error("could not talk to the ECU (0100 failed)", "error");
  }

  /* ------------------------------------------------------------- queries */

  static _hexToBytes(hex) {
    const clean = hex.replace(/\s/g, "");
    const out = new Uint8Array(clean.length >> 1);
    for (let i = 0; i < out.length; i++) {
      out[i] = parseInt(clean.substr(i * 2, 2), 16);
    }
    return out;
  }

  /**
   * Send a mode/PID request, return the data bytes after `<mode+40> <pid>`.
   * Returns null for NO DATA / unsupported / malformed responses.
   */
  async queryPid(mode, pidByte, timeoutMs = 4000) {
    const req = mode.toString(16).padStart(2, "0") +
      pidByte.toString(16).padStart(2, "0");
    const lines = await this.command(req, timeoutMs).catch((e) => {
      if (e.kind === "nodata" || e.kind === "timeout") return null;
      throw e;
    });
    if (!lines) return null;

    const expectSid = (mode + 0x40).toString(16).padStart(2, "0");
    const expectPid = pidByte.toString(16).padStart(2, "0");
    for (const line of lines) {
      if (/^(NO DATA|\?|UNABLE TO CONNECT|CAN ERROR|DATA ERROR|STOPPED|BUFFER FULL)$/i.test(line)) {
        return null;
      }
      const compact = line.replace(/\s/g, "");
      if (new RegExp(`^${expectSid}${expectPid}`, "i").test(compact)) {
        return Elm327._hexToBytes(compact.substring(4));
      }
    }
    return null; // e.g. SEARCHING... only, or unrelated echo
  }

  /** Read mode 03/07 DTC payload (starts at SID 0x43/0x47) or null. */
  async readDtcPayload(modeHex, timeoutMs = 6000) {
    const lines = await this.command(modeHex, timeoutMs).catch((e) => {
      if (e.kind === "nodata" || e.kind === "timeout") return null;
      throw e;
    });
    if (!lines) return null;
    for (const line of lines) {
      if (/^(NO DATA|\?|UNABLE TO CONNECT|CAN ERROR|DATA ERROR)$/i.test(line)) return null;
      const compact = line.replace(/\s/g, "");
      if (/^[0-9a-f]{2,}$/i.test(compact)) {
        return Elm327._hexToBytes(compact);
      }
    }
    return null;
  }

  /**
   * Build the supported-PID bitmap from 0100-0180 (mirrors python-OBD's
   * __load_commands so unsupported PIDs cost zero bus traffic).
   * @returns {Set<string>} "mode:pidHex" keys
   */
  async detectSupported() {
    const supported = new Set();
    for (let base = 0x00; base <= 0x80; base += 0x20) {
      const data = await this.queryPid(1, base, 5000);
      if (!data) continue;
      for (let i = 0; i < data.length && i < 4; i++) {
        const byte = data[i];
        for (let bit = 0; bit < 8; bit++) {
          if (byte & (0x80 >> bit)) {
            // MSB of byte 0 is PID base+1, then onwards (matches python-OBD)
            const pidNum = base + i * 8 + bit + 1;
            supported.add(`1:${pidNum.toString(16).padStart(2, "0").toUpperCase()}`);
          }
        }
      }
    }
    return supported;
  }

  close() {
    try {
      this.transport.close();
    } catch (err) {
      console.debug("transport close failed", err);
    }
  }
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = { Elm327, Elm327Error };
}
