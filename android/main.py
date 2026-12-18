#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OBD2 Scanner - Kivy dashboard (Android APK entry point).

Dark, mobile-first UI for a 2016 VW Polo 1.5 TDI Highline:

    header     title, connection status, DEMO + Connect buttons
    tab strip  Dashboard | Faults | VW Tune | Log
    content    live metric cards (2 s refresh) / stored+pending DTCs /
               VW stage->tune->deploy coding workflow / CSV log

Threading model: all OBD I/O runs on the session worker thread (python-OBD is
blocking). Results are pushed into a queue and drained on the Kivy main thread
by a Clock callback - never touch widgets off the main thread.
"""

from __future__ import annotations

import argparse
import logging
import queue
import sys
import threading
import time
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
for _p in (_HERE, str(Path(_HERE).parent / "shared" / "python")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from kivy.app import App  # noqa: E402
from kivy.clock import Clock  # noqa: E402
from kivy.core.clipboard import Clipboard  # noqa: E402
from kivy.metrics import dp, sp  # noqa: E402
from kivy.graphics import Color, RoundedRectangle  # noqa: E402
from kivy.uix.boxlayout import BoxLayout  # noqa: E402
from kivy.uix.button import Button  # noqa: E402
from kivy.uix.gridlayout import GridLayout  # noqa: E402
from kivy.uix.label import Label  # noqa: E402
from kivy.uix.popup import Popup  # noqa: E402
from kivy.uix.scrollview import ScrollView  # noqa: E402
from kivy.uix.spinner import Spinner  # noqa: E402
from kivy.uix.textinput import TextInput  # noqa: E402
from kivy.utils import platform  # noqa: E402

from obd_shared import (  # noqa: E402
    Definitions,
    OBDSession,
    SessionState,
    SimulatedAdapter,
)
from obd_shared.coding import (  # noqa: E402
    Catalog,
    RiskViolation,
    StageError,
    StageManager,
    TuneStore,
    apply_bit_change,
    apply_enum_change,
    diff_hex,
)
from obd_shared.uds import ElmUdsLink, UdsClient, UdsError  # noqa: E402

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("obdscanner")

# ---------------------------------------------------------------------------
# Dark theme
# ---------------------------------------------------------------------------
C_BG = (0.043, 0.055, 0.078, 1)      # #0B0E14
C_PANEL = (0.078, 0.102, 0.145, 1)   # #141A24
C_CARD = (0.086, 0.114, 0.165, 1)    # #161D2A
C_CARD_HERO = (0.105, 0.145, 0.216, 1)
C_TEXT = (0.898, 0.914, 0.941, 1)    # #E5E9F0
C_MUTED = (0.545, 0.576, 0.655, 1)   # #8B93A7
C_ACCENT = (0.133, 0.827, 0.933, 1)  # #22D3EE
C_GREEN = (0.204, 0.827, 0.600, 1)   # #34D399
C_AMBER = (0.984, 0.749, 0.141, 1)   # #FBBF24
C_RED = (0.973, 0.443, 0.443, 1)     # #F87171

STATE_COLORS = {
    SessionState.DISCONNECTED: C_MUTED,
    SessionState.CONNECTING: C_AMBER,
    SessionState.CONNECTED: C_GREEN,
    SessionState.RECONNECTING: C_AMBER,
}


def _fmt(key: str, value) -> str:
    """Human-friendly number formatting per signal."""
    if value is None:
        return "—"
    if key in ("o2_b1s1_v", "o2_b1s2_v"):
        return f"{value:.3f}"
    if key in (
        "maf_gps", "stft_pct", "ltft_pct", "egr_pct", "egr_error_pct",
        "load_pct", "throttle_pct", "fuel_level_pct", "speed_kph",
        "coolant_c", "iat_c", "boost_kpa", "map_kpa", "timing_adv_deg",
    ):
        return f"{value:.1f}"
    if abs(value) >= 10000:  # rail pressure in kPa
        return f"{value:,.0f}".replace(",", " ")
    return f"{value:.0f}"


def _color_for(key: str, value):
    """Status colouring - kept gentle for night driving."""
    if value is None:
        return C_MUTED
    if key == "coolant_c":
        if value > 110:
            return C_RED
        if value > 105:
            return C_AMBER
        return C_GREEN
    if key == "boost_kpa":
        if value > 120:
            return C_RED
        if value > 70:
            return C_AMBER
        return C_GREEN
    if key in ("stft_pct", "ltft_pct", "egr_error_pct"):
        return C_AMBER if abs(value) > 10 else C_TEXT
    if key == "rpm":
        return C_ACCENT
    if key == "rail_pressure_kpa":
        return C_AMBER if value > 1_750_000 else C_TEXT
    return C_TEXT


class MetricCard(BoxLayout):
    """One dashboard tile: big value + unit + caption."""

    def __init__(self, key: str, label: str, unit: str, hero: bool = False, **kw):
        super().__init__(
            orientation="vertical",
            padding=[dp(14), dp(10), dp(14), dp(8)],
            spacing=dp(2),
            **kw,
        )
        self.key = key
        bg_color = C_CARD_HERO if hero else C_CARD
        with self.canvas.before:
            self._bg = Color(*bg_color)
            self._rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(12)])
        self.bind(pos=self._sync_geo, size=self._sync_geo)

        top = BoxLayout(size_hint_y=None, height=dp(48) if hero else dp(40))
        self.value_lbl = Label(
            text="—",
            font_size=sp(40) if hero else sp(27),
            bold=True,
            color=C_MUTED,
            halign="left",
            valign="middle",
        )
        self.value_lbl.bind(size=lambda w, s: setattr(w, "text_size", s))
        unit_lbl = Label(
            text=unit,
            font_size=sp(12),
            color=C_MUTED,
            size_hint_x=None,
            width=dp(64),
            halign="right",
            valign="middle",
        )
        unit_lbl.bind(size=lambda w, s: setattr(w, "text_size", s))
        top.add_widget(self.value_lbl)
        top.add_widget(unit_lbl)

        caption = Label(
            text=label.upper(),
            font_size=sp(11),
            color=C_MUTED,
            halign="left",
            valign="middle",
            size_hint_y=None,
            height=dp(16),
        )
        caption.bind(size=lambda w, s: setattr(w, "text_size", s))

        self.add_widget(top)
        self.add_widget(caption)

    def _sync_geo(self, *_):
        self._rect.pos = self.pos
        self._rect.size = self.size

    def set_value(self, value) -> None:
        self.value_lbl.text = _fmt(self.key, value)
        self.value_lbl.color = _color_for(self.key, value)


def _code_row(code: str, description: str, accent) -> BoxLayout:
    row = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(10))
    code_lbl = Label(
        text=code, font_size=sp(15), bold=True, color=accent,
        size_hint_x=None, width=dp(70), halign="left", valign="middle",
    )
    code_lbl.bind(size=lambda w, s: setattr(w, "text_size", s))
    desc_lbl = Label(
        text=description or "no description in database",
        font_size=sp(13), color=C_TEXT if description else C_MUTED,
        halign="left", valign="middle",
    )
    desc_lbl.bind(size=lambda w, s: setattr(w, "text_size", s))
    row.add_widget(code_lbl)
    row.add_widget(desc_lbl)
    return row


class ObdScannerApp(App):
    title = "OBD2 Scanner - Polo 1.5 TDI"

    def __init__(self, args, **kw):
        super().__init__(**kw)
        self.args = args
        self.defs = Definitions.load()
        self.db = None  # lazy: DTCDatabase only needed on the Faults tab
        self.session: OBDSession | None = None
        self.events: "queue.Queue" = queue.Queue()
        self.cards: dict[str, MetricCard] = {}
        self._last_rx = 0.0
        self._last_error = ""
        self._status_msg = ""
        self._state = SessionState.DISCONNECTED
        self._tab = "dashboard"
        self._dtcs = {"stored": [], "pending": []}
        self._status = {}
        self._log_path: Path | None = None
        self._log_rows = 0
        self._picker_popup: Popup | None = None

    # -- helpers ----------------------------------------------------------

    def u(self, fn) -> None:
        """Run ``fn`` on the Kivy main thread (safe from any thread)."""
        Clock.schedule_once(lambda _dt: fn(), 0)

    def push(self, event) -> None:
        self.events.put(event)

    def _drain(self, _dt) -> None:
        for _ in range(64):
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "state":
                self._on_state(SessionState(payload))
            elif kind == "status":
                self._status_msg = payload
                self._last_error = ""
                self._render_status()
            elif kind == "error":
                self._last_error = payload
                self._render_status()
            elif kind == "reading":
                self._on_reading(*payload)
            elif kind == "dtcs":
                self._dtcs = payload
                if self._tab == "faults":
                    self._render_faults()

    # -- layout -----------------------------------------------------------

    def build(self):
        from kivy.core.window import Window

        Window.clearcolor = C_BG

        root = BoxLayout(orientation="vertical", padding=dp(10), spacing=dp(8))

        # header -----------------------------------------------------------
        header = BoxLayout(size_hint_y=None, height=dp(46), spacing=dp(8))
        titles = BoxLayout(orientation="vertical", size_hint_x=1, spacing=0)
        titles.add_widget(Label(
            text="OBD2 SCANNER", font_size=sp(17), bold=True, color=C_TEXT,
            halign="left", valign="bottom", size_hint_y=0.6,
        ))
        titles.add_widget(Label(
            text=f"VW POLO {self.defs.vehicle.get('year', '')} "
                 f"{self.defs.vehicle.get('engine', '')} · "
                 f"{self.defs.vehicle.get('trim', '')}".upper(),
            font_size=sp(10), color=C_ACCENT, halign="left", valign="top",
            size_hint_y=0.4,
        ))
        for t in titles.children:
            t.bind(size=lambda w, s: setattr(w, "text_size", s))
        header.add_widget(titles)
        header.add_widget(self._btn("DEMO", self._toggle_demo, width=dp(66)))
        self.connect_btn = self._btn("CONNECT", self._on_connect_press, width=dp(104))
        self.connect_btn.background_color = C_ACCENT[:3] + (1,)
        header.add_widget(self.connect_btn)
        root.add_widget(header)

        # status bar -------------------------------------------------------
        status_bar = BoxLayout(size_hint_y=None, height=dp(30), spacing=dp(8))
        self.status_dot = Label(text="●", font_size=sp(14), color=C_MUTED,
                                size_hint_x=None, width=dp(18))
        self.status_lbl = Label(text="disconnected", font_size=sp(12),
                                color=C_MUTED, halign="left", valign="middle")
        self.status_lbl.bind(size=lambda w, s: setattr(w, "text_size", s))
        self.age_lbl = Label(text="", font_size=sp(11), color=C_MUTED,
                             size_hint_x=None, width=dp(150), halign="right",
                             valign="middle")
        self.age_lbl.bind(size=lambda w, s: setattr(w, "text_size", s))
        status_bar.add_widget(self.status_dot)
        status_bar.add_widget(self.status_lbl)
        status_bar.add_widget(self.age_lbl)
        root.add_widget(status_bar)

        # tab strip --------------------------------------------------------
        tabs = BoxLayout(size_hint_y=None, height=dp(42), spacing=dp(6))
        self.tab_btns = {}
        for key, label in (("dashboard", "DASHBOARD"), ("faults", "FAULTS"),
                           ("vw", "VW TUNE"), ("log", "LOG")):
            b = self._btn(label, lambda _w, k=key: self._show_tab(k))
            self.tab_btns[key] = b
            tabs.add_widget(b)
        root.add_widget(tabs)

        # content ----------------------------------------------------------
        self.content = BoxLayout(size_hint_y=1)
        root.add_widget(self.content)

        self._build_dashboard()
        self._build_log_tab()
        self._show_tab("dashboard")

        Clock.schedule_interval(self._drain, 0.15)
        Clock.schedule_interval(self._tick, 1.0)

        if self.args.demo:
            Clock.schedule_once(lambda _dt: self._start_demo(), 0.5)
        return root

    @staticmethod
    def _btn(text, on_press, width=None) -> Button:
        b = Button(
            text=text, font_size=sp(12), bold=True,
            background_normal="", background_color=C_PANEL,
            color=C_TEXT, size_hint_x=None if width else 1,
        )
        if width:
            b.width = width
        b.bind(on_press=on_press)
        return b

    # -- dashboard --------------------------------------------------------

    def _build_dashboard(self) -> None:
        self.dash_scroll = ScrollView(size_hint=(1, None))
        self.dash_grid = GridLayout(
            cols=2, size_hint_y=None, padding=[dp(4), dp(4)],
            spacing=dp(10), row_default_height=dp(94), row_force_default=True,
        )
        self.dash_grid.bind(minimum_height=self.dash_grid.setter("height"))

        # cards in JSON order, hero (RPM) first, derived boost right after MAP
        ordered = sorted(self.defs.pids, key=lambda p: 0 if p.hero else 1)
        emitted = set()
        for pid in ordered:
            self._add_card(pid.key, pid.label, pid.unit, hero=pid.hero)
            emitted.add(pid.key)
            for d in self.defs.derived:
                if d.source == pid.key and d.key not in emitted:
                    self._add_card(d.key, d.label, d.unit)
                    emitted.add(d.key)
        for d in self.defs.derived:  # safety net for orphans
            if d.key not in emitted:
                self._add_card(d.key, d.label, d.unit)

        self.dash_scroll.add_widget(self.dash_grid)
        # dashboard is cached so tab switches keep card state
        self.dashboard_container = BoxLayout()
        self.dashboard_container.add_widget(self.dash_scroll)

    def _add_card(self, key: str, label: str, unit: str, hero: bool = False) -> None:
        card = MetricCard(key, label, unit, hero=hero)
        self.cards[key] = card
        self.dash_grid.add_widget(card)

    # -- faults tab -------------------------------------------------------

    def _build_faults_tab(self) -> None:
        self.faults_container = BoxLayout(orientation="vertical", padding=dp(6), spacing=dp(8))
        head = BoxLayout(size_hint_y=None, height=dp(40), spacing=dp(8))
        self.mil_lbl = Label(text="● MIL OFF", font_size=sp(15), bold=True,
                             color=C_GREEN, halign="left", valign="middle")
        self.mil_lbl.bind(size=lambda w, s: setattr(w, "text_size", s))
        head.add_widget(self.mil_lbl)
        refresh = self._btn("REFRESH", lambda _w: self._manual_dtc_refresh())
        refresh.width = dp(96)
        head.add_widget(refresh)
        self.faults_container.add_widget(head)

        self.faults_scroll = ScrollView(size_hint=(1, 1))
        self.faults_list = BoxLayout(orientation="vertical", size_hint_y=None, spacing=dp(4))
        self.faults_list.bind(minimum_height=self.faults_list.setter("height"))
        self.faults_scroll.add_widget(self.faults_list)
        self.faults_container.add_widget(self.faults_scroll)

        note = Label(
            text="Codes re-read automatically about every 30 s while connected.\n"
                 "Ignition ON, engine OFF gives the cleanest static read.",
            font_size=sp(11), color=C_MUTED, halign="center", valign="middle",
            size_hint_y=None, height=dp(34),
        )
        note.bind(size=lambda w, s: setattr(w, "text_size", s))
        self.faults_container.add_widget(note)
        self._render_faults()

    def _render_faults(self) -> None:
        if not hasattr(self, "faults_list"):
            return
        if self.db is None:
            from obd_shared import DTCDatabase

            self.db = DTCDatabase.load()
        self.faults_list.clear_widgets()

        mil = self._status.get("mil")
        count = self._status.get("dtc_count")
        stored = self._dtcs.get("stored", [])
        pending = self._dtcs.get("pending", [])
        if mil is None and not stored and not pending:
            self.mil_lbl.text = "● NO DATA YET"
            self.mil_lbl.color = C_MUTED
        else:
            self.mil_lbl.text = f"● MIL {'ON' if mil else 'OFF'}  ·  " \
                                f"{len(stored)} stored  ·  {len(pending)} pending"
            self.mil_lbl.color = C_RED if mil else C_GREEN

        def section(title: str, entries, accent):
            heading = Label(
                text=title, font_size=sp(12), bold=True, color=C_MUTED,
                halign="left", size_hint_y=None, height=dp(26),
            )
            heading.bind(size=lambda w, s: setattr(w, "text_size", s))
            self.faults_list.add_widget(heading)
            if not entries:
                empty = Label(
                    text="none",
                    font_size=sp(13), color=C_MUTED, halign="left",
                    size_hint_y=None, height=dp(26),
                )
                empty.bind(size=lambda w, s: setattr(w, "text_size", s))
                self.faults_list.add_widget(empty)
                return
            for e in entries:
                row = _code_row(e.get("code", "?"), e.get("description", ""), accent)
                self.faults_list.add_widget(row)

        section(f"STORED / CONFIRMED ({len(stored)})", stored, C_RED)
        section(f"PENDING / CURRENT CYCLE ({len(pending)})", pending, C_AMBER)

    def _manual_dtc_refresh(self) -> None:
        session = self.session
        if session is None or not session.running:
            self.push(("error", "connect first - DTCs are read from the car"))
            return

        def worker():
            try:
                report = session.adapter.read_dtcs()
                status = session.adapter.read_status()
                session.last_dtcs = report
                session.last_status = status
                self.push(("dtcs", report))
                self.push(("status", f"DTCs refreshed · {len(report['stored'])} stored"))
            except Exception as exc:  # noqa: BLE001
                self.push(("error", f"DTC refresh failed: {exc}"))

        threading.Thread(target=worker, daemon=True).start()

    # -- log tab ----------------------------------------------------------

    def _build_log_tab(self) -> None:
        self.log_container = BoxLayout(orientation="vertical", padding=dp(10), spacing=dp(10))

        intro = Label(
            text="Records every reading to a timestamped CSV file\n"
                 "(RPM, temps, boost, MAF, EGR, trims, O2, rail pressure + DTCs).",
            font_size=sp(13), color=C_MUTED, halign="center", valign="middle",
            size_hint_y=None, height=dp(46),
        )
        intro.bind(size=lambda w, s: setattr(w, "text_size", s))
        self.log_container.add_widget(intro)

        self.log_btn = self._btn("START LOGGING", self._toggle_log)
        self.log_btn.height = dp(48)
        self.log_btn.size_hint_y = None
        self.log_btn.font_size = sp(14)
        self.log_container.add_widget(self.log_btn)

        self.log_path_lbl = Label(text="no file yet", font_size=sp(12),
                                  color=C_TEXT, halign="left", valign="top",
                                  size_hint_y=None, height=dp(54))
        self.log_path_lbl.bind(size=lambda w, s: setattr(w, "text_size", s))
        self.log_container.add_widget(self.log_path_lbl)

        self.log_rows_lbl = Label(text="", font_size=sp(13), color=C_ACCENT,
                                  halign="left", valign="middle",
                                  size_hint_y=None, height=dp(24))
        self.log_rows_lbl.bind(size=lambda w, s: setattr(w, "text_size", s))
        self.log_container.add_widget(self.log_rows_lbl)

        copy_btn = self._btn("COPY FILE PATH", lambda _w: self._copy_log_path())
        copy_btn.size_hint_y = None
        copy_btn.height = dp(44)
        self.log_container.add_widget(copy_btn)

        hint = Label(
            text=self._log_location_hint(),
            font_size=sp(11), color=C_MUTED, halign="center", valign="middle",
            size_hint_y=None, height=dp(72),
        )
        hint.bind(size=lambda w, s: setattr(w, "text_size", s))
        self.log_container.add_widget(hint)
        self.log_container.add_widget(Label(size_hint_y=1))  # spacer

    @staticmethod
    def _log_location_hint() -> str:
        if platform == "android":
            return ("Files land in this app's external files folder:\n"
                    "Android/data/com.obdscanner.polotdi/files/ (visible in the\n"
                    "Files app / over USB). Copy the path above to share it.")
        return "Files are written to ./logs/ relative to the working directory."

    def default_log_dir(self) -> Path:
        if platform == "android":
            try:
                from jnius import autoclass

                activity = autoclass("org.kivy.android.PythonActivity").mActivity
                ext = activity.getExternalFilesDir(None)
                if ext is not None:
                    return Path(ext.getAbsolutePath())
                return Path(activity.getFilesDir().getAbsolutePath())
            except Exception:  # noqa: BLE001
                return Path.cwd() / "logs"
        return Path.cwd() / "logs"

    def _toggle_log(self, _w) -> None:
        session = self.session
        if session is None:
            self.push(("error", "connect (or start DEMO) before logging"))
            return
        if session.logging_active:
            path = session.stop_logging()
            self._log_path = path
            self._log_rows = session.log_rows
            self.log_btn.text = "START LOGGING"
            self.log_btn.background_color = C_PANEL[:3] + (1,)
            self._refresh_log_labels()
        else:
            path = session.start_logging(self.default_log_dir())
            self._log_path = path
            self.log_btn.text = "STOP LOGGING"
            self.log_btn.background_color = C_RED[:3] + (1,)
            self._refresh_log_labels()

    def _copy_log_path(self) -> None:
        if not self._log_path:
            self.push(("error", "no log file yet"))
            return
        Clipboard.copy(str(self._log_path))
        self.push(("status", "file path copied to clipboard"))

    def _refresh_log_labels(self) -> None:
        self.log_path_lbl.text = str(self._log_path) if self._log_path else "no file yet"
        rows = self.session.log_rows if self.session else self._log_rows
        self.log_rows_lbl.text = f"{rows} rows written" if self._log_path else ""

    # -- VW tune tab -------------------------------------------------------
    # Stage -> tune -> deploy workflow for VW coding/adaptation records.
    # See obd_shared/coding.py for the risk gates, CAS deploy and rollback.

    def _build_vw_tab(self) -> None:
        self.vw_catalog = Catalog.load()
        self.vw_store = TuneStore(Path(self.user_data_dir) / "vw_tunes")
        self.vw_profile = None          # truthy once staged
        self.vw_selected: str | None = None
        self.vw_pairs: dict = {}        # module_id -> identified request id
        self.vw_busy = False
        self.vw_value_sp = None
        self.vw_byte_sp = None
        self.vw_bit_sp = None
        self.vw_state_sp = None
        self.vw_enum_values: dict = {}
        self.vw_result_lbl = None

        c = self.vw_container = BoxLayout(
            orientation="vertical", spacing=dp(6), padding=(0, dp(4), 0, 0)
        )

        intro = Label(
            text="Stage -> tune -> deploy VW coding/adaptations. "
                 "Originals are backed up automatically; every write is "
                 "verified and reversible.",
            font_size=sp(11), color=C_MUTED, halign="center", valign="middle",
            size_hint_y=None, height=dp(44),
        )
        intro.bind(size=lambda w, s: setattr(w, "text_size", s))
        c.add_widget(intro)

        row = BoxLayout(size_hint_y=None, height=dp(40), spacing=dp(6))
        names = [m["name"] for m in self.vw_catalog.modules]
        default_mod = next(
            (m["name"] for m in self.vw_catalog.modules if m["id"] == "0x17"),
            names[0],
        )
        self.vw_module_sp = Spinner(
            text=default_mod, values=names, font_size=sp(12),
            background_normal="", background_color=C_CARD,
            color=C_TEXT, size_hint_x=1,
        )
        row.add_widget(self.vw_module_sp)
        row.add_widget(self._btn("IDENTIFY", self._vw_identify, width=dp(96)))
        c.add_widget(row)

        self.vw_module_lbl = Label(
            text="press IDENTIFY with ignition ON to find the module "
                 "(tries the catalog CAN ids)",
            font_size=sp(10), color=C_MUTED, halign="left", valign="middle",
            size_hint_y=None, height=dp(24),
        )
        self.vw_module_lbl.bind(size=lambda w, s: setattr(w, "text_size", s))
        c.add_widget(self.vw_module_lbl)

        self.vw_list = GridLayout(
            cols=1, size_hint_y=None, spacing=dp(4), padding=(0, dp(2), 0, 0),
        )
        self.vw_list.bind(minimum_height=self.vw_list.setter("height"))
        scroll = ScrollView(size_hint_y=1, do_scroll_x=False)
        scroll.add_widget(self.vw_list)
        c.add_widget(scroll)

        self.vw_detail = BoxLayout(
            orientation="vertical", size_hint_y=None, height=dp(0),
            spacing=dp(4), padding=(dp(4), dp(4), dp(4), dp(4)),
        )
        c.add_widget(self.vw_detail)

        self.vw_status = Label(
            text="", font_size=sp(11), color=C_ACCENT, halign="left",
            valign="middle", size_hint_y=None, height=dp(34),
        )
        self.vw_status.bind(size=lambda w, s: setattr(w, "text_size", s))
        c.add_widget(self.vw_status)

        self._vw_fill_features()

    # -- feature list ------------------------------------------------------

    TIER_COLORS = {"safe": C_GREEN, "caution": C_AMBER, "restricted": C_RED}

    def _vw_fill_features(self) -> None:
        self.vw_list.clear_widgets()
        groups = self.vw_catalog.features_by_tier()
        headers = {
            "safe": "SAFE - low risk, reversible",
            "caution": "CAUTION - double-check before deploy",
            "restricted": "RESTRICTED - blocked by design",
        }
        for tier in ("safe", "caution", "restricted"):
            hdr = Label(
                text=headers[tier], font_size=sp(10), bold=True,
                color=self.TIER_COLORS[tier], halign="left", valign="middle",
                size_hint_y=None, height=dp(22),
            )
            hdr.bind(size=lambda w, s: setattr(w, "text_size", s))
            self.vw_list.add_widget(hdr)
            for feat in groups[tier]:
                self.vw_list.add_widget(self._vw_feature_row(feat))

    def _vw_feature_row(self, feat: dict):
        row = BoxLayout(
            size_hint_y=None, height=dp(54), spacing=dp(6),
            padding=(dp(8), dp(2), dp(4), dp(2)),
        )
        text_col = BoxLayout(orientation="vertical", size_hint_x=1)
        title = Label(
            text=feat.get("title", feat["key"]), font_size=sp(12),
            color=C_TEXT, halign="left", valign="bottom", size_hint_y=0.5,
        )
        effect = Label(
            text=(feat.get("effect") or "")[:88], font_size=sp(9),
            color=C_MUTED, halign="left", valign="top", size_hint_y=0.5,
        )
        for lbl in (title, effect):
            lbl.bind(size=lambda w, s: setattr(w, "text_size", s))
        text_col.add_widget(title)
        text_col.add_widget(effect)
        row.add_widget(text_col)

        tier = feat.get("tier", "safe")
        if tier == "restricted":
            action = "BLOCKED"
        elif feat.get("read_only"):
            action = "READ"
        else:
            action = "TUNE"
        btn = self._btn(
            action, lambda _w, k=feat["key"]: self._vw_open(k), width=dp(78)
        )
        if tier == "restricted":
            btn.color = C_MUTED
            btn.background_color = C_PANEL[:3] + (1,)
        row.add_widget(btn)
        return row

    # -- detail panel ------------------------------------------------------

    def _vw_close(self, *_a) -> None:
        self.vw_selected = None
        self.vw_profile = None
        self.vw_detail.clear_widgets()
        self.vw_detail.height = dp(0)
        self.vw_status.text = ""

    def _vw_open(self, key: str) -> None:
        feat = self.vw_catalog.feature(key)
        self.vw_selected = key
        self.vw_profile = None
        d = self.vw_detail
        d.clear_widgets()

        tier = feat.get("tier", "safe")
        hdr = BoxLayout(size_hint_y=None, height=dp(30), spacing=dp(6))
        t = Label(
            text=feat.get("title", key), font_size=sp(13), bold=True,
            color=C_TEXT, halign="left", valign="middle", size_hint_x=1,
        )
        t.bind(size=lambda w, s: setattr(w, "text_size", s))
        hdr.add_widget(t)
        chip = Label(
            text=tier.upper(), font_size=sp(9), bold=True,
            color=self.TIER_COLORS.get(tier, C_MUTED),
            size_hint_x=None, width=dp(76), halign="center", valign="middle",
        )
        hdr.add_widget(chip)
        hdr.add_widget(self._btn("X", self._vw_close, width=dp(34)))
        d.add_widget(hdr)

        effect = Label(
            text=feat.get("effect", ""), font_size=sp(10), color=C_MUTED,
            halign="left", valign="top", size_hint_y=None, height=dp(32),
        )
        effect.bind(size=lambda w, s: setattr(w, "text_size", s))
        d.add_widget(effect)

        if tier == "restricted":
            blocked = Label(
                text="This function is intentionally not implemented. "
                     "See the guidance in shared/definitions/"
                     "vw_adaptations.json.",
                font_size=sp(11), color=C_RED, halign="left", valign="top",
                size_hint_y=None, height=dp(46),
            )
            blocked.bind(size=lambda w, s: setattr(w, "text_size", s))
            d.add_widget(blocked)
            d.height = dp(130)
            self.vw_status.text = ""
            return

        paths = feat.get("paths") or []
        path = paths[0] if paths else {}

        # DID row (label-file override lives in the store)
        did_row = BoxLayout(size_hint_y=None, height=dp(34), spacing=dp(6))
        did_row.add_widget(Label(
            text="DID", font_size=sp(11), color=C_MUTED,
            size_hint_x=None, width=dp(34),
        ))
        override = self.vw_store.get_override(key)
        did_text = (
            f"0x{override:04X}" if override is not None
            else (str(path.get("did")) if path.get("did") else "")
        )
        self.vw_did_ti = TextInput(
            text=did_text, hint_text="0x0600 (from label file)",
            multiline=False, font_size=sp(12), size_hint_x=1,
            background_color=C_CARD, foreground_color=C_TEXT,
            cursor_color=C_ACCENT, padding=(dp(8), dp(6)),
        )
        did_row.add_widget(self.vw_did_ti)
        did_row.add_widget(self._btn("SAVE", self._vw_save_did, width=dp(64)))
        d.add_widget(did_row)

        note = Label(
            text=path.get("layout_note", ""), font_size=sp(9), color=C_MUTED,
            halign="left", valign="top", size_hint_y=None, height=dp(48),
        )
        note.bind(size=lambda w, s: setattr(w, "text_size", s))
        d.add_widget(note)

        # result line (diffs, deploy results, errors)
        self.vw_result_lbl = Label(
            text="", font_size=sp(11), color=C_ACCENT, halign="left",
            valign="middle", size_hint_y=None, height=dp(32),
        )
        self.vw_result_lbl.bind(size=lambda w, s: setattr(w, "text_size", s))

        if feat.get("read_only"):
            btns = BoxLayout(size_hint_y=None, height=dp(40), spacing=dp(6))
            btns.add_widget(self._btn(
                "READ RECORD", lambda _w: self._vw_run("read")
            ))
            d.add_widget(btns)
            d.add_widget(self.vw_result_lbl)
            d.height = dp(226)
            self.vw_status.text = "read-only inspection - nothing is written"
            return

        # tune controls
        via = path.get("via", "long_coding")
        ctrl = BoxLayout(size_hint_y=None, height=dp(36), spacing=dp(6))
        if via == "channel":
            values = (path.get("encoding") or {}).get("values") or {
                "off": 0, "on": 1,
            }
            self.vw_enum_values = values
            ctrl.add_widget(Label(
                text="value", font_size=sp(11), color=C_MUTED,
                size_hint_x=None, width=dp(44),
            ))
            self.vw_value_sp = Spinner(
                text=str(next(iter(values))), values=[str(v) for v in values],
                font_size=sp(12), background_normal="",
                background_color=C_CARD, color=C_TEXT, size_hint_x=1,
            )
            self.vw_value_sp.bind(text=self._vw_preview)
            ctrl.add_widget(self.vw_value_sp)
        else:
            byte_default = path.get("byte")
            bit_default = path.get("bit")
            ctrl.add_widget(Label(
                text="byte", font_size=sp(11), color=C_MUTED,
                size_hint_x=None, width=dp(38),
            ))
            self.vw_byte_sp = Spinner(
                text=str(byte_default if byte_default is not None else 0),
                values=[str(i) for i in range(32)],
                font_size=sp(12), background_normal="",
                background_color=C_CARD, color=C_TEXT, size_hint_x=None,
                width=dp(56),
            )
            ctrl.add_widget(self.vw_byte_sp)
            ctrl.add_widget(Label(
                text="bit", font_size=sp(11), color=C_MUTED,
                size_hint_x=None, width=dp(30),
            ))
            self.vw_bit_sp = Spinner(
                text=str(bit_default if bit_default is not None else 0),
                values=[str(i) for i in range(8)],
                font_size=sp(12), background_normal="",
                background_color=C_CARD, color=C_TEXT, size_hint_x=None,
                width=dp(50),
            )
            ctrl.add_widget(self.vw_bit_sp)
            self.vw_state_sp = Spinner(
                text="ON", values=["ON", "OFF"],
                font_size=sp(12), background_normal="",
                background_color=C_CARD, color=C_TEXT, size_hint_x=None,
                width=dp(70),
            )
            ctrl.add_widget(self.vw_state_sp)
            for spn in (self.vw_byte_sp, self.vw_bit_sp, self.vw_state_sp):
                spn.bind(text=self._vw_preview)
        d.add_widget(ctrl)

        # action buttons: 1 stage -> (live diff preview) -> 3 deploy -> rollback
        btns = BoxLayout(size_hint_y=None, height=dp(42), spacing=dp(6))
        self.vw_stage_btn = self._btn(
            "1 · STAGE", lambda _w: self._vw_run("stage")
        )
        self.vw_deploy_btn = self._btn(
            "3 · DEPLOY", lambda _w: self._vw_run("deploy")
        )
        self.vw_deploy_btn.disabled = True
        self.vw_deploy_btn.color = C_MUTED
        self.vw_rollback_btn = self._btn(
            "ROLLBACK", lambda _w: self._vw_run("rollback")
        )
        self.vw_rollback_btn.disabled = True
        self.vw_rollback_btn.color = C_MUTED
        btns.add_widget(self.vw_stage_btn)
        btns.add_widget(self.vw_deploy_btn)
        btns.add_widget(self.vw_rollback_btn)
        d.add_widget(btns)
        d.add_widget(self.vw_result_lbl)

        d.height = dp(268)
        self.vw_status.text = (
            "1) STAGE reads + freezes the current record   "
            "2) adjust controls (diff updates live)   "
            "3) DEPLOY writes + verifies"
        )

    def _vw_save_did(self, *_a) -> None:
        if not self.vw_selected:
            return
        raw = (self.vw_did_ti.text or "").strip()
        try:
            did = int(raw, 0)
            if not 0 <= did <= 0xFFFF:
                raise ValueError
        except ValueError:
            self.vw_status.text = f"DID must be 0x0000-0xFFFF (got {raw!r})"
            self.vw_status.color = C_RED
            return
        self.vw_store.set_override(self.vw_selected, did)
        self.vw_status.color = C_ACCENT
        self.vw_status.text = (
            f"DID 0x{did:04X} saved for {self.vw_selected} "
            "(remembered for next time)"
        )

    def _vw_controls(self) -> dict:
        """Snapshot tune controls on the Kivy thread (widgets are not
        thread-safe)."""
        out: dict = {}
        if self.vw_value_sp is not None and self.vw_value_sp.parent:
            name = self.vw_value_sp.text
            out["value"] = int(self.vw_enum_values.get(name, 0))
        elif self.vw_byte_sp is not None and self.vw_byte_sp.parent:
            out["byte_idx"] = int(self.vw_byte_sp.text)
            out["bit"] = int(self.vw_bit_sp.text)
            out["on"] = self.vw_state_sp.text == "ON"
        return out

    def _vw_preview(self, *_a) -> None:
        """Live tune preview: pure local diff, no bus traffic."""
        if not self.vw_profile or self.vw_result_lbl is None:
            return
        try:
            params = self._vw_controls()
            original = self.vw_profile.original()
            if "value" in params:
                new = apply_enum_change(
                    original, self.vw_profile.encoding or {}, params["value"]
                )
            else:
                new = apply_bit_change(
                    original, params["byte_idx"], params["bit"], params["on"]
                )
            if new == original:
                self.vw_result_lbl.text = (
                    f"original {diff_hex(original, new)} - flip a control "
                    "to change something"
                )
                self.vw_result_lbl.color = C_MUTED
            else:
                self.vw_result_lbl.text = (
                    f"tune preview: {diff_hex(original, new)} "
                    "(not written yet)"
                )
                self.vw_result_lbl.color = C_AMBER
        except StageError as exc:
            self.vw_result_lbl.text = str(exc)
            self.vw_result_lbl.color = C_RED

    # -- workers -----------------------------------------------------------

    def _vw_manager(self, link: ElmUdsLink) -> StageManager:
        catalog, store, pairs = self.vw_catalog, self.vw_store, self.vw_pairs

        def factory(module_id: str) -> UdsClient:
            mod = catalog.module(module_id)
            req = pairs.get(module_id) or mod["can"][0]["req"]
            return UdsClient(
                lambda payload: link.exchange(payload, req),
                name=mod["name"],
            )

        return StageManager(catalog, store, factory)

    def _vw_adapter(self):
        session = self.session
        if session is None or not session.running:
            return None, "connect first (or press DEMO) before using the tune tab"
        adapter = session.adapter
        if not hasattr(adapter, "uds_raw_send"):
            return None, "this adapter cannot send UDS frames"
        return adapter, None

    def _vw_identify(self, *_a) -> None:
        if self.vw_busy:
            return
        adapter, err = self._vw_adapter()
        if err:
            self.vw_status.color = C_RED
            self.vw_status.text = err
            return
        mod = next(
            (m for m in self.vw_catalog.modules
             if m["name"] == self.vw_module_sp.text),
            None,
        )
        if mod is None:
            return
        self.vw_busy = True
        self.vw_status.color = C_AMBER
        self.vw_status.text = f"probing {mod['name']} ..."

        def worker() -> None:
            link = ElmUdsLink(adapter.uds_raw_send)
            link.begin()
            found = None
            try:
                for pair in mod["can"]:
                    client = UdsClient(
                        lambda p, r=pair["req"]: link.exchange(p, r),
                        name=mod["name"],
                    )
                    try:
                        client.session_control(0x03)
                        found = pair
                        break
                    except UdsError:
                        continue
            finally:
                link.end()

            def done() -> None:
                self.vw_busy = False
                if found:
                    self.vw_pairs[mod["id"]] = found["req"]
                    self.vw_module_lbl.text = (
                        f"{mod['name']} answered at {found['req']} / "
                        f"{found['resp']}"
                    )
                    self.vw_status.color = C_GREEN
                    self.vw_status.text = "module identified - pick a feature"
                else:
                    self.vw_module_lbl.text = (
                        f"{mod['name']}: no answer on "
                        f"{len(mod['can'])} CAN id(s)"
                    )
                    self.vw_status.color = C_RED
                    self.vw_status.text = (
                        "no response - ignition ON? wrong module? "
                        "(see guidance)"
                    )

            self.u(done)

        threading.Thread(target=worker, daemon=True).start()

    def _vw_run(self, action: str, *_a) -> None:
        if self.vw_busy:
            return
        if not self.vw_selected:
            return
        adapter, err = self._vw_adapter()
        if err:
            self.vw_status.color = C_RED
            self.vw_status.text = err
            return

        key = self.vw_selected
        feat = self.vw_catalog.feature(key)
        params = self._vw_controls() if action == "deploy" else {}
        did_raw = (self.vw_did_ti.text or "").strip()

        self.vw_busy = True
        self.vw_status.color = C_AMBER
        self.vw_status.text = f"{action}: {feat['title']} ..."

        def worker() -> None:
            msg, color = "", C_ACCENT
            profile = None
            try:
                link = ElmUdsLink(adapter.uds_raw_send)
                link.begin()
                try:
                    mgr = self._vw_manager(link)
                    # remember a user-corrected DID before anything else
                    if did_raw and action in ("stage", "read"):
                        try:
                            did_val = int(did_raw, 0)
                            if 0 <= did_val <= 0xFFFF:
                                self.vw_store.set_override(key, did_val)
                        except ValueError:
                            pass

                    if action == "stage":
                        profile = mgr.stage(key, 0)
                        msg = (f"staged - original record "
                               f"{profile.original_hex} frozen as backup")
                        color = C_GREEN
                    elif action == "tune":
                        profile = mgr.tune(key, confirm=True, **params)
                        msg = (f"tuned: {profile.original_hex} -> "
                               f"{profile.new_hex}")
                        color = C_AMBER
                    elif action == "deploy":
                        mgr.tune(key, confirm=True, **params)
                        res = mgr.deploy(key, confirm=True)
                        msg = (f"deployed + verified - backup "
                               f"{res.backup_hex} (rollback available)")
                        color = C_GREEN
                    elif action == "rollback":
                        res = mgr.rollback(key)
                        msg = f"rolled back to {res.written_hex} + verified"
                        color = C_GREEN
                    elif action == "read":
                        rec = mgr.read_record(key, 0)
                        msg = "record: " + rec.hex().upper()
                        color = C_TEXT
                    else:
                        msg = f"unknown action {action}"
                        color = C_RED
                finally:
                    link.end()
            except RiskViolation as exc:
                msg, color = str(exc), C_RED
            except (StageError, UdsError) as exc:
                msg, color = str(exc), C_RED
            except Exception as exc:  # noqa: BLE001
                msg, color = f"unexpected failure: {exc}", C_RED

            captured = (msg, color, profile)

            def done() -> None:
                self.vw_busy = False
                text, col, prof = captured
                self.vw_status.color = col
                self.vw_status.text = text
                if self.vw_result_lbl is not None:
                    self.vw_result_lbl.text = text
                    self.vw_result_lbl.color = col
                if action == "stage" and col == C_GREEN:
                    self.vw_profile = prof
                    self.vw_deploy_btn.disabled = False
                    self.vw_deploy_btn.color = C_TEXT
                    self.vw_rollback_btn.disabled = False
                    self.vw_rollback_btn.color = C_TEXT
                    self.vw_stage_btn.text = "1 · RE-STAGE"
                    self._vw_preview()
                if action == "deploy" and col == C_GREEN:
                    self.vw_rollback_btn.disabled = False
                    self.vw_rollback_btn.color = C_TEXT
                if action == "rollback" and col == C_GREEN:
                    self.vw_deploy_btn.disabled = True
                    self.vw_deploy_btn.color = C_MUTED
                    self.vw_profile = None
                    self.vw_stage_btn.text = "1 · STAGE"

            self.u(done)

        threading.Thread(target=worker, daemon=True).start()

    # -- tabs -------------------------------------------------------------

    def _show_tab(self, name: str) -> None:
        self._tab = name
        self.content.clear_widgets()
        if name == "dashboard":
            self.content.add_widget(self.dashboard_container)
        elif name == "faults":
            if not hasattr(self, "faults_container"):
                self._build_faults_tab()
            self._render_faults()
            self.content.add_widget(self.faults_container)
        elif name == "vw":
            if not hasattr(self, "vw_container"):
                self._build_vw_tab()
            self.content.add_widget(self.vw_container)
        else:
            self.content.add_widget(self.log_container)
            self._refresh_log_labels()
        for key, btn in self.tab_btns.items():
            active = key == name
            btn.background_color = C_CARD[:3] + (1,) if active else C_PANEL[:3] + (1,)
            btn.color = C_ACCENT if active else C_MUTED

    # -- connection -------------------------------------------------------

    def _on_connect_press(self, _w) -> None:
        if self.session and self.session.running:
            self._disconnect()
        else:
            self._connect()

    def _disconnect(self) -> None:
        session, self.session = self.session, None
        if session is None:
            return
        if session.logging_active:
            self._log_path = session.stop_logging()
            self.log_btn.text = "START LOGGING"
        threading.Thread(target=session.stop, daemon=True).start()
        self._state = SessionState.DISCONNECTED
        self._render_status()

    def _connect(self) -> None:
        if platform != "android":
            if self.args.port or self.args.mac:
                self._start_real_session(mac=self.args.mac, port=self.args.port)
            else:
                self.push(("error",
                           "desktop: pass --port /dev/rfcomm0 or --mac, or use DEMO"))
            return

        from permissions import ensure

        def after(granted: bool) -> None:
            if not granted:
                self.u(lambda: self.push(
                    ("error", "Bluetooth/location permissions are required")))
                return
            self.u(lambda: self._start_real_session(
                mac=self.args.mac, port=None))

        # permission callback may arrive off the main thread
        ensure(lambda granted: self.u(lambda: after(granted)))

    def _start_real_session(self, mac=None, port=None) -> None:
        self.connect_btn.disabled = True
        self.connect_btn.text = "..."
        self.push(("status", "looking for the ELM327 ..."))

        def worker() -> None:
            try:
                if port:
                    chosen = None  # desktop serial mode (e.g. --port /dev/rfcomm0)
                else:
                    chosen = mac or self._auto_pick_device(mac)
                    if chosen is None:
                        return  # picker shown; it will re-enter with a MAC
                from obd_adapter import PythonOBDAdapter

                adapter = PythonOBDAdapter(
                    mac=chosen, port=port,
                    on_status=lambda s: self.push(("status", s)),
                )
                session = OBDSession(
                    adapter,
                    self.defs,
                    on_state=lambda st: self.push(("state", st.value)),
                    on_reading=lambda r, m: self.push(("reading", (r, m))),
                    on_dtcs=lambda d: self.push(("dtcs", d)),
                    on_error=lambda e: self.push(("error", e)),
                )
                self.session = session
                session.start()
            except Exception as exc:  # noqa: BLE001 - surface everything
                logger.exception("connect failed")
                self.push(("error", str(exc)))
            finally:
                self.u(self._reset_connect_btn)

        threading.Thread(target=worker, daemon=True).start()

    def _reset_connect_btn(self) -> None:
        self.connect_btn.disabled = False
        running = bool(self.session and self.session.running)
        self.connect_btn.text = "DISCONNECT" if running else "CONNECT"
        self.connect_btn.background_color = (
            C_RED[:3] + (1,) if running else C_ACCENT[:3] + (1,)
        )

    def _auto_pick_device(self, mac):
        """Return an ELM327 MAC, or None after showing the picker."""
        from bt_bridge import (
            BridgeError,
            find_elm_candidate,
            list_paired_devices,
            scan_devices,
        )

        if mac:
            return mac

        candidate = find_elm_candidate()
        if candidate:
            self.push(("status", f"auto-detected {candidate[0]} ({candidate[1]})"))
            return candidate[1]

        paired = list_paired_devices()
        if not paired:
            raise BridgeError(
                "No paired Bluetooth devices. Pair the ELM327 in Android "
                "settings first (PIN is usually 1234 or 0000), then retry."
            )
        if len(paired) == 1:
            return paired[0][1]

        # several paired devices: quick scan for a name hint
        try:
            found = scan_devices(duration=6.0)
        except BridgeError as exc:
            self.push(("error", str(exc)))
            found = []
        hint = find_elm_candidate(found)
        if hint:
            self.push(("status", f"auto-detected {hint[0]} ({hint[1]})"))
            return hint[1]
        if len(found) == 1:
            return found[0][1]

        pool = found or paired
        self.u(lambda: self._show_device_picker(pool))
        return None

    def _show_device_picker(self, devices) -> None:
        self.connect_btn.disabled = False
        self.connect_btn.text = "CONNECT"

        content = BoxLayout(orientation="vertical", padding=dp(10), spacing=dp(6))
        scroll = ScrollView(size_hint=(1, 1))
        lst = BoxLayout(orientation="vertical", size_hint_y=None, spacing=dp(4))
        lst.bind(minimum_height=lst.setter("height"))
        for name, addr in devices:
            b = Button(
                text=f"{name}\n{addr}", font_size=sp(13),
                background_normal="", background_color=C_CARD,
                color=C_TEXT, size_hint_y=None, height=dp(52),
            )
            b.bind(on_press=lambda _w, a=addr, n=name: self._pick_device(n, a))
            lst.add_widget(b)
        scroll.add_widget(lst)
        content.add_widget(scroll)

        scan_btn = self._btn("SCAN AGAIN (8 s)", lambda _w: self._rescan_picker(content))
        scan_btn.size_hint_y = None
        scan_btn.height = dp(42)
        content.add_widget(scan_btn)

        popup = Popup(
            title="Select ELM327 adapter", title_color=C_TEXT,
            background_color=C_PANEL, separator_color=C_ACCENT,
            content=content, size_hint=(0.9, 0.7),
        )
        self._picker_popup = popup
        popup.open()

    def _pick_device(self, name: str, addr: str) -> None:
        if self._picker_popup:
            self._picker_popup.dismiss()
            self._picker_popup = None
        self.push(("status", f"connecting to {name} ..."))
        self._start_real_session(mac=addr)

    def _rescan_picker(self, content) -> None:
        def worker():
            from bt_bridge import scan_devices

            try:
                found = scan_devices(duration=8.0)
            except Exception as exc:  # noqa: BLE001
                self.push(("error", f"scan failed: {exc}"))
                return
            self.u(lambda: self._refresh_picker(found))

        threading.Thread(target=worker, daemon=True).start()

    def _refresh_picker(self, devices) -> None:
        popup = self._picker_popup
        if not popup:
            return
        # simplest robust approach: rebuild the popup
        popup.dismiss()
        self._show_device_picker(devices or [("no devices found - is the adapter powered?", "?")])

    # -- demo -------------------------------------------------------------

    def _toggle_demo(self, _w) -> None:
        if self.session and isinstance(self.session.adapter, SimulatedAdapter):
            self._disconnect()
        else:
            if self.session:
                self._disconnect()
            self._start_demo()

    def _start_demo(self) -> None:
        adapter = SimulatedAdapter()
        session = OBDSession(
            adapter,
            self.defs,
            on_state=lambda st: self.push(("state", st.value)),
            on_reading=lambda r, m: self.push(("reading", (r, m))),
            on_dtcs=lambda d: self.push(("dtcs", d)),
            on_error=lambda e: self.push(("error", e)),
        )
        self.session = session
        session.start()
        self.push(("status", "DEMO data - simulated 1.5 TDI, no car attached"))
        self._reset_connect_btn()

    # -- session events ---------------------------------------------------

    def _on_state(self, state: SessionState) -> None:
        self._state = state
        if state == SessionState.CONNECTED:
            self._last_error = ""
        self._render_status()
        self._reset_connect_btn()

    def _on_reading(self, reading: dict, meta: dict) -> None:
        self._last_rx = time.monotonic()
        for key, card in self.cards.items():
            if key in reading:
                card.set_value(reading[key])
        if "mil" in reading or "dtc_count" in reading:
            self._status = {
                "mil": reading.get("mil", self._status.get("mil")),
                "dtc_count": reading.get("dtc_count", self._status.get("dtc_count")),
            }
        if self.session and self.session.logging_active:
            self._log_path = self.session.log_path
            if self._tab == "log":
                self._refresh_log_labels()
        if self._tab == "faults":
            self.mil_lbl.text = (
                f"● MIL {'ON' if self._status.get('mil') else 'OFF'}  ·  "
                f"{len(self._dtcs.get('stored', []))} stored  ·  "
                f"{len(self._dtcs.get('pending', []))} pending"
            )
            self.mil_lbl.color = C_RED if self._status.get("mil") else C_GREEN

    def _render_status(self) -> None:
        color = STATE_COLORS.get(self._state, C_MUTED)
        if self._last_error:
            text, color = f"⚠ {self._last_error}", C_RED
        elif self._status_msg and self._state != SessionState.CONNECTED:
            text, color = self._status_msg, color
        else:
            text = {
                SessionState.DISCONNECTED: "disconnected",
                SessionState.CONNECTING: "connecting ...",
                SessionState.CONNECTED: "connected · polling every "
                                       f"{self.defs.poll_interval_ms // 1000} s",
                SessionState.RECONNECTING: "reconnecting ...",
            }[self._state]
        self.status_dot.color = color
        self.status_lbl.text = text
        self.status_lbl.color = color

    def _tick(self, _dt) -> None:
        if self._state == SessionState.CONNECTED and self._last_rx:
            age = time.monotonic() - self._last_rx
            self.age_lbl.text = f"updated {int(age)}s ago"
            self.age_lbl.color = C_MUTED
        elif self._state == SessionState.CONNECTED:
            self.age_lbl.text = "waiting for data ..."
        else:
            self.age_lbl.text = ""

    # -- teardown ---------------------------------------------------------

    def on_stop(self) -> None:
        session, self.session = self.session, None
        if session is None:
            return
        try:
            if session.logging_active:
                session.stop_logging()
        finally:
            session.stop(timeout=3.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="VW Polo 1.5 TDI OBD2 scanner")
    parser.add_argument("--demo", action="store_true",
                        help="start immediately with simulated data")
    parser.add_argument("--port", help="serial port (desktop), e.g. /dev/rfcomm0")
    parser.add_argument("--mac", help="ELM327 Bluetooth MAC (skip auto-detect)")
    args = parser.parse_args()
    ObdScannerApp(args).run()


if __name__ == "__main__":
    main()
