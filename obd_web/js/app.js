/* -*- coding: utf-8 -*-
 * app.js - UI glue for the web dashboard (Live / Faults / Settings).
 *
 * Values flow: transport -> Elm327 -> RealAdapter -> ObdSession -> DOM.
 * The session runs on the page's main thread (all I/O is async), so DOM
 * updates from callbacks are safe - same structure as android/main.py.
 */
"use strict";

const state = {
  session: null,
  kind: localStorage.getItem("obd.kind") || "wifi",
  bleDevice: null,       // remembered for prompt-free reconnects
  bleAcceptAll: false,
  lastRx: 0,
  defs: null,
  adapterFactory: null,
};

/* ------------------------------------------------------------ helpers */

const $ = (id) => document.getElementById(id);

let toastTimer = null;
function toast(msg, isError = false) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.toggle("error", isError);
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 3500);
}

function fmt(key, value) {
  if (value == null) return "—";
  if (key === "o2_b1s1_v" || key === "o2_b1s2_v") return value.toFixed(3);
  const oneDec = new Set([
    "maf_gps", "stft_pct", "ltft_pct", "egr_pct", "egr_error_pct",
    "load_pct", "throttle_pct", "fuel_level_pct", "speed_kph",
    "coolant_c", "iat_c", "boost_kpa", "map_kpa", "timing_adv_deg",
  ]);
  if (oneDec.has(key)) return value.toFixed(1);
  if (Math.abs(value) >= 10000) {
    return Math.round(value).toString().replace(/\B(?=(\d{3})+(?!\d))/g, " ");
  }
  return String(Math.round(value));
}

function colorFor(key, value) {
  if (value == null) return "var(--muted)";
  if (key === "coolant_c") {
    if (value > 110) return "var(--red)";
    if (value > 105) return "var(--amber)";
    return "var(--green)";
  }
  if (key === "boost_kpa") {
    if (value > 120) return "var(--red)";
    if (value > 70) return "var(--amber)";
    return "var(--green)";
  }
  if (["stft_pct", "ltft_pct", "egr_error_pct"].includes(key)) {
    return Math.abs(value) > 10 ? "var(--amber)" : "var(--text)";
  }
  if (key === "rpm") return "var(--accent)";
  if (key === "rail_pressure_kpa") {
    return value > 1750000 ? "var(--amber)" : "var(--text)";
  }
  return "var(--text)";
}

const STATE_COLORS = {
  disconnected: "var(--muted)",
  connecting: "var(--amber)",
  connected: "var(--green)",
  reconnecting: "var(--amber)",
};

/* ------------------------------------------------------------- render */

function renderStatus(text, color, age) {
  $("status-text").textContent = text;
  $("status-text").style.color = color;
  $("status-dot").style.color = color;
  if (age !== undefined) $("status-age").textContent = age;
}

function setConnectButton(connected) {
  const btn = $("btn-connect");
  btn.textContent = connected ? "DISCONNECT" : "CONNECT";
  btn.className = connected ? "danger" : "primary";
}

function buildCards() {
  const defs = state.defs;
  const host = $("cards");
  host.innerHTML = "";

  const ordered = [...defs.pids].sort((a, b) => (b.hero ? 1 : 0) - (a.hero ? 1 : 0));
  const emitted = new Set();
  const addCard = (key, label, unit, hero) => {
    const card = document.createElement("div");
    card.className = "card" + (hero ? " hero" : "");
    card.innerHTML =
      `<div class="top"><span class="value" id="val-${key}">—</span>` +
      `<span class="unit">${unit || ""}</span></div>` +
      `<div class="cap">${label}</div>`;
    card.dataset.key = key;
    host.appendChild(card);
    emitted.add(key);
  };
  for (const pid of ordered) {
    addCard(pid.key, pid.label, pid.unit, pid.hero);
    for (const d of defs.derived) {
      if (d.source === pid.key && !emitted.has(d.key)) {
        addCard(d.key, d.label, d.unit, false);
      }
    }
  }
  for (const d of defs.derived) {
    if (!emitted.has(d.key)) addCard(d.key, d.label, d.unit, false);
  }
}

function updateCards(reading) {
  for (const pid of state.defs.pids) {
    if (!(pid.key in reading)) continue;
    const el = $(`val-${pid.key}`);
    if (!el) continue;
    el.textContent = fmt(pid.key, reading[pid.key]);
    el.style.color = colorFor(pid.key, reading[pid.key]);
  }
  for (const d of state.defs.derived) {
    const el = $(`val-${d.key}`);
    if (!el) continue;
    el.textContent = fmt(d.key, reading[d.key]);
    el.style.color = colorFor(d.key, reading[d.key]);
  }
}

function renderFaults() {
  const session = state.session;
  const dtcs = session ? session.lastDtcs : { stored: [], pending: [] };
  const status = session ? session.lastStatus : {};
  const stored = dtcs.stored || [];
  const pending = dtcs.pending || [];

  const lamp = $("mil-lamp");
  const text = $("mil-text");
  if (status.mil == null && stored.length === 0 && pending.length === 0) {
    lamp.classList.remove("on");
    text.textContent = "NO DATA YET";
  } else {
    lamp.classList.toggle("on", !!status.mil);
    text.textContent =
      `MIL ${status.mil ? "ON" : "OFF"} · ${stored.length} stored · ${pending.length} pending`;
  }

  $("stored-title").textContent = `Stored / confirmed (${stored.length})`;
  $("pending-title").textContent = `Pending / current cycle (${pending.length})`;

  const fill = (hostId, entries) => {
    const host = $(hostId);
    host.innerHTML = "";
    if (entries.length === 0) {
      host.innerHTML = '<div class="empty-line">none</div>';
      return;
    }
    for (const e of entries) {
      const row = document.createElement("div");
      row.className = "code-row " + (hostId === "stored-list" ? "stored" : "pending");
      const code = document.createElement("span");
      code.className = "code";
      code.textContent = e.code;
      const desc = document.createElement("span");
      desc.className = "desc";
      desc.textContent = e.description || "no description in database";
      row.appendChild(code);
      row.appendChild(desc);
      host.appendChild(row);
    }
  };
  fill("stored-list", stored);
  fill("pending-list", pending);
}

function showTab(name) {
  for (const tab of ["live", "faults", "tune", "settings"]) {
    $(`screen-${tab}`).classList.toggle("hidden", tab !== name);
  }
  document.querySelectorAll("nav.tabbar button").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === name);
  });
  if (name === "faults") renderFaults();
  if (name === "tune") vwInit();
}

function onSessionState(st) {
  const s = SessionState;
  const labels = {
    [s.DISCONNECTED]: "disconnected",
    [s.CONNECTING]: "connecting …",
    [s.CONNECTED]: `connected · polling every ${(state.defs.pollIntervalMs / 1000)} s`,
    [s.RECONNECTING]: "reconnecting …",
  };
  renderStatus(labels[st], STATE_COLORS[st]);
  setConnectButton(st === s.CONNECTED || st === s.RECONNECTING ||
                   st === s.CONNECTING);
  $("live-banner").classList.toggle("hidden", st === s.CONNECTED);
  if (st === s.CONNECTED) $("live-banner").classList.add("hidden");
}

/* ------------------------------------------------------- connections */

function bridgeUrl() {
  const raw = $("bridge-url").value.trim();
  if (raw) return raw;
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${location.host}/ws`;
}

function saveBridgeUrl() {
  localStorage.setItem("obd.bridgeUrl", $("bridge-url").value.trim());
}

/**
 * Adapter factory: recreates transport+ELM327 whenever the link dies so the
 * session's auto-reconnect works for both transports (BLE reuses the already
 * permitted device - no second picker prompt).
 */
function makeAdapterFactory(kind) {
  let inner = null;

  const createTransport = async () => {
    if (kind === "ble") {
      if (state.bleDevice) {
        try {
          return await BleTransport.reconnect(state.bleDevice);
        } catch (err) {
          console.warn("BLE reconnect failed, re-picking", err);
          state.bleDevice = null;
        }
      }
      const t = await BleTransport.connect({ acceptAll: state.bleAcceptAll });
      state.bleDevice = t.device;
      return t;
    }
    return WebSocketTransport.connect(bridgeUrl());
  };

  return {
    get connected() {
      return !!inner && inner.connected;
    },
    get describe() {
      return inner ? inner.describe : "";
    },
    async connect() {
      if (inner && inner.connected) return;
      if (inner) { try { inner.disconnect(); } catch (e) { /* ignore */ } }
      const transport = await createTransport(); // throws -> session backs off
      const elm = new Elm327(transport);
      inner = new RealAdapter(elm);
      try {
        await inner.connect(); // AT init + supported-PID bitmap
      } catch (err) {
        try { transport.close(); } catch (e) { /* ignore */ }
        inner = null;
        throw err;
      }
    },
    disconnect() {
      if (inner) { try { inner.disconnect(); } catch (e) { /* ignore */ } }
      inner = null;
    },
    readPids(pids) { return inner.readPids(pids); },
    readStatus() { return inner.readStatus(); },
    readDtcs() { return inner.readDtcs(); },
    udsCommand() { return inner ? inner.udsCommand() : null; },
  };
}

async function startSession(kind) {
  if (state.session && state.session.running) {
    await stopSession();
  }
  state.kind = kind;
  localStorage.setItem("obd.kind", kind);
  markTransport(kind);

  if (kind === "demo") {
    const session = new ObdSession({
      adapter: new SimulatedAdapter(),
      defs: state.defs,
      onState: onSessionState,
      onReading: onReading,
      onDtcs: onDtcs,
      onError: (msg) => { renderStatus(msg, "var(--red)"); toast(msg, true); },
    });
    state.session = session;
    session.start();
    toast("DEMO data - simulated 1.5 TDI");
    return;
  }

  // NOTE: for BLE the device picker must open inside this click's gesture,
  // so create the transport BEFORE any other await.
  renderStatus(kind === "ble" ? "waiting for device picker …" : "connecting to bridge …",
               "var(--amber)");
  try {
    let transport;
    if (kind === "ble") {
      if (state.bleDevice) {
        try {
          transport = await BleTransport.reconnect(state.bleDevice);
        } catch (err) {
          state.bleDevice = null;
          transport = await BleTransport.connect({ acceptAll: state.bleAcceptAll });
        }
      } else {
        transport = await BleTransport.connect({ acceptAll: state.bleAcceptAll });
        state.bleDevice = transport.device;
      }
      const elm = new Elm327(transport);
      const first = new RealAdapter(elm);
      await first.connect();
      state.adapterFactory = wrapSingle(kind, first);
    } else {
      const ws = await WebSocketTransport.connect(bridgeUrl());
      const elm = new Elm327(ws);
      const first = new RealAdapter(elm);
      await first.connect();
      state.adapterFactory = wrapSingle(kind, first);
    }

    const session = new ObdSession({
      adapter: state.adapterFactory,
      defs: state.defs,
      onState: onSessionState,
      onReading: onReading,
      onDtcs: onDtcs,
      onError: (msg) => { renderStatus(msg, "var(--red)"); toast(msg, true); },
    });
    state.session = session;
    session.start();
    setConnectButton(true);
  } catch (err) {
    renderStatus(err.message, "var(--red)");
    toast(err.message, true);
    setConnectButton(false);
  }
}

/** Wrap an already-connected RealAdapter so session.connect() can reuse it
 *  once, then fall back to the full factory on later reconnects. */
function wrapSingle(kind, first) {
  const factory = makeAdapterFactory(kind);
  let usedFirst = false;
  return {
    get connected() {
      if (!usedFirst) return first.connected;
      return factory.connected;
    },
    get describe() { return first.describe; },
    async connect() {
      if (!usedFirst && first.connected) { usedFirst = true; return; }
      return factory.connect();
    },
    disconnect() {
      if (!usedFirst) { usedFirst = true; try { first.disconnect(); } catch (e) {} }
      factory.disconnect();
    },
    readPids(pids) {
      return (usedFirst ? factory : first).readPids(pids);
    },
    readStatus() {
      return (usedFirst ? factory : first).readStatus();
    },
    readDtcs() {
      return (usedFirst ? factory : first).readDtcs();
    },
  };
}

async function stopSession() {
  const session = state.session;
  state.session = null;
  if (session) await session.stop();
  renderStatus("disconnected", "var(--muted)", "");
  setConnectButton(false);
  $("live-banner").classList.remove("hidden");
}

/* ------------------------------------------------------ session events */

function onReading(reading, meta) {
  state.lastRx = performance.now();
  updateCards(reading);
  const n = state.session ? state.session.csvRows.length : 0;
  $("csv-rows").textContent = `${n} row${n === 1 ? "" : "s"} captured`;
  $("btn-csv").disabled = n === 0;
}

function onDtcs(report) {
  if (!$("screen-faults").classList.contains("hidden")) renderFaults();
}

/* ---------------------------------------------------------- lifecycle */

function markTransport(kind) {
  for (const el of document.querySelectorAll(".transport")) {
    el.classList.toggle("selected", el.dataset.kind === kind);
  }
}

function startTicker() {
  setInterval(() => {
    const session = state.session;
    if (!session) { $("status-age").textContent = ""; return; }
    if (session.state === SessionState.CONNECTED && state.lastRx) {
      const age = Math.round((performance.now() - state.lastRx) / 1000);
      $("status-age").textContent = `updated ${age}s ago`;
    } else if (session.state === SessionState.CONNECTED) {
      $("status-age").textContent = "waiting for data …";
    } else {
      $("status-age").textContent = "";
    }
  }, 1000);
}

/* ---------------------------------------------------------- VW tune tab */
/*
 * Stage -> tune -> deploy workflow over UDS - the web twin of the Android
 * "VW TUNE" tab. Pure logic lives in js/vw.js (mirror of obd_shared/
 * coding.py); this block is DOM glue only.
 */

const vw = {
  catalog: null,
  store: null,
  selected: null,
  profile: null,      // TuneProfile once staged
  pairs: {},          // moduleId -> identified request CAN id
  busy: false,
  inited: false,
  valueMap: null,     // channel enum name -> int (detail panel)
};

async function vwInit() {
  if (vw.inited) return;
  vw.inited = true;
  try {
    vw.catalog = await VwCatalog.load();
    vw.store = new VwStore();
    const sel = $("vw-module");
    sel.innerHTML = "";
    for (const m of vw.catalog.modules) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.name;
      if (m.id === "0x17") opt.selected = true;
      sel.appendChild(opt);
    }
    vwRenderFeatures();
    vwRenderAudit();
    vwSetStatus("pick a feature - stage first, nothing is written before " +
                "deploy", "");
  } catch (err) {
    $("vw-features").innerHTML = "";
    const div = document.createElement("div");
    div.className = "empty-line";
    div.textContent = `catalog failed to load: ${err.message}`;
    $("vw-features").appendChild(div);
  }
}

function vwSetStatus(msg, level) {
  const el = $("vw-status");
  el.textContent = msg;
  el.className = "vw-status" +
    (level ? ` vw-${level}` : "") + (msg ? "" : " hidden");
}

function vwRenderAudit() {
  if (!vw.store) return;
  const entries = vw.store.tailAudit(3);
  const el = $("vw-audit");
  if (!entries.length) {
    el.textContent = "";
    return;
  }
  el.textContent = "audit: " + entries.map((e) => {
    const t = (e.iso || "").slice(11, 19);
    return `${t} ${e.action}${e.feature ? ` (${e.feature})` : ""}`;
  }).join("  ·  ");
}

function vwRenderFeatures() {
  const groups = vw.catalog.featuresByTier();
  const headers = {
    safe: "SAFE - low risk, reversible",
    caution: "CAUTION - double-check before deploy",
    restricted: "RESTRICTED - blocked by design",
  };
  const box = $("vw-features");
  box.innerHTML = "";
  for (const tier of ["safe", "caution", "restricted"]) {
    const h = document.createElement("div");
    h.className = `vw-tier vw-tier-${tier}`;
    h.textContent = headers[tier];
    box.appendChild(h);
    for (const f of groups[tier]) box.appendChild(vwFeatureRow(f));
  }
}

function vwFeatureRow(f) {
  const row = document.createElement("div");
  row.className = "vw-row";
  const tier = f.tier || "safe";
  const action = tier === "restricted" ? "BLOCKED"
    : (f.read_only ? "READ" : "TUNE");
  row.innerHTML =
    '<div class="vw-row-text">' +
    '<div class="vw-row-title"></div>' +
    '<div class="vw-row-effect"></div></div>' +
    `<button type="button" class="vw-row-btn${tier === "restricted" ? " muted" : ""}">` +
    `${action}</button>`;
  row.querySelector(".vw-row-title").textContent = f.title || f.key;
  row.querySelector(".vw-row-effect").textContent =
    (f.effect || "").slice(0, 96);
  row.querySelector("button").addEventListener("click", () => vwOpen(f.key));
  return row;
}

function vwCloseDetail() {
  vw.selected = null;
  vw.profile = null;
  vw.valueMap = null;
  const d = $("vw-detail");
  d.classList.add("hidden");
  d.innerHTML = "";
  vwSetStatus("", "");
}

function vwOpen(key) {
  const f = vw.catalog.feature(key);
  vw.selected = key;
  vw.profile = null;
  vw.valueMap = null;
  const d = $("vw-detail");
  d.classList.remove("hidden");

  const tier = f.tier || "safe";
  const paths = f.paths || [];
  const path = paths[0] || {};
  const override = vw.store.getOverride(key);
  const didText = override != null
    ? `0x${override.toString(16).toUpperCase().padStart(4, "0")}`
    : (path.did || "");

  d.innerHTML =
    '<div class="vw-detail-hdr"><h3></h3>' +
    `<span class="vw-chip vw-chip-${tier}">${tier.toUpperCase()}</span>` +
    '<button type="button" class="vw-close">✕</button></div>' +
    '<p class="vw-effect"></p>' +
    (tier === "restricted"
      ? '<p class="vw-blocked">This function is intentionally not ' +
        'implemented - see shared/definitions/vw_adaptations.json for ' +
        'the reasoning.</p>'
      : '<div class="vw-didrow">' +
        '<label for="vw-did">DID</label>' +
        `<input id="vw-did" type="text" inputmode="text" ` +
        `value="${didText}" placeholder="0x0600 (from label file)" ` +
        'spellcheck="false" autocapitalize="off">' +
        '<button type="button" id="vw-save-did">SAVE</button></div>' +
        '<p class="vw-note"></p>' +
        (f.read_only
          ? '<div class="vw-btnrow"><button type="button" id="vw-stage" ' +
            'class="primary">READ RECORD</button></div>'
          : (path.via === "channel"
            ? '<div class="vw-ctrl"><label>value</label>' +
              '<select id="vw-value"></select></div>'
            : '<div class="vw-ctrl">' +
              '<label>byte</label><select id="vw-byte"></select>' +
              '<label>bit</label><select id="vw-bit"></select>' +
              '<label>state</label><select id="vw-state">' +
              '<option>ON</option><option>OFF</option></select></div>') +
          '<div class="vw-btnrow">' +
          '<button type="button" id="vw-stage">1 · STAGE</button>' +
          '<button type="button" id="vw-deploy" disabled>3 · DEPLOY</button>' +
          '<button type="button" id="vw-rollback" disabled>ROLLBACK</button>' +
          '</div>') +
    '<div class="vw-result"></div>');

  d.querySelector("h3").textContent = f.title || key;
  d.querySelector(".vw-effect").textContent = f.effect || "";
  d.querySelector(".vw-close").addEventListener("click", vwCloseDetail);

  if (tier === "restricted") {
    vwSetStatus("restricted - blocked by design", "red");
    return;
  }

  d.querySelector(".vw-note").textContent = path.layout_note || "";

  const didInput = $("vw-did");
  $("vw-save-did").addEventListener("click", () => {
    const raw = (didInput.value || "").trim();
    const did = parseInt(raw, 0);
    if (!Number.isInteger(did) || did < 0 || did > 0xffff ||
        !/^0x[0-9a-f]+$/i.test(raw) && !/^\d+$/.test(raw)) {
      vwSetStatus(`DID must be 0x0000-0xFFFF (got ${raw})`, "red");
      return;
    }
    vw.store.setOverride(key, did);
    vwSetStatus(`DID 0x${did.toString(16).toUpperCase().padStart(4, "0")} ` +
                `saved for ${key} (remembered)`, "");
  });

  if (f.read_only) {
    $("vw-stage").addEventListener("click", () => vwRun("read"));
    vwSetStatus("read-only inspection - nothing is written", "");
    return;
  }

  // tune controls
  if (path.via === "channel") {
    const values = (path.encoding && path.encoding.values) ||
      { off: 0, on: 1 };
    vw.valueMap = values;
    const sel = $("vw-value");
    for (const name of Object.keys(values)) {
      const opt = document.createElement("option");
      opt.value = name;
      opt.textContent = name;
      sel.appendChild(opt);
    }
    sel.addEventListener("change", vwPreview);
  } else {
    const byteSel = $("vw-byte");
    for (let i = 0; i < 32; i++) {
      const opt = document.createElement("option");
      opt.value = String(i);
      opt.textContent = String(i);
      if (i === (path.byte || 0)) opt.selected = true;
      byteSel.appendChild(opt);
    }
    const bitSel = $("vw-bit");
    for (let i = 0; i < 8; i++) {
      const opt = document.createElement("option");
      opt.value = String(i);
      opt.textContent = String(i);
      if (i === (path.bit || 0)) opt.selected = true;
      bitSel.appendChild(opt);
    }
    byteSel.addEventListener("change", vwPreview);
    bitSel.addEventListener("change", vwPreview);
    $("vw-state").addEventListener("change", vwPreview);
  }

  $("vw-stage").addEventListener("click", () => vwRun("stage"));
  $("vw-deploy").addEventListener("click", () => vwRun("deploy"));
  $("vw-rollback").addEventListener("click", () => vwRun("rollback"));
  vwSetStatus("1) STAGE reads + freezes the current record   " +
              "2) adjust controls (diff updates live)   " +
              "3) DEPLOY writes + verifies", "");
}

function vwControls() {
  const byteSel = $("vw-byte");
  if (byteSel) {
    return {
      byteIdx: parseInt(byteSel.value, 10),
      bit: parseInt($("vw-bit").value, 10),
      on: $("vw-state").value === "ON",
    };
  }
  const valSel = $("vw-value");
  if (valSel && vw.valueMap) {
    return { value: vw.valueMap[valSel.value] };
  }
  return {};
}

function vwPreview() {
  if (!vw.profile) return;
  const result = document.querySelector("#vw-detail .vw-result");
  if (!result) return;
  try {
    const params = vwControls();
    const original = udsHexToBytes(vw.profile.originalHex);
    let next;
    if ("value" in params) {
      next = vwApplyEnumChange(original, vw.profile.encoding || {},
                               params.value);
    } else {
      next = vwApplyBitChange(original, params.byteIdx, params.bit,
                              params.on);
    }
    const diff = vwDiffHex(original, next);
    if (diff.includes("no change")) {
      result.textContent = `original ${diff} - flip a control to change ` +
        "something";
      result.className = "vw-result muted";
    } else {
      result.textContent = `tune preview: ${diff} (not written yet)`;
      result.className = "vw-result amber";
    }
  } catch (err) {
    result.textContent = err.message;
    result.className = "vw-result red";
  }
}

function vwAdapterCmd() {
  const session = state.session;
  if (!session || !session.running) return null;
  const ad = session.adapter;
  if (!ad || typeof ad.udsCommand !== "function") return null;
  try {
    return ad.udsCommand();
  } catch (err) {
    return null;
  }
}

function vwManager(link) {
  return new VwManager(vw.catalog, vw.store, (moduleId) => {
    const mod = vw.catalog.module(moduleId);
    const req = vw.pairs[moduleId] || mod.can[0].req;
    return new UdsClient((p) => link.exchange(p, req), mod.name);
  });
}

async function vwIdentify() {
  if (vw.busy || !vw.catalog) return;
  const cmd = vwAdapterCmd();
  if (!cmd) {
    vwSetStatus("connect first (or press DEMO) before using the tune tab",
                "red");
    return;
  }
  const mod = vw.catalog.module($("vw-module").value);
  vw.busy = true;
  vwSetStatus(`probing ${mod.name} …`, "amber");
  const link = new UdsLink(cmd);
  let found = null;
  try {
    await link.begin();
    for (const pair of mod.can) {
      const client = new UdsClient(
        (p) => link.exchange(p, pair.req), mod.name);
      try {
        await client.sessionControl(0x03);
        found = pair;
        break;
      } catch (err) {
        /* try the next CAN id */
      }
    }
  } catch (err) {
    vwSetStatus(`identify failed: ${err.message}`, "red");
  } finally {
    try {
      await link.end();
    } catch (err) { /* link may already be gone */ }
    vw.busy = false;
  }
  const statusEl = $("vw-modstatus");
  if (found) {
    vw.pairs[mod.id] = found.req;
    statusEl.textContent =
      `${mod.name} answered at ${found.req} / ${found.resp}`;
    vwSetStatus("module identified - pick a feature", "green");
  } else if (!statusEl.textContent.startsWith(`${mod.name}:`)) {
    statusEl.textContent =
      `${mod.name}: no answer on ${mod.can.length} CAN id(s)`;
    vwSetStatus("no response - ignition ON? wrong module? (see guidance)",
                "red");
  }
}

async function vwRun(action) {
  if (vw.busy || !vw.selected || !vw.catalog) return;
  const cmd = vwAdapterCmd();
  if (!cmd) {
    vwSetStatus("connect first (or press DEMO) before using the tune tab",
                "red");
    return;
  }
  const key = vw.selected;
  const params = action === "deploy" ? vwControls() : {};
  const didEl = $("vw-did");
  const didRaw = didEl ? (didEl.value || "").trim() : "";
  vw.busy = true;
  vwSetStatus(`${action}: ` +
    `${vw.catalog.feature(key).title} …`, "amber");
  const link = new UdsLink(cmd);
  try {
    await link.begin();
    const mgr = vwManager(link);

    if (didRaw && (action === "stage" || action === "read")) {
      const did = parseInt(didRaw, 0);
      if (Number.isInteger(did) && did >= 0 && did <= 0xffff) {
        vw.store.setOverride(key, did);
      }
    }

    if (action === "stage") {
      vw.profile = await mgr.stage(key, 0);
      vwSetStatus(`staged - original record ${vw.profile.originalHex} ` +
                  "frozen as backup", "green");
      const deployBtn = $("vw-deploy");
      const rollBtn = $("vw-rollback");
      if (deployBtn) {
        deployBtn.disabled = false;
        deployBtn.classList.add("primary");
      }
      if (rollBtn) rollBtn.disabled = false;
      const stageBtn = $("vw-stage");
      if (stageBtn) stageBtn.textContent = "1 · RE-STAGE";
      vwPreview();
    } else if (action === "deploy") {
      await mgr.tune(key, Object.assign({ confirm: true }, params));
      const res = await mgr.deploy(key, { confirm: true });
      vwSetStatus(`deployed + verified - backup ${res.backupHex} ` +
                  "(rollback available)", "green");
      const rollBtn = $("vw-rollback");
      if (rollBtn) rollBtn.disabled = false;
    } else if (action === "rollback") {
      const res = await mgr.rollback(key);
      vwSetStatus(`rolled back to ${res.writtenHex} + verified`, "green");
      vw.profile = null;
      const deployBtn = $("vw-deploy");
      if (deployBtn) {
        deployBtn.disabled = true;
        deployBtn.classList.remove("primary");
      }
      const stageBtn = $("vw-stage");
      if (stageBtn) stageBtn.textContent = "1 · STAGE";
    } else if (action === "read") {
      const rec = await mgr.readRecord(key, 0);
      vwSetStatus("record: " + udsBytesToHex(rec), "");
    } else {
      vwSetStatus(`unknown action ${action}`, "red");
    }
  } catch (err) {
    vwSetStatus(err.message, "red");
  } finally {
    try {
      await link.end();
    } catch (err) { /* transport may be gone */ }
    vw.busy = false;
    vwRenderAudit();
  }
}

async function init() {
  // tab bar
  document.querySelectorAll("nav.tabbar button").forEach((b) => {
    b.addEventListener("click", () => showTab(b.dataset.tab));
  });

  // VW tune tab
  $("vw-identify").addEventListener("click", vwIdentify);

  // transport cards + buttons
  $("tr-wifi").addEventListener("click", () => startSession("wifi"));
  $("tr-ble").addEventListener("click", () => startSession("ble"));
  $("tr-demo").addEventListener("click", () => startSession("demo"));
  $("btn-demo").addEventListener("click", () => startSession("demo"));
  $("btn-connect").addEventListener("click", () => {
    if (state.session && state.session.running) {
      stopSession();
    } else {
      startSession(state.kind);
    }
  });
  $("btn-refresh-dtc").addEventListener("click", async () => {
    const session = state.session;
    if (!session || !session.running) {
      toast("connect first - DTCs are read from the car", true);
      return;
    }
    try {
      const report = await session.adapter.readDtcs();
      session.lastDtcs = report;
      renderFaults();
      toast("DTCs refreshed");
    } catch (err) {
      toast(`refresh failed: ${err.message}`, true);
    }
  });
  $("btn-csv").addEventListener("click", () => {
    const session = state.session;
    if (session && session.downloadCsv()) toast("CSV downloaded");
    else toast("no rows captured yet", true);
  });

  // bridge URL persistence
  $("bridge-url").value = localStorage.getItem("obd.bridgeUrl") || "";
  $("bridge-url").addEventListener("change", saveBridgeUrl);

  // browser capability hints on the transport cards
  if (!BleTransport.isSupported()) {
    $("tr-ble").querySelector(".t-desc").textContent =
      "not available in this browser - use the iPhone guide in the panel below";
  }
  if (location.protocol === "file:") {
    toast("serve this page over HTTP (definitions JSON)", true);
  }

  // definitions
  try {
    state.defs = await OBD.load();
  } catch (err) {
    $("live-banner").classList.add("error");
    $("live-banner").innerHTML =
      `<strong>Could not load shared definitions.</strong><br>${err.message}<br>` +
      "Serve the repository root over HTTP, e.g. " +
      "<code>python3 -m http.server</code> then open " +
      "<code>/obd_web/</code>.";
    return;
  }

  $("vehicle-sub").textContent =
    `${state.defs.vehicle.make || "VW"} ${state.defs.vehicle.model || ""} ` +
    `${state.defs.vehicle.year || ""} · ${state.defs.vehicle.engine || ""} ` +
    `${state.defs.vehicle.trim || ""}`.toUpperCase();

  buildCards();
  markTransport(state.kind);
  setConnectButton(false);
  startTicker();

  // convenience: ?demo=1 auto-starts the simulator (handy for previews)
  if (new URLSearchParams(location.search).get("demo") === "1") {
    startSession("demo");
  }
}

document.addEventListener("DOMContentLoaded", init);
