# OBD2 Scanner — VW Polo 1.5 TDI (2016) · Bluetooth/WiFi ELM327

A cross-platform OBD-II scanner for a **2016 VW Polo 1.5 TDI Highline** built
around a cheap **ELM327** adapter:

| Platform | Tech | Transport |
|---|---|---|
| **Android APK** (`android/`) | Python 3.10+ · Kivy · **python-OBD** | Bluetooth Classic SPP **and** BLE (auto-detect) |
| **iOS / any browser** (`obd_web/`) | HTML · CSS · JavaScript (no framework) | **Web Bluetooth** (BLE) + **WiFi ELM327** via local bridge |
| **Shared logic** (`shared/`) | one JSON definition file + mirrored decoders | — |

Everything updates every **2 seconds**, logs **timestamped CSV**, shows
**stored + pending DTCs with descriptions**, survives disconnects with
automatic reconnect, and marks unsupported PIDs instead of failing — all in a
dark, night-driving-friendly UI.

---

## Repository layout

```
├── shared/                        ← single source of truth for both platforms
│   ├── definitions/
│   │   ├── pids.json              ← every PID: mode/pid/scaling/unit/TDI notes
│   │   ├── dtc_descriptions.json  ← 2000+ code→description entries (from python-OBD)
│   │   └── vw_adaptations.json    ← VW modules + feature catalog (risk tiers, DIDs)
│   └── python/obd_shared/         ← Python implementation (used by the APK)
│       ├── definitions.py         ← JSON loader + decoders (linear/percent/…)
│       ├── dtc.py                 ← DTC byte decoding + description lookup
│       ├── csv_logger.py          ← timestamped CSV writer
│       ├── session.py             ← poll loop, reconnect, unsupported-PID handling
│       ├── uds.py                 ← UDS client (0x10/0x22/0x2E/0x3E, NRCs)
│       ├── coding.py              ← stage→tune→deploy engine (risk gates, CAS, rollback)
│       └── simulator.py           ← demo vehicle (no car needed)
├── android/                       ← Kivy app + buildozer APK build
│   ├── main.py                    ← dashboard UI (Live / Faults / VW Tune / Log)
│   ├── bt_bridge.py               ← RFCOMM & BLE-GATT → PTY bridge for python-OBD
│   ├── obd_adapter.py             ← python-OBD VehicleAdapter (+ Mode-22 + raw UDS)
│   ├── permissions.py             ← runtime BLUETOOTH/SCAN/location requests
│   ├── icon.png                   ← launcher icon
│   └── build.sh                   ← sync shared code, then buildozer
├── obd_web/                       ← iOS/web dashboard (serve over HTTP)
│   ├── index.html  css/style.css
│   └── js/  core.js elm327.js transports.js uds.js vw.js sim.js session.js app.js
├── bridge/elm327_bridge.py        ← stdlib-only HTTP + WebSocket⇄TCP bridge (WiFi path)
├── .github/workflows/build-apk.yml← CI: buildozer → APK artifact
├── tools/                         ← sync_shared.py, gen_dtc_json.py
└── tests/                         ← pytest + node tests (shared byte vectors)
```

**How sharing works:** `shared/definitions/pids.json` is fetched by the web
page *and* loaded by the Python package, and the decoder functions exist in
both languages against the *same* test vectors (`tests/vectors.py` ↔
`tests/js/core.test.mjs`), so a PID added once behaves identically everywhere.

---

## Quick start

### 1. See the UI without a car (any platform)

```bash
python3 -m http.server 8000          # from the repository root
# open http://localhost:8000/obd_web/?demo=1
```

or on desktop with Kivy: `python3 android/main.py --demo`
(install `android/requirements.txt` first).

### 2. Android APK

**One-click APK download/install:** [Download the latest Android APK](https://github.com/yashasvamoond-commits/OBD/releases/download/latest-apk/obd2-scanner-polo-debug.apk) on your phone, open the downloaded file, and approve Android's install prompt. If Android asks, allow your browser or file manager to install unknown apps. This permanent link is populated after the first successful manual build.

**Build or refresh the APK:** `.github/workflows/build-apk.yml` runs buildozer on GitHub Actions (Python 3.11, JDK 17, SDK/NDK cached between runs). Open **Actions → Build Android APK → Run workflow** to build and publish/replace the APK at the download link above. Pushes and pull requests still produce the **`obd2-scanner-polo-debug-apk`** workflow artifact for testing. (This is the practical path when your machine cannot reach `dl.google.com` for the SDK/NDK.)

**Option B — local build:**

```bash
# one-time host setup: see android/build.sh header (JDK 17, SDK/NDK via buildozer)
python3 -m venv .venv && . .venv/bin/activate
pip install buildozer
cd android && ./build.sh            # APK lands in android/bin/
```

Install, then:

1. **Pair** the ELM327 in Android Settings → Bluetooth (PIN `1234` or `0000`).
2. Plug the adapter into the OBD-II port (under the steering wheel, Polo),
   ignition **ON** (engine may stay off).
3. Open the app → **CONNECT**. It auto-detects paired adapters named like
   `OBDII`, `ELM327`, `Vgate`, `Veepeak`, `V-LINK`, … (falls back to a
   scan + picker). BLE-only clones are tried over GATT automatically.
4. Grant the Bluetooth/location permission prompts (required by Android for
   discovery — see `android/permissions.py`).
5. **LOG** tab → *START LOGGING* → CSV lands in
   `Android/data/com.obdscanner.polotdi/files/` (path shown + copy button).

Build details (`android/buildozer.spec`): `android.api = 33`, permissions
`BLUETOOTH, BLUETOOTH_ADMIN, BLUETOOTH_CONNECT, BLUETOOTH_SCAN,
ACCESS_FINE_LOCATION, ACCESS_COARSE_LOCATION`, requirements
`kivy,pyjnius,pyserial,pint,obd`.

### 3. iPhone / browser (iOS version)

Safari (all versions, incl. every iOS browser) **does not implement Web
Bluetooth**, and *no* browser can open the raw TCP socket that a WiFi ELM327
exposes — the web app therefore supports three paths, picked in
**Settings → Connection**:

#### a) WiFi ELM327 + bridge — recommended on iPhone

Browsers only speak HTTP/WebSocket, so a tiny dependency-free relay runs on a
machine that shares the adapter's network:

```bash
# on a laptop / Raspberry Pi / Termux phone on the SAME network as the adapter
python3 bridge/elm327_bridge.py            # defaults: 192.168.0.10:35000, port 8080
# it prints:  http://<your-lan-ip>:8080/obd_web/
```

**Connecting the WiFi ELM327 to your iPhone hotspot (step by step):**

1. iPhone → **Settings → Personal Hotspot → Allow Others to Join** (note the
   password). Keep Bluetooth off if you are not using a BLE adapter.
2. Make the adapter join that hotspot:
   * Most WiFi clones broadcast their own network first — join it from the
     iPhone (Settings → Wi‑Fi, network like `WiFi_OBDII` /
     `WirelessOBD`, password `12345678`), open the adapter's config page
     (usually `http://192.168.0.10`) and set **client/STA mode** to join your
     hotspot SSID. Some clones ship a vendor app that does this in one tap.
   * If the adapter has **no client mode** (AP-only): connect *both* the
     iPhone and the bridge machine to the adapter's own Wi‑Fi (many adapters
     allow a second client), then continue with step 4.
3. Start the bridge on a machine on that same network (home Wi‑Fi or the
   iPhone hotspot — a laptop tethered to the hotspot works):
   `python3 bridge/elm327_bridge.py --obd-host 192.168.0.10`
4. On the iPhone open the printed URL — e.g. `http://192.168.1.23:8080/obd_web/`.
   It must be plain `http://` on the LAN: an `https://` host (or a hosted
   copy like GitHub Pages) would block the insecure local WebSocket.
5. **Settings → WiFi ELM327 + bridge → CONNECT** (leave *Bridge URL* empty
   for same-origin; otherwise `ws://<bridge-ip>:8080/ws`).
6. Ignition ON → live data, Faults tab, **DOWNLOAD CSV** (browser download).

> If the bridge and page are on the same phone (Android + Termux), even an
> `https://` page can reach `ws://127.0.0.1` (loopback is exempt from mixed
> content), but the LAN flow above is the tested path.

#### b) Bluetooth LE adapters (Web Bluetooth)

Works in Chrome/Edge (Android & desktop). On iPhone, Safari has no Web
Bluetooth — use one of:

* **Bluefy** or **WebBLE** browser (App Store) → open the page → CONNECT →
  *Bluetooth LE*;
* the **iOSWebBLE** Safari extension (adds `navigator.bluetooth`), enabled
  under Settings → Apps → Safari → Extensions;
* a **classic-BT ELM327 is invisible to every iPhone browser** — use (a).

The page auto-probes the vendor UART profiles used by ELM327 BLE clones
(`FFF0/FFF1/FFF2`, `FFE0/FFE1`, `18F0/18F1/18F2`, then a generic GATT scan)
and remembers your device for prompt-free reconnects.

#### c) Demo

*DEMO* button runs the same simulated 1.5 TDI as the Android app (warm-up
curve, drive cycle, classic diesel fault codes) — useful to explore the UI.

---

## What is logged / shown

* **Dashboard:** RPM (hero card), vehicle speed, coolant temp, **turbo boost**
  (derived: MAP − ambient, with raw MAP also logged), MAF, engine load,
  **EGR commanded + EGR error**, short/long-term fuel trim, O2 sensor 1/2
  voltage, intake air temp, throttle, fuel level, timing advance,
  **common-rail fuel pressure (PID 0x23)**.
* **Faults:** MIL lamp, DTC count from PID 0x01, **stored (mode 03)** and
  **pending (mode 07)** codes with descriptions from the shared table.
* **CSV columns** (identical on both platforms):
  `timestamp_iso, epoch_ms, <every PID>, boost_kpa, mil, dtc_count,
  dtc_stored, dtc_pending`
* **Error handling:** ELM327 “NO DATA”/missing bitmap → PID marked unsupported
  and *dormant for 60 s* (re-probed later, never hammered); transport loss →
  exponential backoff reconnect (2 s → 30 s); ignition-off is reported as a
  clear message instead of a silent hang.

## VW feature unlocking — stage → tune → deploy

Both apps ship a **VW TUNE** tab (Android: 4th tab; web: between FAULTS
and SETTINGS) that unlocks comfort features on the Polo's modules over
**UDS (ISO 14229)** using a guarded three-step workflow.

**Catalog** — `shared/definitions/vw_adaptations.json` defines the modules
(cluster `0x17` at CAN 720/728, central electrics `0x09` at 726/72E,
comfort `0x46`, doors `0x42`, …) and every feature with a **risk tier**:

| Tier | Examples | Behaviour |
|---|---|---|
| `safe` | needle sweep / gauge staging, coming & leaving home, comfort blinker, read-only VIN/coding inspection | stage → tune → deploy directly |
| `caution` | cornering lights, mirror auto-fold | same flow, but **confirm required at tune *and* deploy** |
| `restricted` | engine power tune, odometer, airbag, immobiliser | **blocked by design** — the UI explains why, no write path exists |

**Workflow** (identical on both platforms, one shared implementation):

1. **IDENTIFY** — probes the catalog CAN ids with an extended session
   (`10 03`) so you know the module answers before touching anything.
2. **1 · STAGE** — reads the record (`22`) and freezes it as the backup.
   Nothing is written to the car.
3. **Tune** — pick byte/bit (long coding) or the channel value; the diff
   previews live (`410F01 → 410E01`) and still writes nothing.
4. **3 · DEPLOY** — *compare-and-swap*: re-reads first and refuses if the
   record changed since staging, writes with `2E`, then **reads back to
   verify**. The original bytes stay in the backup + audit log.
5. **ROLLBACK** — writes the backup back and verifies it, the same way.

Audit trail: JSONL `vw_tunes/audit.log` next to the app's data dir on
Android, `localStorage` (`vw.audit`) on the web.

**DIDs:** adaptation channel→DID mappings live in VCDS label files
(`.clb`) / OBDeleven, so where the catalog shows *DID not set* you paste
the DID once from your label file and hit **SAVE** — it is remembered.
The catalog's long-coding entries default to DID `0x0600` (the standard
VAG UDS coding record) with the common byte/bit where known; always
confirm against *your* module's label file.

**Boundaries (deliberate):** extended session only — programming session
`10 02` is refused; no security-access seed/key algorithms; **no ECU
firmware flashing** (power tunes are a different, brick-riskier tool
class and stay out of scope); safety modules never write; SFD-protected
post-2019 cars reject writes until an official online unlock — this app
does not attempt to bypass that.

Before you touch anything: ignition ON, battery above ~12.4 V, one change
at a time, road-test after coding, and clear any transient DTCs the
module logged during the write.

## TDI-specific notes & extending PIDs

Every PID in `shared/definitions/pids.json` carries a `tdi_note` shown in the
UIs, e.g.:

* `rail_pressure_kpa` — ★ common-rail pressure (×10 kPa): ~300 000 kPa idle,
  up to ~1 800 000 kPa full load; low rail + `P0087` = injector/pump/rail
  sensor fault.
* `egr_pct` / `egr_error_pct` — commanded vs. measured EGR; steady deviation
  = carboned-up valve (classic `P0401` on these engines).
* `stft_pct` / `ltft_pct` — gasoline-style trim is usually **unsupported** on
  the 1.5 TDI; the apps show “—” instead of erroring.
* `boost_kpa` — gauge boost = MAP − 101.3 kPa (extendable to barometric PID
  `0x33` if your ECU reports it).

**Adding a VAG/UDS manufacturer PID (Mode 22):**

1. Verify the data identifier for your ECU (VCDS/OBD11 label file) — the
   placeholder in `pids.json` → `custom_pid_example` is *not* a real DID.
2. Add the PID entry to `shared/definitions/pids.json` (`mode: 34`, i.e. hex
   `0x22`, plus your decoder).
3. Register the matching command in `android/obd_adapter.py`:

   ```python
   import obd
   CUSTOM_COMMANDS.append(obd.OBDCommand(
       "MY_PID", "description", b"22XXYY", 4,
       obd.decoders.uas(0x00), obd.ECU.ENGINE, False))
   ```

   Mode-22 reads are always sent with `force=True` (they never appear in the
   standard PID bitmap). The web page probes them automatically the same way.

## Tests

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install pytest
python3 -m pytest tests/ -q          # decoders, DTCs, CSV, session, UDS + tune workflow
node tests/js/core.test.mjs          # same vectors against the JS mirror
node tests/js/uds.test.mjs           # UDS client + stage→tune→deploy (JS mirror)
node tests/js/bridge.test.mjs        # mock ELM327 ⇄ bridge ⇄ WebSocket e2e
python3 tools/sync_shared.py --check # APK staging copy is fresh
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| “No paired Bluetooth devices” (Android) | Pair the ELM327 in system settings first (PIN `1234`/`0000`), then CONNECT |
| Permission denied prompts never appear | Android Settings → Apps → OBD2 Scanner → Permissions → allow *Nearby devices* + *Location* |
| “adapter answered but the car did not” | Ignition ON (engine off is fine); check the adapter is fully seated in the 16-pin port |
| Values stuck / “reconnecting …” | Another app holding the adapter (close OBD scanners/ELM apps); BLE adapters accept one connection at a time |
| `NO DATA` everywhere | Adapter is connected but ECU silent — try ignition cycle; some PIDs genuinely don’t exist on diesels (that’s the “—” state) |
| iPhone: CONNECT fails on WiFi path | Bridge must be on the adapter’s network and the page opened via its printed `http://` URL; check `--obd-host` matches your adapter IP (common: `192.168.0.10`, `192.168.4.1`, `192.168.43.1`) |
| iPhone: no BLE picker | Safari lacks Web Bluetooth — use Bluefy/WebBLE or the iOSWebBLE extension (see guides in Settings) |
| Desktop build host errors | `termios` import issues on old p4a → add `android.p4a_whitelist = lib-dynload/termios.so` (commented in buildozer.spec) |

## Notes & licensing

* python-OBD (`obd`) is **GPL-2.0** and powers the Android backend; the DTC
  description table in `shared/definitions/dtc_descriptions.json` is generated
  from python-OBD’s database (`tools/gen_dtc_json.py`) — attribution is
  embedded in the file. Regenerate instead of editing it by hand.
* Scan mode never clears fault codes. Writes exist in exactly one place —
  the VW TUNE tab — and only through the staged workflow above (backup →
  CAS → verified write → rollback), never to safety modules and never as
  firmware flashing.
* Safe driving: check the phone before setting off; the dashboard is designed
  for glanceable night use (dark theme, colour used only for warnings).
