/* -*- coding: utf-8 -*-
 * uds.js - minimal UDS (ISO 14229) client for VW feature unlocking.
 *
 * JavaScript mirror of shared/python/obd_shared/uds.py - keep behaviour in
 * sync (tests/js/uds.test.mjs exercises the same vectors as tests/test_uds.py).
 *
 * The only transport contract is:
 *    exchange(payloadHex) -> Promise<string>   // "220600" -> raw answer text
 *
 * Services: 0x10 session (extended only), 0x22 read, 0x2E write, 0x3E.
 * Writes are only ever issued by vw.js after its stage/deploy risk gates.
 */
"use strict";

const UDS_NRC_NAMES = {
  0x10: "generalReject",
  0x11: "serviceNotSupported",
  0x12: "subFunctionNotSupported",
  0x13: "incorrectMessageLengthOrFormat",
  0x14: "responseTooLong",
  0x21: "busyRepeatRequest",
  0x22: "conditionsNotCorrect",
  0x24: "requestSequenceError",
  0x25: "noResponseFromNetwork",
  0x31: "requestOutOfRange",
  0x32: "securityAccessDenied",
  0x33: "securityAccessDenied",
  0x35: "invalidKey",
  0x36: "exceedNumberOfAttempts",
  0x37: "requiredTimeDelayNotExpired",
  0x70: "uploadDownloadNotAccepted",
  0x71: "transferDataSuspended",
  0x72: "generalProgrammingFailure",
  0x73: "wrongBlockSequenceCounter",
  0x78: "requestCorrectlyReceivedResponsePending",
  0x7E: "subFunctionNotSupportedInCurrentSession",
  0x7F: "serviceNotSupportedInCurrentSession",
};

class UdsError extends Error {
  constructor(message, raw) {
    super(message);
    this.name = "UdsError";
    this.raw = raw || "";
  }
}

class UdsNrc extends UdsError {
  constructor(sid, nrc, raw) {
    const name = UDS_NRC_NAMES[nrc] || `nrc_0x${nrc.toString(16)}`;
    super(`NRC 0x${nrc.toString(16).padStart(2, "0")} (${name}) for ` +
          `service 0x${sid.toString(16).padStart(2, "0")}`, raw);
    this.name = "UdsNrc";
    this.sid = sid;
    this.nrc = nrc;
    this.nrcName = name;
  }
}

function udsHexToBytes(text) {
  const cleaned = String(text).replace(/[\s,]/g, "");
  if (cleaned.length % 2) {
    throw new UdsError(`odd-length hex string: ${text}`);
  }
  if (!/^[0-9a-fA-F]*$/.test(cleaned)) {
    throw new UdsError(`invalid hex string: ${text}`);
  }
  const out = new Uint8Array(cleaned.length / 2);
  for (let i = 0; i < out.length; i++) {
    out[i] = parseInt(cleaned.substr(i * 2, 2), 16);
  }
  return out;
}

function udsBytesToHex(bytes) {
  let s = "";
  for (const b of bytes) s += b.toString(16).toUpperCase().padStart(2, "0");
  return s;
}

const UDS_IGNORE_PREFIX = [
  "SEARCHING", "OK", "AT", "ELM", "OBD", "STOPPED", "UNABLE",
  "CAN ERROR", "DATA ERROR", "BUFFER", "NO DATA", "?",
];

function udsLineData(line) {
  let toks = line.replace(/[,\t]/g, " ").split(/\s+/).filter(Boolean);
  if (!toks.length) return null;
  if (toks[0].length === 3 && /^[0-9a-fA-F]{3}$/.test(toks[0])) {
    toks = toks.slice(1);
  }
  if (!toks.length) return null;
  if (!toks.every((t) => /^[0-9a-fA-F]{2}$/.test(t))) return null;
  return udsHexToBytes(toks.join(""));
}

function udsWanted(payload, expectSid) {
  if (!payload || !payload.length) return false;
  if (expectSid == null) return true;
  if (payload[0] === expectSid) return true;
  // NRC echoes the *request* sid (response sid - 0x40)
  if (payload[0] === 0x7f && payload.length >= 3) {
    const requestSid = expectSid >= 0x40 ? expectSid - 0x40 : expectSid;
    return payload[1] === requestSid;
  }
  return false;
}

/**
 * Extract UDS payloads from raw ELM327 answer text.
 * Pass 1: CAN auto-format on (default) - each line is a full payload.
 * Pass 2: only if nothing matched - explicit PCI framing (CAF0).
 */
function parseUdsFrames(text, expectSid) {
  const lines = [];
  for (const rawLine of String(text).replace(/\r/g, "\n").split("\n")) {
    const line = rawLine.trim();
    if (!line) continue;
    const upper = line.toUpperCase();
    if (UDS_IGNORE_PREFIX.some((p) => upper.startsWith(p))) continue;
    const data = udsLineData(line);
    if (data && data.length) lines.push(data);
  }

  // Pass 1: auto-formatted payloads
  let out = lines.filter((d) => udsWanted(d, expectSid));
  if (out.length) return out;

  // Pass 2: PCI framing - single / first / consecutive frames
  out = [];
  const partial = new Map();   // line index -> accumulated bytes
  const expected = new Map();  // line index -> total length
  lines.forEach((data, idx) => {
    const pci = data[0];
    if (pci >= 0x10 && pci <= 0x13 && data.length >= 2) {
      const total = ((pci & 0x0f) << 8) | data[1];
      partial.set(idx, Array.from(data.slice(2)));
      expected.set(idx, total);
      return;
    }
    if (pci >= 0x20 && pci <= 0x2f) {
      let key = null;
      for (const k of partial.keys()) if (k < idx && (key === null || k > key)) key = k;
      if (key !== null) {
        const acc = partial.get(key).concat(Array.from(data.slice(1)));
        if (acc.length >= expected.get(key)) {
          out.push(Uint8Array.from(acc.slice(0, expected.get(key))));
          partial.delete(key);
          expected.delete(key);
        } else {
          partial.set(key, acc);
        }
      }
      return;
    }
    if (pci <= 0x07 && data.length >= 1 + pci) {
      const payload = data.slice(1, 1 + pci);
      if (udsWanted(payload, expectSid)) out.push(Uint8Array.from(payload));
      return;
    }
    if (udsWanted(data, expectSid)) out.push(data);
  });
  for (const key of Array.from(partial.keys()).sort((a, b) => a - b)) {
    out.push(Uint8Array.from(partial.get(key)));
  }
  return out;
}

/** High-level DID operations on one module (async exchange). */
class UdsClient {
  constructor(exchange, name) {
    this.exchange = exchange;      // async (payloadHex) => string
    this.name = name || "module";
  }

  async _roundtrip(payload, expectSid) {
    let text;
    try {
      text = await this.exchange(payload);
    } catch (err) {
      if (err instanceof UdsError) throw err;
      throw new UdsError(`${this.name}: exchange failed: ${err.message}`);
    }
    const frames = parseUdsFrames(text, expectSid);
    if (!frames.length) {
      const raw = String(text || "").trim().slice(0, 120);
      throw new UdsError(
        `${this.name}: no UDS response for ${payload} (raw: ${raw})`, text);
    }
    for (const frame of frames) {
      if (frame[0] === expectSid) return frame;
    }
    const frame = frames[0];
    if (frame[0] === 0x7f && frame.length >= 3) {
      throw new UdsNrc(frame[1], frame[2], text);
    }
    throw new UdsError(
      `${this.name}: unexpected response ${udsBytesToHex(frame)}`, text);
  }

  async sessionControl(mode) {
    mode = mode == null ? 0x03 : mode;
    if (mode === 0x02) {
      throw new UdsError("programming session (0x02) is not allowed here");
    }
    return this._roundtrip(`10${mode.toString(16).toUpperCase().padStart(2, "0")}`, 0x50);
  }

  async testerPresent() {
    try {
      await this.exchange("3E80");
    } catch (err) {
      /* silence is the documented answer for suppressPosRsp */
    }
  }

  async readDid(did) {
    const didHex = did.toString(16).toUpperCase().padStart(4, "0");
    const resp = await this._roundtrip(`22${didHex}`, 0x62);
    if (resp.length < 3) {
      throw new UdsError(`${this.name}: short read response for DID ${didHex}`);
    }
    if (resp[1] !== (did >> 8) || resp[2] !== (did & 0xff)) {
      throw new UdsError(
        `${this.name}: DID echo mismatch (wanted ${didHex}, got ` +
        `${resp[1].toString(16)}${resp[2].toString(16)})`);
    }
    return resp.slice(3);
  }

  async writeDid(did, data) {
    if (!data || !data.length) throw new UdsError("refusing to write an empty record");
    const didHex = did.toString(16).toUpperCase().padStart(4, "0");
    const payload = `2E${didHex}` + udsBytesToHex(data);
    const resp = await this._roundtrip(payload, 0x6e);
    if (resp.length >= 3 &&
        (resp[1] !== (did >> 8) || resp[2] !== (did & 0xff))) {
      throw new UdsError(`${this.name}: write DID echo mismatch`);
    }
    return resp.length > 3 ? resp.slice(3) : new Uint8Array(0);
  }

  async readDids(dids) {
    const out = new Map();
    for (const did of dids) {
      try {
        out.set(did, await this.readDid(did));
      } catch (err) {
        out.set(did, null);  // NRC / unsupported -> null, keep scanning
      }
    }
    return out;
  }
}

/**
 * Sequences the ELM327 AT state around raw UDS payloads.
 * command(cmd) -> Promise<string[]> is elm327.command bound to the adapter.
 * Headers stay ON for the batch; end() restores ATH0 + 7DF so the poll
 * loop keeps working.
 */
class UdsLink {
  constructor(command) {
    this._command = command;
    this._current = null;
  }

  async begin() {
    await this._command("ATH1");
    this._current = null;
  }

  async select(reqId) {
    const rid = String(reqId).toUpperCase().replace(/^0X/, "");
    if (this._current !== rid) {
      await this._command(`ATSH${rid}`);
      this._current = rid;
    }
  }

  async exchange(payloadHex, reqId) {
    await this.select(reqId);
    const lines = await this._command(payloadHex);
    return (lines || []).join("\n");
  }

  async end() {
    try {
      await this._command("ATH0");
      await this._command("ATSH7DF");
    } finally {
      this._current = null;
    }
  }
}

/* Node test hook (browser: globals come from the classic script scope). */
if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    UDS_NRC_NAMES, UdsError, UdsNrc,
    udsHexToBytes, udsBytesToHex, parseUdsFrames,
    UdsClient, UdsLink,
  };
}
