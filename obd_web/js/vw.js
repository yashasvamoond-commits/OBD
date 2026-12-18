/* -*- coding: utf-8 -*-
 * vw.js - stage -> tune -> deploy workflow for VW coding/adaptation records.
 *
 * JavaScript mirror of shared/python/obd_shared/coding.py - keep behaviour
 * in sync (tests/js/uds.test.mjs covers the same vectors).
 *
 * Safety model:
 *   - risk tiers: restricted refuses to stage, caution needs confirm=true
 *     at BOTH tune and deploy;
 *   - stage freezes the live record as original (nothing is written);
 *   - deploy is compare-and-swap: re-reads first, refuses if the record
 *     changed since staging;
 *   - read-back verify after every write + rollback writes the backup back;
 *   - every step appends to an audit log (localStorage on the web).
 *
 * No ECU flashing - adaptation / long-coding records only.
 */
"use strict";

class VwStageError extends Error {
  constructor(message) {
    super(message);
    this.name = "VwStageError";
  }
}

class VwRisk extends VwStageError {}

/* ------------------------------------------------------- pure byte math */

function vwApplyBitChange(original, byteIdx, bit, on) {
  if (byteIdx < 0 || byteIdx >= original.length) {
    throw new VwStageError(
      `byte ${byteIdx} outside record (length ${original.length})`);
  }
  if (bit < 0 || bit > 7) throw new VwStageError(`bit ${bit} out of range 0-7`);
  const out = Uint8Array.from(original);
  out[byteIdx] = on
    ? (out[byteIdx] | (1 << bit)) & 0xff
    : (out[byteIdx] & ~(1 << bit)) & 0xff;
  return out;
}

function vwApplyEnumChange(original, encoding, value) {
  const offset = (encoding && encoding.offset) || 0;
  const width = (encoding && encoding.width) || 1;
  if (offset < 0 || width < 1 || offset + width > original.length) {
    throw new VwStageError(
      `enum field [${offset}:${offset + width}] outside record ` +
      `(length ${original.length})`);
  }
  if (value < 0 || value >= (1 << (8 * width))) {
    throw new VwStageError(`value ${value} does not fit in ${width} byte(s)`);
  }
  const out = Uint8Array.from(original);
  for (let i = 0; i < width; i++) {
    const shift = 8 * (width - 1 - i);  // big-endian, matches UDS layout
    out[offset + i] = (value >> shift) & 0xff;
  }
  return out;
}

function vwDiffHex(oldB, newB) {
  const a = udsBytesToHex(oldB);
  const b = udsBytesToHex(newB);
  return a === b ? `${a} (no change)` : `${a} -> ${b}`;
}

/* -------------------------------------------------------------- catalog */

class VwCatalog {
  constructor(data) {
    this.data = data;
    this.modules = data.modules || [];
    this.features = data.features || [];
    this.guidance = data.guidance || {};
    this.scanRanges = data.did_scan_ranges || [];
    this._byKey = new Map(this.features.map((f) => [f.key, f]));
    this._mods = new Map(this.modules.map((m) => [m.id, m]));
  }

  static async load(url) {
    let target = url;
    if (!target) {
      // Resolve like core.js does: page lives at /obd_web/, definitions at
      // /shared/definitions (repo root) - a bare relative path would 404.
      target = (typeof OBD !== "undefined" && OBD.definitionsBase)
        ? `${OBD.definitionsBase()}/vw_adaptations.json`
        : "../shared/definitions/vw_adaptations.json";
    }
    const res = await fetch(target);
    if (!res.ok) throw new Error(`catalog HTTP ${res.status}`);
    return new VwCatalog(await res.json());
  }

  feature(key) {
    const f = this._byKey.get(key);
    if (!f) throw new VwStageError(`unknown feature ${key}`);
    return f;
  }

  module(moduleId) {
    const m = this._mods.get(moduleId);
    if (!m) throw new VwStageError(`unknown module ${moduleId}`);
    return m;
  }

  pathFor(feature, index) {
    const paths = feature.paths || [];
    if (!paths.length) {
      throw new VwStageError(
        `${feature.key}: no writable paths (restricted feature)`);
    }
    index = index || 0;
    if (index < 0 || index >= paths.length) {
      throw new VwStageError(`path index ${index} out of range`);
    }
    return paths[index];
  }

  featuresByTier() {
    const out = { safe: [], caution: [], restricted: [] };
    for (const f of this.features) {
      (out[f.tier || "safe"] || out.safe).push(f);
    }
    return out;
  }
}

/* --------------------------------------------- persistence (localStorage) */

/* localStorage shim: node tests (and private-mode browsers) fall back to
 * an in-memory store so the workflow still runs end to end. */
const _vwMemory = {};
function _vwStorage() {
  if (typeof localStorage !== "undefined") return localStorage;
  return {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(_vwMemory, k)
      ? _vwMemory[k] : null),
    setItem: (k, v) => { _vwMemory[k] = String(v); },
    removeItem: (k) => { delete _vwMemory[k]; },
  };
}

class VwStore {
  constructor() {
    this.overrides = VwStore._read("vw.didOverrides", {});
    this.profiles = VwStore._read("vw.profiles", {});
    this.audit = VwStore._read("vw.audit", []);
  }

  static _read(key, fallback) {
    try {
      const raw = _vwStorage().getItem(key);
      return raw ? JSON.parse(raw) : fallback;
    } catch (err) {
      return fallback;
    }
  }

  static _write(key, value) {
    try {
      _vwStorage().setItem(key, JSON.stringify(value));
    } catch (err) {
      /* quota - audit still works in-memory for this instance */
    }
  }

  getOverride(key) {
    const raw = this.overrides[key];
    if (raw == null) return null;
    try {
      return parseInt(raw, 0);
    } catch (err) {
      return null;
    }
  }

  setOverride(key, did) {
    this.overrides[key] = `0x${did.toString(16).toUpperCase().padStart(4, "0")}`;
    VwStore._write("vw.didOverrides", this.overrides);
  }

  saveProfile(profile) {
    this.profiles[profile.key] = profile;
    VwStore._write("vw.profiles", this.profiles);
  }

  loadProfile(key) {
    const p = this.profiles[key];
    if (!p) throw new VwStageError(`nothing staged for ${key} - stage first`);
    return p;
  }

  dropProfile(key) {
    delete this.profiles[key];
    VwStore._write("vw.profiles", this.profiles);
  }

  logAudit(action, fields) {
    const entry = Object.assign(
      { ts: Date.now() / 1000, iso: new Date().toISOString(), action },
      fields || {});
    this.audit.push(entry);
    if (this.audit.length > 400) this.audit = this.audit.slice(-400);
    VwStore._write("vw.audit", this.audit);
    return entry.iso;
  }

  tailAudit(n) {
    return this.audit.slice(-(n || 8));
  }
}

/* ------------------------------------------------------------- workflow */

class VwManager {
  /** clientFactory(moduleId) -> UdsClient (wired to the active link). */
  constructor(catalog, store, clientFactory) {
    this.catalog = catalog;
    this.store = store;
    this._clientFactory = clientFactory;
  }

  resolveDid(featureKey, path) {
    const override = this.store.getOverride(featureKey);
    if (override != null) return override;
    const raw = path.did;
    if (raw == null) {
      throw new VwStageError(
        `DID not set for ${featureKey} - copy it from your VCDS ` +
        "label file / OBDeleven info and save it in the DID field");
    }
    return parseInt(raw, 0);
  }

  _checkTier(feature, stage) {
    const tier = feature.tier || "safe";
    if (tier === "restricted") {
      throw new VwRisk(
        `${feature.title}: restricted - ${feature.effect || ""}`);
    }
    if (stage && feature.read_only) {
      throw new VwRisk(
        `${feature.title}: read-only feature, nothing to stage`);
    }
  }

  async readRecord(featureKey, pathIndex) {
    const feature = this.catalog.feature(featureKey);
    const path = this.catalog.pathFor(feature, pathIndex || 0);
    const did = this.resolveDid(featureKey, path);
    const client = this._clientFactory(feature.module);
    return client.readDid(did);
  }

  async stage(featureKey, pathIndex) {
    const feature = this.catalog.feature(featureKey);
    this._checkTier(feature, true);
    const path = this.catalog.pathFor(feature, pathIndex || 0);
    const did = this.resolveDid(featureKey, path);
    const client = this._clientFactory(feature.module);

    try {
      await client.sessionControl(0x03);
    } catch (err) {
      /* modules that answer reads without a session switch carry on */
    }
    const original = await client.readDid(did);

    const profile = {
      key: featureKey,
      title: feature.title || featureKey,
      moduleId: feature.module,
      tier: feature.tier || "safe",
      pathIndex: pathIndex || 0,
      via: path.via || "long_coding",
      did,
      originalHex: udsBytesToHex(original),
      newHex: "",
      byte: path.byte == null ? null : path.byte,
      bit: path.bit == null ? null : path.bit,
      encoding: path.encoding || {},
      created: Date.now() / 1000,
      tuned: false,
    };
    this.store.saveProfile(profile);
    this.store.logAudit("stage", {
      feature: featureKey, module: feature.module,
      did: `0x${did.toString(16)}`, original: profile.originalHex,
      tier: profile.tier,
    });
    return profile;
  }

  async tune(featureKey, opts) {
    opts = opts || {};
    const profile = this.store.loadProfile(featureKey);
    const feature = this.catalog.feature(featureKey);
    if (profile.tier === "caution" && !opts.confirm) {
      throw new VwRisk(
        `${profile.title}: caution-tier change - confirm once you have ` +
        "double-checked the byte/bit");
    }
    const original = udsHexToBytes(profile.originalHex);
    let next;

    if (opts.bytesHex != null) {
      next = udsHexToBytes(opts.bytesHex);
      if (next.length !== original.length) {
        throw new VwStageError(
          `record length changed (${original.length} -> ${next.length}); ` +
          "a tune must keep the record length");
      }
    } else if (opts.on != null ||
               (opts.byteIdx != null && opts.bit != null)) {
      const byteIdx = opts.byteIdx == null ? profile.byte : opts.byteIdx;
      const bit = opts.bit == null ? profile.bit : opts.bit;
      next = vwApplyBitChange(original, byteIdx, bit,
                              opts.on == null ? true : opts.on);
    } else if (opts.value != null) {
      next = vwApplyEnumChange(original, profile.encoding || {}, opts.value);
    } else {
      throw new VwStageError("tune needs value, byte/bit/on, or bytesHex");
    }

    if (udsBytesToHex(next) === profile.originalHex) {
      throw new VwStageError("tune produces no change - nothing to deploy");
    }

    profile.newHex = udsBytesToHex(next);
    profile.tuned = true;
    this.store.saveProfile(profile);
    this.store.logAudit("tune", {
      feature: featureKey, original: profile.originalHex,
      new: profile.newHex, diff: vwDiffHex(original, next),
    });
    return profile;
  }

  async deploy(featureKey, opts) {
    opts = opts || {};
    const profile = this.store.loadProfile(featureKey);
    const feature = this.catalog.feature(featureKey);
    this._checkTier(feature, false);
    if (!profile.tuned || !profile.newHex) {
      throw new VwStageError(`${featureKey}: stage and tune first`);
    }
    if (profile.tier === "caution" && !opts.confirm) {
      throw new VwRisk(
        `${profile.title}: caution-tier deploy - confirm required`);
    }

    const client = this._clientFactory(profile.moduleId);
    try {
      await client.sessionControl(0x03);
    } catch (err) {
      /* some modules accept writes without a session switch */
    }

    const original = udsHexToBytes(profile.originalHex);
    const next = udsHexToBytes(profile.newHex);

    // 1) compare-and-swap: record must still be what we staged
    const current = await client.readDid(profile.did);
    if (udsBytesToHex(current) !== profile.originalHex) {
      this.store.logAudit("deploy_refused", {
        feature: featureKey, reason: "record changed since stage",
        staged: profile.originalHex, current: udsBytesToHex(current),
      });
      throw new VwStageError(
        "record changed since it was staged " +
        `(${vwDiffHex(original, current)}) - re-stage before deploying`);
    }

    // 2) write + read-back verify
    try {
      await client.writeDid(profile.did, next);
    } catch (err) {
      this.store.logAudit("deploy_failed", {
        feature: featureKey, stage: "write", error: err.message,
      });
      throw new VwStageError(`write rejected: ${err.message}`);
    }

    let readback;
    try {
      readback = await client.readDid(profile.did);
    } catch (err) {
      this.store.logAudit("deploy_failed", {
        feature: featureKey, stage: "readback", error: err.message,
        backup: profile.originalHex,
      });
      throw new VwStageError(
        `write sent but read-back failed (${err.message}); backup ` +
        `preserved: ${profile.originalHex}`);
    }

    const verified = udsBytesToHex(readback) === profile.newHex;
    const auditId = this.store.logAudit("deploy", {
      feature: featureKey,
      did: `0x${profile.did.toString(16).padStart(4, "0")}`,
      backup: profile.originalHex, written: profile.newHex,
      readback: udsBytesToHex(readback), verified,
    });
    if (!verified) {
      throw new VwStageError(
        `module kept a different value (${udsBytesToHex(readback)}); ` +
        `original backup: ${profile.originalHex}`);
    }
    return {
      feature: featureKey, did: profile.did,
      backupHex: profile.originalHex, writtenHex: profile.newHex,
      verified: true, auditId,
    };
  }

  async rollback(featureKey) {
    const profile = this.store.loadProfile(featureKey);
    const client = this._clientFactory(profile.moduleId);
    const original = udsHexToBytes(profile.originalHex);

    try {
      await client.sessionControl(0x03);
    } catch (err) {
      /* ignore */
    }

    const current = await client.readDid(profile.did);
    if (udsBytesToHex(current) === profile.originalHex) {
      this.store.logAudit("rollback", {
        feature: featureKey, note: "already at original", verified: true,
      });
      return {
        feature: featureKey, did: profile.did,
        backupHex: profile.originalHex, writtenHex: profile.originalHex,
        verified: true, auditId: "noop",
      };
    }

    await client.writeDid(profile.did, original);
    const readback = await client.readDid(profile.did);
    const verified = udsBytesToHex(readback) === profile.originalHex;
    const auditId = this.store.logAudit("rollback", {
      feature: featureKey,
      did: `0x${profile.did.toString(16).padStart(4, "0")}`,
      restored: profile.originalHex, readback: udsBytesToHex(readback),
      verified,
    });
    if (!verified) {
      throw new VwStageError(
        `rollback read-back mismatch (${udsBytesToHex(readback)})`);
    }
    this.store.dropProfile(featureKey);
    return {
      feature: featureKey, did: profile.did,
      backupHex: profile.originalHex, writtenHex: profile.originalHex,
      verified: true, auditId,
    };
  }

  async scanDids(moduleId) {
    const dids = [];
    for (const r of this.catalog.scanRanges) {
      const start = parseInt(r.start, 0);
      const end = parseInt(r.end, 0);
      for (let d = start; d <= end; d++) dids.push(d);
    }
    const client = this._clientFactory(moduleId);
    try {
      await client.sessionControl(0x03);
    } catch (err) {
      /* ignore */
    }
    return client.readDids(dids);
  }
}

/* ---------------------------------------------------------- demo transport */

/**
 * Canned ELM327 command function for demo mode - mirrors the Python
 * SimulatedAdapter.uds_raw_send so the whole stage->deploy flow is
 * clickable without a car.
 */
function VwDemoCommand() {
  const records = {
    0x0600: [0x41, 0x0f, 0x01],
    0xf190: Array.from("VWZ0Z0T0000001").map((c) => c.charCodeAt(0)),
  };
  const writes = [];
  return async function demoCommand(cmd) {
    const t = String(cmd).trim().toUpperCase();
    if (t.startsWith("AT")) return ["OK"];
    if (t.startsWith("10")) return [`728 02 50 ${t.slice(2, 4)}`];
    if (t.startsWith("3E")) return [];
    if (t.startsWith("22") && t.length >= 6) {
      const did = parseInt(t.slice(2, 6), 16);
      const rec = records[did];
      if (!rec) return ["728 03 7F 22 31"];
      const resp = [0x62, (did >> 8) & 0xff, did & 0xff].concat(rec);
      return ["728 " + resp.map((b) =>
        b.toString(16).toUpperCase().padStart(2, "0")).join(" ")];
    }
    if (t.startsWith("2E") && t.length >= 6) {
      const did = parseInt(t.slice(2, 6), 16);
      const data = udsHexToBytes(t.slice(6));
      records[did] = Array.from(data);
      writes.push([did, Array.from(data)]);
      const resp = [0x6e, (did >> 8) & 0xff, did & 0xff].concat(Array.from(data));
      return ["728 " + resp.map((b) =>
        b.toString(16).toUpperCase().padStart(2, "0")).join(" ")];
    }
    return ["?"];
  };
}

/* Node test hook (browser: globals come from the classic script scope). */
if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    VwStageError, VwRisk,
    vwApplyBitChange, vwApplyEnumChange, vwDiffHex,
    VwCatalog, VwStore, VwManager, VwDemoCommand,
  };
}
