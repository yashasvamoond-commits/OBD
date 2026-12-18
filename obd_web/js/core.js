/* -*- coding: utf-8 -*-
 * core.js - shared OBD-II definitions + decoders for the iOS/web dashboard.
 *
 * JavaScript mirror of shared/python/obd_shared/{definitions,dtc}.py.
 * Both platforms read the SAME JSON (shared/definitions/*.json), so keep the
 * decoder implementations here in step with the Python ones - the vectors in
 * tests/vectors.py are asserted against both (tests/js/core.test.mjs).
 */
"use strict";

const OBD = {
  defs: null,       // parsed pids.json
  dtcDb: null,      // {codes: {P0401: "..."}}
};

/** Fetch the canonical definition files (must be served over HTTP). */
OBD.load = async function () {
  const base = OBD.definitionsBase();
  const [pidsRes, dtcRes] = await Promise.all([
    fetch(base + "/pids.json"),
    fetch(base + "/dtc_descriptions.json"),
  ]);
  if (!pidsRes.ok) throw new Error(`pids.json not found (${pidsRes.status})`);
  OBD.defs = OBD.normalizeDefs(await pidsRes.json());
  if (dtcRes.ok) {
    OBD.dtcDb = await dtcRes.json();
  } else {
    OBD.dtcDb = { codes: {} };
    console.warn("dtc_descriptions.json missing - codes will show without text");
  }
  return OBD.defs;
};

/**
 * Where the JSON lives relative to this page:
 *   repo layout:  obd_web/index.html  ->  ../shared/definitions
 * The bridge and any static server must serve the repository root.
 */
OBD.definitionsBase = function () {
  return new URL("../shared/definitions", window.location.href).href.replace(/\/$/, "");
};

OBD.normalizeDefs = function (raw) {
  const defs = {
    vehicle: raw.vehicle || {},
    pollIntervalMs: raw.poll_interval_ms || 2000,
    dtcRefreshPolls: raw.dtc_refresh_polls || 15,
    status: raw.status || {},
    dtcModes: raw.dtc_modes || {},
    pids: (raw.pids || []).map((p) => ({
      key: p.key,
      mode: Number(p.mode),
      pid: parseInt(p.pid, 16),
      pidHex: p.pid,
      label: p.label,
      unit: p.unit || "",
      dataBytes: p.data_bytes || 1,
      decoder: p.decoder,
      group: p.group || "misc",
      hero: !!p.hero,
      tdiNote: p.tdi_note || "",
    })),
    derived: (raw.derived || []).map((d) => ({
      key: d.key,
      source: d.source,
      fn: d.fn,
      ambientKpa: d.ambient_kpa != null ? d.ambient_kpa : 101.3,
      label: d.label || d.key,
      unit: d.unit || "",
      tdiNote: d.tdi_note || "",
    })),
    customPidExample: raw.custom_pid_example || null,
  };
  defs.keys = defs.pids.map((p) => p.key);
  defs.csvColumns = ["timestamp_iso", "epoch_ms", ...defs.keys,
    ...defs.derived.map((d) => d.key), "mil", "dtc_count", "dtc_stored", "dtc_pending"];
  return defs;
};

OBD.pid = function (key) {
  return OBD.defs.pids.find((p) => p.key === key) || null;
};

/**
 * Decode a mode-01 response payload (bytes after `<mode+0x40> <pid>`).
 * Mirror of obd_shared.definitions.decode_raw().
 * @param {{decoder: object}} pid
 * @param {Uint8Array} data
 * @returns {number|null}
 */
OBD.decodeRaw = function (pid, data) {
  if (!data || data.length === 0) return null;
  const dec = pid.decoder || {};
  const fn = dec.fn;

  if (fn === "percent") {
    return (data[0] * 100) / 255;
  }
  if (fn === "percent_centered") {
    return ((data[0] - 128) * 100) / 128;
  }
  if (fn === "linear") {
    const src = dec.src || "a";
    let rawVal;
    if (src === "ab") {
      if (data.length < 2) return null;
      rawVal = data[0] * 256 + data[1];
    } else {
      rawVal = data[0];
    }
    return rawVal * Number(dec.scale != null ? dec.scale : 1) +
      Number(dec.offset != null ? dec.offset : 0);
  }
  console.warn("unknown decoder fn", fn, pid.key);
  return null;
};

/** Mirror of apply_derived(): turbo boost = MAP - ambient. */
OBD.applyDerived = function (defs, reading) {
  for (const d of defs.derived) {
    const base = reading[d.source];
    if (base == null) {
      reading[d.key] = null;
    } else if (d.fn === "map_minus_ambient") {
      reading[d.key] = Math.round((base - d.ambientKpa) * 100) / 100;
    } else {
      console.warn("unknown derived fn", d.fn);
      reading[d.key] = null;
    }
  }
  return reading;
};

/** PID 0x01 byte A: bit7 = MIL, bits0-6 = DTC count. */
OBD.statusByteA = function (b) {
  return { mil: !!(b & 0x80), dtc_count: b & 0x7f };
};

/* ------------------------------------------------------------------ DTCs */

const DTC_LETTERS = ["P", "C", "B", "U"];

/** Two raw DTC bytes -> "P0123" (null for padding). Mirror of dtc.py. */
OBD.decodeDtcBytes = function (a, b) {
  if (a === 0 && b === 0) return null;
  const letter = DTC_LETTERS[(a >> 6) & 0b11];
  const first = (a >> 4) & 0b11;
  const hex = (n) => n.toString(16).toUpperCase();
  return `${letter}${first}${hex(a & 0x0f)}${hex((b >> 4) & 0x0f)}${hex(b & 0x0f)}`;
};

/**
 * Parse a mode-03/07 payload starting at the response SID (0x43/0x47).
 * CAN frames carry a count byte (odd body length), legacy frames do not.
 * Mirror of dtc.py parse_dtc_payload().
 */
OBD.parseDtcPayload = function (bytes, responseSid = 0x43) {
  if (!bytes || bytes.length === 0 || bytes[0] !== responseSid) return [];
  const body = bytes.subarray(1);
  let pairs;
  if (body.length % 2 === 1) {
    const count = body[0];
    pairs = body.subarray(1, 1 + count * 2);
  } else {
    pairs = body;
  }
  const codes = [];
  for (let i = 0; i + 1 < pairs.length; i += 2) {
    const code = OBD.decodeDtcBytes(pairs[i], pairs[i + 1]);
    if (code && !codes.includes(code)) codes.push(code);
  }
  return codes;
};

/** Code -> description using the shared table (same one python-OBD ships). */
OBD.describeDtc = function (code) {
  const codes = (OBD.dtcDb && OBD.dtcDb.codes) || {};
  return codes[code] || "";
};

OBD.decorateDtcCodes = function (codes) {
  return codes.map((c) => ({ code: c, description: OBD.describeDtc(c) }));
};

// exposed for Node-based tests (tests/js/core.test.mjs)
if (typeof module !== "undefined" && module.exports) {
  module.exports = OBD;
}
