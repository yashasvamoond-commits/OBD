/* Node tests for the UDS client + VW stage/tune/deploy workflow.
 *
 * Mirrors tests/test_uds.py and tests/test_coding.py - both platforms
 * must behave identically. Loads the REAL catalog JSON from the repo.
 *
 * Run:  node tests/js/uds.test.mjs
 */
import { createRequire } from "module";
import assert from "assert";
import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";

const require = createRequire(import.meta.url);
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "..", "..");

const uds = require("../../obd_web/js/uds.js");
Object.assign(globalThis, uds);  // vw.js resolves these as globals (browser parity)
const {
  UdsError, UdsNrc, udsHexToBytes: hx, udsBytesToHex: toHex,
  parseUdsFrames, UdsClient, UdsLink,
} = uds;
const vw = require("../../obd_web/js/vw.js");
const {
  VwStageError, VwRisk, vwApplyBitChange, vwApplyEnumChange, vwDiffHex,
  VwCatalog, VwStore, VwManager, VwDemoCommand,
} = vw;

let passed = 0;
const groups = [];
function group(name, fn) {
  const before = passed;
  fn();
  groups.push(`${name}: ${passed - before} ok`);
}

const asyncGroups = [];
async function asyncGroup(name, fn) {
  const before = passed;
  await fn();
  asyncGroups.push(`${name}: ${passed - before} ok`);
}
function ok(cond, msg) {
  assert.ok(cond, msg);
  passed++;
}

/* ============================================================ parseFrames */

group("parseUdsFrames", () => {
  // CAN auto-format on, headers on
  let frames = parseUdsFrames("728 62 06 00 41 0F 01\r\n>", 0x62);
  ok(frames.length === 1 && toHex(frames[0]) === "620600410F01",
     "CAF + headers");

  // headers off
  frames = parseUdsFrames("62 F1 90 56 57 4F 30 30 31\r\n>", 0x62);
  ok(frames.length === 1 && frames[0][3] === 0x56, "CAF headers off");

  // PCI single frame fallback (CAF0)
  frames = parseUdsFrames("720 03 62 06 00\r\n>", 0x62);
  ok(frames.length === 1 && toHex(frames[0]) === "620600", "PCI single frame");

  // PCI multi-frame fallback
  frames = parseUdsFrames(
    "728 10 0D 62 F1 90 56 57 4F\r\n728 21 30 30 30 30 30 30 30\r\n>", 0x62);
  ok(frames.length === 1 &&
     toHex(frames[0]) === "62F19056574F30303030303030", "PCI multi-frame");

  // banners + echo skipped
  frames = parseUdsFrames(
    "SEARCHING...\r\n220600\r\nOK\r\n728 03 62 06 00\r\n>", 0x62);
  ok(frames.length === 1 && toHex(frames[0]) === "620600", "banners skipped");

  // foreign ECU filtered out
  frames = parseUdsFrames("7E8 03 41 0C 1A\r\n728 03 62 06 00\r\n>", 0x62);
  ok(frames.length === 1 && toHex(frames[0]) === "620600", "foreign ECU");

  // NRC for OUR request is kept (request sid = expect - 0x40)
  frames = parseUdsFrames("728 03 7F 22 31\r\n>", 0x62);
  ok(frames.length === 1 && frames[0][0] === 0x7f, "NRC kept for our sid");
});

/* ============================================================= UdsClient */

async function makeClient(handler) {
  return new UdsClient(async (payload) => handler(payload), "test-module");
}

await asyncGroup("UdsClient", async () => {
  // read ok
  let client = await makeClient((p) => {
    assert.strictEqual(p, "220600");
    return "728 06 62 06 00 41 0F 01\r\n>";
  });
  let rec = await client.readDid(0x0600);
  ok(toHex(rec) === "410F01", "readDid strips SID+DID echo");

  // NRC typed error
  client = await makeClient(() => "728 03 7F 22 33\r\n>");
  let nrcErr = null;
  try {
    await client.readDid(0x0600);
  } catch (err) {
    nrcErr = err;
  }
  ok(nrcErr instanceof UdsNrc, "NRC raises UdsNrc");
  ok(nrcErr && nrcErr.nrc === 0x33 && nrcErr.nrcName === "securityAccessDenied",
     "NRC code + name");

  // write roundtrip
  const seen = [];
  client = await makeClient((p) => {
    seen.push(p);
    return "728 06 6E 06 00 41 01 01\r\n>";
  });
  const out = await client.writeDid(0x0600, hx("410101"));
  ok(seen.length === 1 && seen[0] === "2E0600410101", "write payload");
  ok(toHex(out) === "410101", "write echo");

  // empty write refused
  client = await makeClient(() => "");
  let emptyErr = null;
  try {
    await client.writeDid(0x0600, new Uint8Array(0));
  } catch (err) {
    emptyErr = err;
  }
  ok(emptyErr instanceof UdsError, "empty write refused");

  // no response -> typed error with raw text
  client = await makeClient(() => "SEARCHING...\r\nNO DATA\r\n>");
  let noErr = null;
  try {
    await client.readDid(0x0600);
  } catch (err) {
    noErr = err;
  }
  ok(noErr instanceof UdsError && /NO DATA/.test(noErr.message),
     "no-response error carries raw");

  // programming session refused
  client = await makeClient(() => "728 02 50 02\r\n>");
  let progErr = null;
  try {
    await client.sessionControl(0x02);
  } catch (err) {
    progErr = err;
  }
  ok(progErr instanceof UdsError, "programming session refused");

  // extended session sends 1003
  const sessSeen = [];
  client = await makeClient((p) => {
    sessSeen.push(p);
    return "728 02 50 03\r\n>";
  });
  await client.sessionControl(0x03);
  ok(sessSeen.length === 1 && sessSeen[0] === "1003", "extended session");

  // batch maps NRC to null
  client = await makeClient((p) => (p === "22F186"
    ? "728 04 62 F1 86 03\r\n>"
    : "728 03 7F 22 31\r\n>"));
  const batch = await client.readDids([0xf186, 0xf400]);
  ok(batch.get(0xf186) && toHex(batch.get(0xf186)) === "03",
     "batch hit");
  ok(batch.get(0xf400) === null, "batch NRC -> null");
});

/* ================================================================ UdsLink */

await asyncGroup("UdsLink", async () => {
  const sent = [];
  const command = async (cmd) => {
    sent.push(cmd);
    if (cmd.startsWith("22")) return ["728 03 62 06 00"];
    return ["OK"];
  };
  const link = new UdsLink(command);
  await link.begin();
  const out = await link.exchange("220600", "0x720");
  await link.end();
  ok(sent[0] === "ATH1", "begin sends ATH1");
  ok(sent.includes("ATSH720"), "header set to module");
  ok(sent.includes("220600"), "payload sent");
  ok(sent[sent.length - 2] === "ATH0" && sent[sent.length - 1] === "ATSH7DF",
     "end restores OBD defaults");
  ok(out === "728 03 62 06 00", "exchange returns joined lines");

  // redundant header changes skipped
  const sent2 = [];
  const link2 = new UdsLink(async (c) => {
    sent2.push(c);
    return ["OK"];
  });
  await link2.begin();
  await link2.exchange("220600", "0x720");
  await link2.exchange("3E80", "0x720");
  ok(sent2.filter((c) => c.startsWith("ATSH")).length === 1,
     "header set once per batch");
});

/* ========================================================== pure byte math */

group("pure byte math", () => {
  const orig = hx("410F01");
  ok(toHex(vwApplyBitChange(orig, 1, 0, true)) === "410F01",
     "set bit already set = no-op");
  ok(toHex(vwApplyBitChange(orig, 1, 0, false)) === "410E01",
     "clear bit0 of 0x0F");
  ok(toHex(vwApplyBitChange(hx("410E01"), 1, 0, true)) === "410F01",
     "set bit back");

  let bitErr = null;
  try {
    vwApplyBitChange(hx("01"), 5, 0, true);
  } catch (err) {
    bitErr = err;
  }
  ok(bitErr instanceof VwStageError, "byte out of range");

  ok(toHex(vwApplyEnumChange(hx("0000"), { offset: 1, width: 1 }, 1)) ===
     "0001", "enum write");
  let enumErr = null;
  try {
    vwApplyEnumChange(hx("0000"), { offset: 1, width: 1 }, 256);
  } catch (err) {
    enumErr = err;
  }
  ok(enumErr instanceof VwStageError, "enum overflow");

  ok(vwDiffHex(hx("410F"), hx("410E")) === "410F -> 410E", "diff");
  ok(vwDiffHex(hx("01"), hx("01")).includes("no change"), "diff no-change");
});

/* ==================================================== catalog (real file) */

group("VwCatalog (repo JSON)", () => {
  const raw = fs.readFileSync(
    path.join(repoRoot, "shared", "definitions", "vw_adaptations.json"), "utf8");
  const cat = new VwCatalog(JSON.parse(raw));
  const keys = new Set(cat.features.map((f) => f.key));
  ok(keys.has("cluster_needle_sweep"), "needle sweep present");
  ok(keys.has("engine_power_tune"), "power tune present (restricted)");
  ok(cat.feature("engine_power_tune").tier === "restricted",
     "power tune is restricted");
  const groupsByTier = cat.featuresByTier();
  ok(groupsByTier.restricted.some((f) => f.key === "odometer_adjust"),
     "odometer in restricted group");
  ok(cat.modules.some((m) => m.id === "0x17"), "cluster module present");
  ok(cat.pathFor(cat.feature("cluster_needle_sweep"), 0).via ===
     "long_coding", "path lookup");
});

/* ============================================== workflow with fake module */

class FakeModule {
  constructor(records) {
    this.records = new Map(
      Object.entries(records).map(([k, v]) => [Number(k), Uint8Array.from(v)]));
    this.writes = [];
    this.rejectWrites = false;
    this.sessionCalls = 0;
  }

  handle(payload) {
    if (payload.startsWith("10")) {
      this.sessionCalls++;
      return `728 02 50 ${payload.slice(2, 4)}`;
    }
    if (payload.startsWith("3E")) return "";
    if (payload.startsWith("22")) {
      const did = parseInt(payload.slice(2, 6), 16);
      const rec = this.records.get(did);
      if (!rec) return "728 03 7F 22 31";
      const resp = [0x62, (did >> 8) & 0xff, did & 0xff, ...rec];
      return "728 " + resp.map((b) =>
        b.toString(16).toUpperCase().padStart(2, "0")).join(" ");
    }
    if (payload.startsWith("2E")) {
      const did = parseInt(payload.slice(2, 6), 16);
      const data = hx(payload.slice(6));
      if (this.rejectWrites) return "728 03 7F 2E 33";
      this.writes.push([did, Array.from(data)]);
      this.records.set(did, data);
      const resp = [0x6e, (did >> 8) & 0xff, did & 0xff, ...data];
      return "728 " + resp.map((b) =>
        b.toString(16).toUpperCase().padStart(2, "0")).join(" ");
    }
    return "?";
  }
}

function makeWorkflow(fake, store) {
  const raw = fs.readFileSync(
    path.join(repoRoot, "shared", "definitions", "vw_adaptations.json"), "utf8");
  const cat = new VwCatalog(JSON.parse(raw));
  const st = store || new VwStore();
  const mgr = new VwManager(cat, st, (moduleId) =>
    new UdsClient(async (p) => fake.handle(p), moduleId));
  return { cat, store: st, mgr };
}

await asyncGroup("workflow stage/tune/deploy/rollback", async () => {
  // --- restricted + read-only gates -----------------------------------
  {
    const fake = new FakeModule({ 0x0600: [0x41, 0x0f, 0x01] });
    const { mgr } = makeWorkflow(fake);
    let err = null;
    try {
      await mgr.stage("engine_power_tune");
    } catch (e) {
      err = e;
    }
    ok(err instanceof VwRisk, "restricted cannot stage");

    err = null;
    try {
      await mgr.stage("read_vin");
    } catch (e) {
      err = e;
    }
    ok(err instanceof VwRisk, "read-only cannot stage");

    err = null;
    try {
      await mgr.stage("cluster_needle_sweep", 1);
    } catch (e) {
      err = e;
    }
    ok(err instanceof VwStageError && /DID not set/.test(err.message),
       "missing DID message");
  }

  // --- happy path: stage -> tune -> deploy -> rollback ----------------
  {
    const fake = new FakeModule({ 0x0600: [0x41, 0x0f, 0x01] });
    const { store, mgr } = makeWorkflow(fake);

    let p = await mgr.stage("cluster_needle_sweep", 0);
    ok(p.originalHex === "410F01" && p.did === 0x0600, "stage freezes record");
    ok(fake.writes.length === 0, "stage writes nothing");

    p = await mgr.tune("cluster_needle_sweep", { byteIdx: 1, bit: 0, on: false });
    ok(p.newHex === "410E01" && p.tuned, "tune computes new record");
    ok(fake.writes.length === 0, "tune writes nothing");

    const res = await mgr.deploy("cluster_needle_sweep");
    ok(res.verified && res.backupHex === "410F01", "deploy verified + backup");
    ok(fake.writes.length === 1 &&
       toHex(Uint8Array.from(fake.writes[0][1])) === "410E01",
       "one write with tuned bytes");

    const actions = store.tailAudit(10).map((e) => e.action);
    ok(actions.join(",") === "stage,tune,deploy", `audit order (${actions})`);

    const rb = await mgr.rollback("cluster_needle_sweep");
    ok(rb.verified, "rollback verified");
    ok(toHex(fake.records.get(0x0600)) === "410F01", "record restored");
    ok(store.tailAudit(5).some((e) => e.action === "rollback"),
       "rollback audited");
  }

  // --- CAS: refuse when record changed since stage --------------------
  {
    const fake = new FakeModule({ 0x0600: [0x41, 0x0f, 0x01] });
    const { store, mgr } = makeWorkflow(fake);
    await mgr.stage("cluster_needle_sweep");
    await mgr.tune("cluster_needle_sweep", { byteIdx: 1, bit: 0, on: false });
    fake.records.set(0x0600, hx("410E01"));  // someone else changed it
    let err = null;
    try {
      await mgr.deploy("cluster_needle_sweep");
    } catch (e) {
      err = e;
    }
    ok(err instanceof VwStageError &&
       /changed since it was staged/.test(err.message), "CAS refusal");
    ok(fake.writes.length === 0, "CAS refusal writes nothing");
    ok(store.tailAudit(5).some((e) => e.action === "deploy_refused"),
       "refusal audited");
  }

  // --- read-back mismatch keeps backup visible ------------------------
  {
    const fake = new FakeModule({ 0x0600: [0x41, 0x0f, 0x01] });
    const { mgr } = makeWorkflow(fake);
    await mgr.stage("cluster_needle_sweep");
    await mgr.tune("cluster_needle_sweep", { byteIdx: 1, bit: 0, on: false });
    const realHandle = fake.handle.bind(fake);
    fake.handle = (p) => {
      const out = realHandle(p);
      if (p.startsWith("2E")) fake.records.set(0x0600, hx("410F01"));
      return out;
    };
    let err = null;
    try {
      await mgr.deploy("cluster_needle_sweep");
    } catch (e) {
      err = e;
    }
    ok(err instanceof VwStageError && /410F01/.test(err.message),
       "read-back mismatch reports backup");
  }

  // --- caution gate ---------------------------------------------------
  {
    const fake = new FakeModule({ 0x0600: [0x41, 0x0f, 0x01] });
    const { mgr } = makeWorkflow(fake);
    await mgr.stage("cornering_lights");
    let err = null;
    try {
      await mgr.tune("cornering_lights", { byteIdx: 0, bit: 3, on: true });
    } catch (e) {
      err = e;
    }
    ok(err instanceof VwRisk, "caution tune needs confirm");
    await mgr.tune("cornering_lights",
                   { byteIdx: 0, bit: 3, on: true, confirm: true });
    err = null;
    try {
      await mgr.deploy("cornering_lights");
    } catch (e) {
      err = e;
    }
    ok(err instanceof VwRisk, "caution deploy needs confirm");
    const res = await mgr.deploy("cornering_lights", { confirm: true });
    ok(res.verified, "caution deploy with confirm");
  }

  // --- write NRC surfaces as StageError -------------------------------
  {
    const fake = new FakeModule({ 0x0600: [0x41, 0x0f, 0x01] });
    const { store, mgr } = makeWorkflow(fake);
    await mgr.stage("cluster_needle_sweep");
    await mgr.tune("cluster_needle_sweep", { byteIdx: 1, bit: 0, on: false });
    fake.rejectWrites = true;
    let err = null;
    try {
      await mgr.deploy("cluster_needle_sweep");
    } catch (e) {
      err = e;
    }
    ok(err instanceof VwStageError &&
       /securityAccessDenied/.test(err.message), "write NRC surfaced");
    ok(store.tailAudit(5).some((e) => e.action === "deploy_failed"),
       "failed deploy audited");
  }

  // --- DID override + channel path ------------------------------------
  {
    const fake = new FakeModule({ 0x0600: [0x00, 0x41, 0x0f] });
    const { store, mgr } = makeWorkflow(fake);
    store.setOverride("cluster_needle_sweep", 0x0600);
    const p = await mgr.stage("cluster_needle_sweep", 1);
    ok(p.via === "channel" && p.originalHex === "00410F",
       "channel path via override");
    await mgr.tune("cluster_needle_sweep", { value: 1 });
    const res = await mgr.deploy("cluster_needle_sweep");
    ok(res.verified && toHex(fake.records.get(0x0600)) === "01410F",
       "enum channel deployed");
  }

  // --- read + scan (read-only) ----------------------------------------
  {
    const fake = new FakeModule({ 0x0600: [0x41, 0x0f, 0x01] });
    const { mgr } = makeWorkflow(fake);
    const rec = await mgr.readRecord("cluster_needle_sweep", 0);
    ok(toHex(rec) === "410F01", "readRecord");
    const found = await mgr.scanDids("0x17");
    ok(found.get(0x0600) && toHex(found.get(0x0600)) === "410F01",
       "scan finds record");
    ok(found.get(0xf180) === null, "scan misses map to null");
  }
});

/* ================================================= demo command end-to-end */

await asyncGroup("demo command (stage->deploy without a car)", async () => {
  const demo = VwDemoCommand();
  const link = new UdsLink(demo);
  const raw = fs.readFileSync(
    path.join(repoRoot, "shared", "definitions", "vw_adaptations.json"), "utf8");
  const cat = new VwCatalog(JSON.parse(raw));
  const store = new VwStore();
  const mgr = new VwManager(cat, store, () =>
    new UdsClient((p) => link.exchange(p, "0x720"), "demo"));

  await link.begin();
  try {
    await mgr.stage("cluster_needle_sweep", 0);
    await mgr.tune("cluster_needle_sweep",
                   { byteIdx: 1, bit: 0, on: false, confirm: true });
    const res = await mgr.deploy("cluster_needle_sweep", { confirm: true });
    ok(res.verified && res.backupHex === "410F01", "demo deploy verified");
    const rb = await mgr.rollback("cluster_needle_sweep");
    ok(rb.verified, "demo rollback verified");
  } finally {
    await link.end();
  }
});

for (const g of groups) console.log(`  ${g}`);
for (const g of asyncGroups) console.log(`  ${g}`);
console.log("uds + vw workflow: all good");
