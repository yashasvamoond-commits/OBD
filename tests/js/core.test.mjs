/* Node tests for the shared web logic.
 *
 * DECODE_VECTORS / DTC vectors are kept in sync with tests/vectors.py -
 * both platforms must return identical results for identical bytes.
 *
 * Run:  node tests/js/core.test.mjs
 */
import { createRequire } from "module";
import assert from "assert";

const require = createRequire(import.meta.url);

const OBD = require("../../obd_web/js/core.js");
globalThis.OBD = OBD; // session.js expects the global
const { Elm327 } = require("../../obd_web/js/elm327.js");
const { SimulatedAdapter } = require("../../obd_web/js/sim.js");
const { ObdSession, SessionState, AdapterError } = require("../../obd_web/js/session.js");

/* -------------------------------------------------- shared vectors */

// keep in sync with tests/vectors.py DECODE_VECTORS
const DECODE_VECTORS = [
  ["rpm", [0x1a, 0xf8], 1726.0],
  ["speed_kph", [87], 87.0],
  ["coolant_c", [100], 60.0],
  ["map_kpa", [140], 140.0],
  ["maf_gps", [0x04, 0xd2], 12.34],
  ["load_pct", [128], (128 * 100) / 255],
  ["stft_pct", [160], 25.0],
  ["egr_error_pct", [0], -100.0],
  ["o2_b1s1_v", [147], 0.735],
  ["timing_adv_deg", [140], 6.0],
  ["rail_pressure_kpa", [0x4a, 0x38], 190000.0],
  ["throttle_pct", [255], 100.0],
];

// keep in sync with tests/vectors.py DTC_VECTORS
const DTC_VECTORS = [
  [[0x01, 0x33], "P0133"],
  [[0x43, 0x00], "C0300"],
  [[0x20, 0x01], "P2001"],
  [[0x1a, 0x29], "P1A29"],
  [[0x81, 0x23], "B0123"],
  [[0xc0, 0x01], "U0001"],
  [[0x00, 0x00], null],
];

// keep in sync with tests/vectors.py PAYLOAD_VECTORS (sid implied by first byte)
const PAYLOAD_VECTORS = [
  [[0x43, 0x03, 0x01, 0x33, 0x20, 0x01, 0x1a, 0x29], ["P0133", "P2001", "P1A29"]],
  [[0x43, 0x00], []],
  [[0x43, 0x01, 0x33, 0x00, 0x00], ["P0133"]],
  [[0x41, 0x0c, 0x1a, 0xf8], []],
  [[], []],
  [[0x47, 0x01, 0x02, 0x99], ["P0299"]],
];

let passed = 0;
function ok(cond, label) {
  assert.ok(cond, label);
  passed += 1;
}
function eq(a, b, label) {
  assert.deepStrictEqual(a, b, `${label}: ${JSON.stringify(a)} != ${JSON.stringify(b)}`);
  passed += 1;
}
async function waitFor(fn, timeoutMs = 5000, label = "condition") {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (fn()) return;
    await new Promise((r) => setTimeout(r, 20));
  }
  throw new Error(`timeout waiting for ${label}`);
}

/* ------------------------------------------------- load definitions */
// load JSON straight from disk (the browser path uses fetch())
import { readFileSync } from "fs";
import { fileURLToPath } from "url";
import path from "path";

const here = path.dirname(fileURLToPath(import.meta.url));
const defsRaw = JSON.parse(
  readFileSync(path.join(here, "../../shared/definitions/pids.json"), "utf8")
);
OBD.defs = OBD.normalizeDefs(defsRaw);
OBD.dtcDb = JSON.parse(
  readFileSync(path.join(here, "../../shared/definitions/dtc_descriptions.json"), "utf8")
);

/* ---------------------------------------------------------- tests */

function testDecodeVectors() {
  for (const [key, bytes, expected] of DECODE_VECTORS) {
    const pid = OBD.pid(key);
    assert.ok(pid, `pid ${key} missing from pids.json`);
    const got = OBD.decodeRaw(pid, Uint8Array.from(bytes));
    assert.ok(Math.abs(got - expected) < 1e-9, `${key}: ${got} != ${expected}`);
    passed += 1;
  }
}

function testDtcVectors() {
  for (const [bytes, expected] of DTC_VECTORS) {
    eq(OBD.decodeDtcBytes(bytes[0], bytes[1]), expected, "dtc bytes");
  }
  for (const [bytes, expected] of PAYLOAD_VECTORS) {
    // mirror tests/test_dtc.py: expected SID is 0x47 only for pending payloads
    const sid = bytes.length && bytes[0] === 0x47 ? 0x47 : 0x43;
    eq(OBD.parseDtcPayload(Uint8Array.from(bytes), sid), expected, "dtc payload");
  }
}

function testStatusByte() {
  eq(OBD.statusByteA(0x80 | 2), { mil: true, dtc_count: 2 }, "status on");
  eq(OBD.statusByteA(0x00), { mil: false, dtc_count: 0 }, "status off");
}

function testDerived() {
  const reading = { map_kpa: 181.3 };
  OBD.applyDerived(OBD.defs, reading);
  assert.ok(Math.abs(reading.boost_kpa - 80.0) < 1e-6, "boost derived");
  passed += 1;
}

function testDtcDb() {
  assert.ok(OBD.describeDtc("P0401").includes("Exhaust Gas Recirculation"));
  assert.strictEqual(OBD.describeDtc("P9999"), "");
  passed += 2;
}

function testElmHexHelpers() {
  const bytes = Elm327._hexToBytes("41 0C 1A F8");
  eq([...bytes], [0x41, 0x0c, 0x1a, 0xf8], "hex->bytes");
}

/* ------------------------------------------- session with fake adapter */

class FakeAdapter {
  constructor() {
    this.connectCalls = 0;
    this.failConnectTimes = 0;
    this.failReadAfter = null;
    this.readCount = 0;
    this._connected = false;
    this.values = { rpm: (i) => 900 + i, coolant_c: () => 88 };
  }
  get connected() { return this._connected; }
  connect() {
    if (this.failConnectTimes > 0) {
      this.failConnectTimes -= 1;
      return Promise.reject(new AdapterError("no adapter"));
    }
    this.connectCalls += 1;
    this._connected = true;
    return Promise.resolve();
  }
  disconnect() { this._connected = false; }
  readPids(pids) {
    if (!this._connected) return Promise.reject(new AdapterError("link down"));
    if (this.failReadAfter != null && this.readCount >= this.failReadAfter) {
      this.failReadAfter = null;
      return Promise.reject(new AdapterError("link lost"));
    }
    this.readCount += 1;
    const out = {};
    for (const p of pids) {
      const fn = this.values[p.key];
      out[p.key] = fn ? fn(this.readCount) : null;
    }
    return Promise.resolve(out);
  }
  readStatus() { return Promise.resolve({ mil: true, dtc_count: 1 }); }
  readDtcs() {
    return Promise.resolve({
      stored: [{ code: "P0401", description: "EGR" }],
      pending: [],
    });
  }
}

function miniDefs() {
  const rpm = OBD.pid("rpm");
  const ghost = {
    key: "ghost", mode: 1, pid: 0x99, label: "Ghost", unit: "",
    dataBytes: 1, decoder: { fn: "linear", scale: 1, offset: 0, src: "a" },
    hero: false,
  };
  return {
    vehicle: {},
    pollIntervalMs: 15,
    dtcRefreshPolls: 15,
    status: {},
    dtcModes: {},
    pids: [rpm, ghost],
    derived: OBD.defs.derived,
    keys: ["rpm", "ghost"],
    csvColumns: ["timestamp_iso", "epoch_ms", "rpm", "ghost", "boost_kpa",
      "mil", "dtc_count", "dtc_stored", "dtc_pending"],
  };
}

async function testSessionLifecycle() {
  const adapter = new FakeAdapter();
  const states = [];
  const readings = [];
  const dtcs = [];
  const session = new ObdSession({
    adapter,
    defs: miniDefs(),
    onState: (s) => states.push(s),
    onReading: (r, m) => readings.push([r, m]),
    onDtcs: (d) => dtcs.push(d),
    onError: () => {},
  });
  session.start();
  await waitFor(() => readings.length >= 3, 5000, "3 readings");
  await session.stop();

  assert.strictEqual(adapter.connectCalls, 1);
  ok(states.includes(SessionState.CONNECTING), "started connecting");
  ok(states.includes(SessionState.CONNECTED), "became connected");
  assert.strictEqual(states[states.length - 1], SessionState.DISCONNECTED);
  passed += 1;
  assert.ok(readings[0][0].rpm != null, "rpm present");
  assert.strictEqual(readings[0][0].mil, true);
  assert.strictEqual(readings[0][0].dtc_count, 1);
  assert.ok(dtcs.length >= 1 && dtcs[0].stored[0].code === "P0401", "dtc cb");
  passed += 2;
}

async function testSessionDormancy() {
  const adapter = new FakeAdapter();
  const readings = [];
  const session = new ObdSession({
    adapter,
    defs: miniDefs(),
    onReading: (r, m) => readings.push([r, m]),
  });
  session.start();
  await waitFor(
    () => readings.some(([, m]) => m.unsupported.includes("ghost")),
    5000, "ghost flagged unsupported"
  );
  await waitFor(
    () => readings.some(
      ([, m]) => m.unsupported.includes("ghost") && !m.probed.includes("ghost")
    ),
    5000, "ghost dormant (not probed)"
  );
  await session.stop();
  const last = readings[readings.length - 1];
  assert.strictEqual(last[0].ghost, null, "ghost value blank");
  passed += 1;
}

async function testSessionReconnect() {
  const adapter = new FakeAdapter();
  adapter.failReadAfter = 3;
  const states = [];
  const errors = [];
  const readings = [];
  const session = new ObdSession({
    adapter,
    defs: miniDefs(),
    onState: (s) => states.push(s),
    onReading: (r) => readings.push(r),
    onError: (e) => errors.push(e),
  });
  session.start();
  await waitFor(() => states.includes(SessionState.RECONNECTING) &&
    adapter.connectCalls >= 2, 8000, "reconnect");
  await waitFor(() => readings.length > 3, 8000, "data after reconnect");
  await session.stop();
  ok(errors.some((e) => e.includes("link lost")), "link loss reported");
}

async function testSessionBackoff() {
  const adapter = new FakeAdapter();
  adapter.failConnectTimes = 1;
  const states = [];
  const session = new ObdSession({
    adapter, defs: miniDefs(), onState: (s) => states.push(s),
  });
  session.start();
  await waitFor(() => states.includes(SessionState.RECONNECTING), 3000, "reconnecting");
  await waitFor(() => states.includes(SessionState.CONNECTED), 6000, "connected after backoff");
  await session.stop();
}

async function testCsvText() {
  const adapter = new FakeAdapter();
  const session = new ObdSession({ adapter, defs: miniDefs() });
  session.start();
  await waitFor(() => session.csvRows.length >= 3, 5000, "csv rows");
  await session.stop();
  const text = session.csvText();
  const lines = text.trim().split("\n");
  assert.ok(lines[0].startsWith("timestamp_iso,epoch_ms,rpm"), "header");
  assert.ok(lines.length >= 4, "header + rows");
  assert.ok(text.includes("P0401"), "dtc column populated");
  passed += 3;
}

async function testSimulator() {
  const sim = new SimulatedAdapter();
  await sim.connect();
  ok(sim.connected, "sim connects");
  const pids = OBD.defs.pids;
  const out = await sim.readPids(pids);
  assert.strictEqual(out.rpm != null, true, "sim rpm");
  assert.strictEqual(out.stft_pct, null, "sim STFT unsupported (TDI)");
  assert.strictEqual(out.ltft_pct, null, "sim LTFT unsupported (TDI)");
  assert.strictEqual(out.map_kpa > 100, true, "sim MAP above ambient at least sometimes");
  const reading = { ...out };
  OBD.applyDerived(OBD.defs, reading);
  assert.ok("boost_kpa" in reading, "derived present");
  const dtcs = await sim.readDtcs();
  assert.strictEqual(dtcs.stored.length, 2, "sim stored DTCs");
  passed += 6;
  sim.disconnect();
}

/* ------------------------------------------------------------- run */

const tests = [
  ["decode vectors", testDecodeVectors],
  ["dtc vectors", testDtcVectors],
  ["status byte", testStatusByte],
  ["derived boost", testDerived],
  ["dtc database", testDtcDb],
  ["elm hex helpers", testElmHexHelpers],
  ["simulator", testSimulator],
  ["session lifecycle", testSessionLifecycle],
  ["session dormancy", testSessionDormancy],
  ["session reconnect", testSessionReconnect],
  ["session backoff", testSessionBackoff],
  ["session csv", testCsvText],
];

let failures = 0;
for (const [name, fn] of tests) {
  try {
    await fn();
    console.log(`  ok  ${name}`);
  } catch (err) {
    failures += 1;
    console.error(`FAIL  ${name}\n      ${err.message}`);
  }
}
console.log(`\n${passed} assertions, ${failures} failing test groups`);
process.exit(failures ? 1 : 0);
