/* -*- coding: utf-8 -*-
 * sim.js - simulated 1.5 TDI vehicle (mirror of obd_shared/simulator.py).
 *
 * Same warm-up + drive cycle, same unsupported PIDs (STFT/LTFT return null
 * like a real diesel), same demo DTCs - so the web dashboard exercises the
 * exact code paths used with a real adapter.
 */
"use strict";

class SimulatedAdapter {
  constructor(seedTime) {
    this.t0 = seedTime != null ? seedTime : performance.now();
    this._connected = false;
    this.describe = "Simulated 1.5 TDI (demo)";
  }

  connect() {
    this._connected = true;
    return Promise.resolve();
  }

  disconnect() {
    this._connected = false;
  }

  get connected() {
    return this._connected;
  }

  _phase(t) {
    const p = t % 120;
    if (p < 20) return { rpm: 880, speed: 0, thr: 0, load: 28 };
    if (p < 45) return { rpm: 1750, speed: 55, thr: 22, load: 45 };
    if (p < 60) return { rpm: 3100, speed: 105, thr: 85, load: 88 };
    if (p < 90) return { rpm: 2350, speed: 120, thr: 38, load: 62 };
    if (p < 105) return { rpm: 1150, speed: 60, thr: 0, load: 18 };
    return { rpm: 870, speed: 0, thr: 0, load: 27 };
  }

  _value(key, t) {
    const ph = this._phase(t);
    const jitter = Math.sin(t * 2.1) * 0.4;
    const round = (v, d) => {
      const m = 10 ** d;
      return Math.round(v * m) / m;
    };

    // unsupported on the 1.5 TDI -> exercises session dormancy
    if (key === "stft_pct" || key === "ltft_pct") return null;

    switch (key) {
      case "rpm": return Math.round(ph.rpm + jitter * 15);
      case "speed_kph": return round(ph.speed + jitter, 1);
      case "coolant_c": {
        const warm = Math.min(1, t / 240);
        return round(18 + 74 * warm + Math.sin(t / 30) * 1.5, 1);
      }
      case "map_kpa": {
        const boost = Math.max(0, (ph.thr / 100) * 115 + jitter);
        return round(101.3 + boost, 1);
      }
      case "maf_gps":
        return round(8 + ((ph.rpm - 850) / 40) * (1 + ph.thr / 60) + jitter, 2);
      case "egr_pct": {
        const load = ph.load;
        const egr = (ph.thr > 70 || load < 30) ? 0 : Math.min(45, (load - 25) * 1.4);
        return round(egr + Math.max(0, jitter), 1);
      }
      case "egr_error_pct": return round(1.5 + Math.sin(t / 7) * 2, 1);
      case "o2_b1s1_v": return Math.round((0.45 + 0.35 * Math.sin(t * 3)) * 1000) / 1000;
      case "o2_b1s2_v": return Math.round((0.62 + 0.03 * Math.sin(t * 0.9)) * 1000) / 1000;
      case "load_pct": return round(ph.load + jitter, 1);
      case "iat_c": {
        const cooling = ph.thr > 40 ? 6 : 0;
        return round(32 + (t / 600) * 8 - cooling + jitter, 1);
      }
      case "throttle_pct": return round(Math.max(0, Math.min(100, ph.thr + jitter)), 1);
      case "fuel_level_pct": return round(64 - (t / 60) * 0.4, 1);
      case "timing_adv_deg": return round(8 + ph.thr / 8 + jitter, 1);
      case "rail_pressure_kpa":
        return Math.round(295000 + (ph.load / 100) * 1350000 + jitter * 4000);
      default: return null;
    }
  }

  readPids(pids) {
    if (!this._connected) return Promise.reject(new Error("simulator not connected"));
    const t = (performance.now() - this.t0) / 1000;
    const out = {};
    for (const pid of pids) out[pid.key] = this._value(pid.key, t);
    return Promise.resolve(out);
  }

  readStatus() {
    return Promise.resolve({ mil: true, dtc_count: 2 });
  }

  readDtcs() {
    return Promise.resolve({
      stored: [
        { code: "P0401", description: "Exhaust Gas Recirculation Flow Insufficient Detected" },
        { code: "P2002", description: "Particulate Trap Efficiency Below Threshold" },
      ],
      pending: [
        { code: "P0299", description: "Turbo/Super Charger Underboost" },
      ],
    });
  }

  /**
   * UDS line sender for the VW tune tab (demo car answers the whole
   * stage -> deploy flow). Reuses the canned command factory from vw.js
   * when it is loaded (browser: always; node tests: optional).
   */
  udsCommand() {
    if (!this._udsCmd) {
      this._udsCmd = (typeof VwDemoCommand === "function")
        ? VwDemoCommand()
        : null;
    }
    return this._udsCmd;
  }
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = { SimulatedAdapter };
}
