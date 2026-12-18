/* -*- coding: utf-8 -*-
 * session.js - live-data session engine (mirror of obd_shared/session.py).
 *
 * Responsibilities (identical to the Python engine):
 *   - connect / auto-reconnect with exponential backoff
 *   - poll loop at the dashboard interval (default 2 s from pids.json)
 *   - unsupported-PID handling: 3 consecutive misses -> dormant 60 s
 *   - periodic MIL/status + stored/pending DTC refresh
 *   - accumulate CSV rows (same columns as the Android logger)
 *
 * The adapter passed in implements the VehicleAdapter contract:
 *   connect() / disconnect() / connected / readPids(pids) /
 *   readStatus() / readDtcs()            (all may be async)
 */
"use strict";

const SessionState = {
  DISCONNECTED: "disconnected",
  CONNECTING: "connecting",
  CONNECTED: "connected",
  RECONNECTING: "reconnecting",
};

class AdapterError extends Error {
  constructor(message) {
    super(message);
    this.name = "AdapterError";
  }
}

class ObdSession {
  constructor(opts) {
    this.adapter = opts.adapter;
    this.defs = opts.defs;
    this.onState = opts.onState || (() => {});
    this.onReading = opts.onReading || (() => {});
    this.onDtcs = opts.onDtcs || (() => {});
    this.onError = opts.onError || (() => {});
    this.pollInterval = opts.pollInterval ||
      (this.defs.pollIntervalMs || 2000) / 1000;

    this.state = SessionState.DISCONNECTED;
    this.lastReading = {};
    this.lastStatus = {};
    this.lastDtcs = { stored: [], pending: [] };
    this.unsupported = new Set();

    this._stopped = true;
    this._loopPromise = null;
    this._health = new Map(); // key -> {misses, dormantUntil}
    this._pollCount = 0;
    this.csvRows = [];
  }

  /* --------------------------------------------------------- lifecycle */

  get running() {
    return !this._stopped;
  }

  _setState(state) {
    if (state === this.state) return;
    this.state = state;
    this.onState(state);
  }

  start() {
    if (!this._stopped) return;
    this._stopped = false;
    this._loopPromise = this._run();
  }

  async stop() {
    this._stopped = true;
    if (this._loopPromise) {
      try { await this._loopPromise; } catch (err) { /* loop error already surfaced */ }
      this._loopPromise = null;
    }
    try { this.adapter.disconnect(); } catch (err) { /* best effort */ }
    this._setState(SessionState.DISCONNECTED);
  }

  /* ------------------------------------------------------------ CSV */

  startLogging() {
    return this.csvRows.length; // rows persist; download() exports them all
  }

  csvText() {
    const cols = this.defs.csvColumns;
    const esc = (v) => {
      if (v == null) return "";
      if (typeof v === "boolean") return v ? "1" : "0";
      if (typeof v === "number") {
        return String(Math.round(v * 10000) / 10000);
      }
      const s = String(v);
      return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
    };
    const lines = [cols.join(",")];
    for (const row of this.csvRows) {
      lines.push(cols.map((c) => esc(row[c])).join(","));
    }
    return lines.join("\n");
  }

  downloadCsv() {
    if (this.csvRows.length === 0) return false;
    const stamp = new Date().toISOString().replace(/[:T]/g, "-").slice(0, 19);
    const blob = new Blob([this.csvText()], { type: "text/csv;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `obd_log_${stamp}.csv`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
    return true;
  }

  /* ------------------------------------------------------- main loop */

  async _run() {
    let backoff = 2;
    while (!this._stopped) {
      // --- connection management ---
      if (!this.adapter.connected) {
        this._setState(
          this.state === SessionState.DISCONNECTED
            ? SessionState.CONNECTING
            : SessionState.RECONNECTING
        );
        try {
          await this.adapter.connect();
          backoff = 2;
          this._health.clear();
          this._pollCount = 0;
          this.unsupported.clear();
          this._setState(SessionState.CONNECTED);
          await this._refreshDtcs();
          await this._refreshStatus();
        } catch (err) {
          this.onError(`connection failed: ${err.message}`);
          this._setState(SessionState.RECONNECTING);
          if (await this._sleep(backoff)) return;
          backoff = Math.min(backoff * 2, 30);
          continue;
        }
      }

      // --- one poll cycle ---
      try {
        const { reading, meta } = await this._pollOnce();
        this._logRow(reading);
        this.onReading(reading, meta);
      } catch (err) {
        this.onError(`link lost: ${err.message}`);
        try { this.adapter.disconnect(); } catch (e) { /* ignore */ }
        this._setState(SessionState.RECONNECTING);
        if (await this._sleep(backoff)) return;
        backoff = Math.min(backoff * 2, 30);
        continue;
      }

      if (await this._sleep(this.pollInterval)) return;
    }
  }

  /** @returns {Promise<boolean>} true when stopped during the wait */
  _sleep(seconds) {
    return new Promise((resolve) => {
      if (this._stopped) { resolve(true); return; }
      const deadline = performance.now() + seconds * 1000;
      const iv = setInterval(() => {
        if (this._stopped || performance.now() >= deadline) {
          clearInterval(iv);
          resolve(this._stopped);
        }
      }, 50);
    });
  }

  /* -------------------------------------------------------- polling */

  _activePids() {
    const now = performance.now() / 1000;
    return this.defs.pids.filter((p) => {
      const h = this._health.get(p.key);
      return !(h && h.dormantUntil > now);
    });
  }

  async _pollOnce() {
    this._pollCount += 1;
    const active = this._activePids();
    const values = active.length ? await this.adapter.readPids(active) : {};

    const now = performance.now() / 1000;
    const dormantNow = [];
    for (const pid of active) {
      const value = Object.prototype.hasOwnProperty.call(values, pid.key)
        ? values[pid.key]
        : null;
      let h = this._health.get(pid.key);
      if (!h) { h = { misses: 0, dormantUntil: 0 }; this._health.set(pid.key, h); }
      if (value == null) {
        h.misses += 1;
        if (h.misses >= 3) {
          h.dormantUntil = now + 60;
          dormantNow.push(pid.key);
        }
      } else {
        h.misses = 0;
      }
    }
    this.unsupported = new Set(
      [...this._health.entries()].filter(([, h]) => h.dormantUntil > now)
        .map(([k]) => k)
    );

    const reading = {
      timestamp_iso: new Date().toISOString(),
      epoch_ms: Date.now(),
    };
    for (const pid of this.defs.pids) {
      if (Object.prototype.hasOwnProperty.call(values, pid.key)) {
        reading[pid.key] = values[pid.key];
      } else if (this.unsupported.has(pid.key)) {
        reading[pid.key] = null; // known unsupported -> blank, no stale data
      } else {
        reading[pid.key] = this.lastReading[pid.key] ?? null; // resting
      }
    }
    OBD.applyDerived(this.defs, reading);

    const meta = {
      poll: this._pollCount,
      unsupported: [...this.unsupported].sort(),
      dormantNow,
      probed: active.map((p) => p.key),
    };

    if (this._pollCount === 1 || this._pollCount % 5 === 0) {
      await this._refreshStatus();
    }
    reading.mil = this.lastStatus.mil ?? null;
    reading.dtc_count = this.lastStatus.dtc_count ?? null;
    if (this._pollCount === 1 ||
        this._pollCount % Math.max(1, this.defs.dtcRefreshPolls) === 0) {
      await this._refreshDtcs();
    }

    this.lastReading = reading;
    return { reading, meta };
  }

  async _refreshStatus() {
    try {
      const status = await this.adapter.readStatus();
      if (status && Object.keys(status).length) this.lastStatus = status;
    } catch (err) {
      if (err instanceof AdapterError) throw err;
      console.debug("status read failed", err);
    }
  }

  async _refreshDtcs() {
    try {
      const report = await this.adapter.readDtcs();
      this.lastDtcs = report;
      this.onDtcs(report);
    } catch (err) {
      if (err instanceof AdapterError) throw err;
      console.debug("DTC read failed", err);
    }
  }

  _logRow(reading) {
    const row = { ...reading };
    row.mil = this.lastStatus.mil ?? null;
    row.dtc_count = this.lastStatus.dtc_count ?? null;
    row.dtc_stored = (this.lastDtcs.stored || []).map((e) => e.code).join("; ");
    row.dtc_pending = (this.lastDtcs.pending || []).map((e) => e.code).join("; ");
    this.csvRows.push(row);
    // keep memory bounded on long drives (~3 h at 2 s cadence)
    if (this.csvRows.length > 6000) this.csvRows.splice(0, this.csvRows.length - 6000);
  }
}

/* -------------------------------------------------------- RealAdapter */

/**
 * VehicleAdapter on top of Elm327 + any byte transport.
 * Mirrors android/obd_adapter.py (python-OBD) behaviour: the supported-PID
 * bitmap is read once at connect so unsupported PIDs cost no bus traffic;
 * Mode-22 custom PIDs (TDI extension point) are always probed.
 */
class RealAdapter {
  constructor(elm) {
    this.elm = elm;
    this.describe = `ELM327 ${elm.adapterId || ""} · proto ${elm.protocolId || "?"}`;
    this.supported = null; // Set of "1:0C"
  }

  async connect() {
    if (!this.elm.transport.isOpen()) throw new AdapterError("transport closed");
    if (this.elm.adapterId) return; // already initialised
    await this.elm.init();
    this.supported = await this.elm.detectSupported();
  }

  get connected() {
    return this.elm.transport.isOpen() && !!this.elm.adapterId;
  }

  disconnect() {
    this.elm.close();
  }

  /**
   * UDS line sender for the VW tune tab: async (cmd) => string[].
   * Same serialized command path the dashboard uses (elm.command).
   */
  udsCommand() {
    return (cmd, timeoutMs) => this.elm.command(cmd, timeoutMs || 4000);
  }

  async readPids(pids) {
    if (!this.elm.transport.isOpen()) throw new AdapterError("transport closed");
    const out = {};
    for (const pid of pids) {
      if (pid.mode === 1 && this.supported &&
          !this.supported.has(`1:${pid.pidHex.toUpperCase()}`)) {
        out[pid.key] = null; // bitmap says no
        continue;
      }
      try {
        const data = await this.elm.queryPid(pid.mode, pid.pid);
        out[pid.key] = data ? OBD.decodeRaw(pid, data) : null;
      } catch (err) {
        if (err instanceof Elm327Error && err.kind === "closed") {
          throw new AdapterError("adapter disconnected");
        }
        if (err instanceof Elm327Error && err.kind === "timeout") {
          out[pid.key] = null; // slow ECU answer -> let dormancy handle it
          continue;
        }
        throw new AdapterError(err.message);
      }
    }
    if (!this.elm.transport.isOpen()) throw new AdapterError("transport closed");
    return out;
  }

  /** rethrow transport losses as AdapterError so the session reconnects */
  _asAdapterError(err) {
    if (err instanceof Elm327Error && err.kind === "closed") {
      return new AdapterError("adapter disconnected");
    }
    return err;
  }

  async readStatus() {
    try {
      const data = await this.elm.queryPid(1, 0x01);
      if (!data || data.length === 0) return {};
      return OBD.statusByteA(data[0]);
    } catch (err) {
      throw this._asAdapterError(err);
    }
  }

  async readDtcs() {
    let storedPayload;
    let pendingPayload;
    try {
      storedPayload = await this.elm.readDtcPayload("03");
      pendingPayload = await this.elm.readDtcPayload("07");
    } catch (err) {
      throw this._asAdapterError(err);
    }
    if (storedPayload === null && pendingPayload === null) {
      return { stored: [], pending: [] };
    }
    return {
      stored: OBD.decorateDtcCodes(OBD.parseDtcPayload(storedPayload || new Uint8Array(), 0x43)),
      pending: OBD.decorateDtcCodes(OBD.parseDtcPayload(pendingPayload || new Uint8Array(), 0x47)),
    };
  }
}

const Sessions = { ObdSession, SessionState, AdapterError, RealAdapter };
if (typeof module !== "undefined" && module.exports) {
  module.exports = Sessions;
}
