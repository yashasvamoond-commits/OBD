/* End-to-end bridge test:
 *
 *   mock ELM327 (TCP)  <->  bridge/elm327_bridge.py  <->  WebSocket client
 *   also verifies the static server exposes the shared definitions JSON.
 *
 * Run:  node tests/js/bridge.test.mjs   (needs python3 on PATH)
 */
import { createRequire } from "module";
import net from "net";
import { spawn } from "child_process";
import { setTimeout as sleep } from "timers/promises";
import path from "path";
import { fileURLToPath } from "url";

const require = createRequire(import.meta.url);
const { Elm327 } = require("../../obd_web/js/elm327.js");

const here = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.join(here, "../..");
const BRIDGE_PORT = 18090;
const ELM_PORT = 13500;

/* ------------------------------------------------- mock ELM327 server */

function makeMockElm(port) {
  const server = net.createServer((sock) => {
    let buf = "";
    sock.on("data", (d) => {
      buf += d.toString("utf8");
      let idx;
      while ((idx = buf.indexOf("\r")) !== -1) {
        const cmd = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 1);
        respondFor(sock, cmd);
      }
    });
    sock.on("error", () => {});
  });
  server.respondFor = respondFor;
  return server;

  function respondFor(sock, cmd) {
    const c = cmd.toUpperCase().replace(/\s+/g, "");
    let out;
    if (c === "ATZ") out = "ELM327 v1.5\r\n\r\n";
    else if (c === "ATI") out = "ELM327 v1.5";
    else if (c === "ATDPN") out = "A6";
    else if (c.startsWith("AT")) out = "OK";
    else if (c === "0100") out = "4100BA3EB813";     // 0x0C + 0x0D + 0x05, no 0x06
    else if (c === "0101") out = "41018307E8000000"; // MIL on, 3 DTCs
    else if (c === "010C") out = "410C1AF8";         // 1726 rpm
    else if (c === "010D") out = "410D57";           // 87 km/h
    else if (c === "0105") out = "410564";           // 100 -> 60 C
    else if (c === "0106") out = "NO DATA";          // STFT unsupported (TDI)
    else if (c === "03") out = "430201332001";       // P0133, P2001
    else if (c === "07") out = "47010299";           // pending P0299
    else out = "?";
    sock.write(`${out}\r\n>`);
  }
}

async function waitPort(port, timeoutMs = 8000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const ok = await new Promise((resolve) => {
      const s = net.connect({ port, host: "127.0.0.1" });
      s.once("connect", () => { s.destroy(); resolve(true); });
      s.once("error", () => resolve(false));
    });
    if (ok) return;
    await sleep(100);
  }
  throw new Error(`port ${port} never opened`);
}

/* ------------------------------------------------------------- run */

let failures = 0;
const ok = (cond, label) => {
  if (cond) console.log(`  ok  ${label}`);
  else { failures += 1; console.error(`FAIL  ${label}`); }
};

const elm = makeMockElm(ELM_PORT);
await new Promise((r) => elm.listen(ELM_PORT, "127.0.0.1", r));

const bridge = spawn(
  "python3",
  [
    path.join(REPO, "bridge/elm327_bridge.py"),
    "--obd-host", "127.0.0.1",
    "--obd-port", String(ELM_PORT),
    "--port", String(BRIDGE_PORT),
    "--host", "127.0.0.1",
  ],
  { stdio: ["ignore", "pipe", "pipe"] }
);
let bridgeLog = "";
bridge.stdout.on("data", (d) => { bridgeLog += d; });
bridge.stderr.on("data", (d) => { bridgeLog += d; });

try {
  await waitPort(BRIDGE_PORT);
  ok(true, "bridge is listening");

  // --- static content -------------------------------------------------
  const page = await fetch(`http://127.0.0.1:${BRIDGE_PORT}/obd_web/`);
  ok(page.ok, `dashboard HTML served (${page.status})`);
  const defs = await fetch(
    `http://127.0.0.1:${BRIDGE_PORT}/shared/definitions/pids.json`
  );
  ok(defs.ok, "shared pids.json served");
  const root = await fetch(`http://127.0.0.1:${BRIDGE_PORT}/`, { redirect: "manual" });
  ok(root.status === 302, "root redirects to /obd_web/");

  // --- WebSocket relay -> mock ELM ------------------------------------
  const ws = new WebSocket(`ws://127.0.0.1:${BRIDGE_PORT}/ws`);
  ws.binaryType = "arraybuffer"; // same as the browser transport
  await new Promise((resolve, reject) => {
    ws.addEventListener("open", resolve, { once: true });
    ws.addEventListener("error", () => reject(new Error("ws connect failed")), { once: true });
  });
  ok(true, "websocket connected + TCP relayed");

  const transport = {
    _cb: null,
    _closeCbs: [],
    write(bytes) {
      if (ws.readyState !== WebSocket.OPEN) throw new Error("ws closed");
      ws.send(bytes);
    },
    onData(cb) { this._cb = cb; },
    onClose(cb) { this._closeCbs.push(cb); },
    isOpen() { return ws.readyState === WebSocket.OPEN; },
    close() { ws.close(); },
  };
  ws.addEventListener("message", (ev) => {
    const data = ev.data;
    if (typeof data === "string") {
      transport._cb(new TextEncoder().encode(data));
    } else {
      transport._cb(new Uint8Array(data));
    }
  });
  ws.addEventListener("close", (ev) => {
    for (const cb of transport._closeCbs) cb(ev.reason || "");
  });

  const e = new Elm327(transport);
  await e.init();
  ok(e.adapterId.includes("ELM327"), `ATI banner parsed ("${e.adapterId}")`);
  ok(e.protocolId === "6", `protocol auto-detected (${e.protocolId})`);

  const supported = await e.detectSupported();
  ok(supported.has("1:0C"), "bitmap: 010C supported");
  ok(supported.has("1:05"), "bitmap: 0105 supported");
  ok(!supported.has("1:06"), "bitmap: 0106 NOT supported");

  const rpm = await e.queryPid(1, 0x0c);
  ok(rpm && rpm[0] === 0x1a && rpm[1] === 0xf8, "RPM response bytes");

  const stft = await e.queryPid(1, 0x06);
  ok(stft === null, "NO DATA -> null (unsupported PID)");

  const dtcStored = await e.readDtcPayload("03");
  ok(dtcStored && dtcStored[0] === 0x43, "mode 03 payload");

  ws.close();
} catch (err) {
  failures += 1;
  console.error("FAIL ", err.message);
  if (bridgeLog) console.error("bridge log:\n" + bridgeLog.slice(-2000));
} finally {
  bridge.kill("SIGKILL");
  elm.close();
}

console.log(`\n${failures === 0 ? "bridge integration: all good" : failures + " failure(s)"}`);
process.exit(failures ? 1 : 0);
