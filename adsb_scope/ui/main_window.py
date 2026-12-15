"""Main window: split scope + data panel, with coverage on a second view."""
from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (QMainWindow, QWidget, QHBoxLayout, QVBoxLayout,
                               QSplitter, QPushButton, QStackedWidget, QLabel)

from .scope_view import ScopeView
from .alert_scope_view import AlertScopeView
from .alert_panel import AlertPanel
from .detail_panel import DetailPanel
from .coverage_view import CoverageView
from .settings_view import SettingsView

# The 3D tab pulls in pyqtgraph/PyOpenGL/numpy. On a Pi without them the
# app must still start, so the import itself is guarded.
try:
    from .scope3d_view import Scope3DView
    SCOPE3D_IMPORT_ERR = None
except Exception as _exc:
    Scope3DView, SCOPE3D_IMPORT_ERR = None, str(_exc)

NEON = "#00ff88"
DARK = f"""
QMainWindow, QWidget {{ background-color: #060a08; }}
QStatusBar {{ color: {NEON}; font-size: 12px; }}
"""
NAV_CSS = f"""
QPushButton {{
    background-color: #0d1a12;
    color: {NEON};
    border: 1px solid #1d5c3a;
    font-weight: bold;
    letter-spacing: 2px;
    font-size: 14px;
    padding: 0 22px;
}}
QPushButton:checked {{ background-color: #1d5c3a; color: #ffffff; }}
QPushButton:pressed {{ background-color: #2a7a4f; color: #ffffff; }}
"""


class MainWindow(QMainWindow):
    def __init__(self, store, client, tracker, cfg, gps=None):
        super().__init__()
        self.store = store
        self.client = client
        self.tracker = tracker
        self.gps = gps
        self.calibrator = None
        self.setWindowTitle("AirAware")
        self.resize(1024, 600)
        self.setStyleSheet(DARK)

        # alert panel owns the AlertMonitor and its 1 Hz timer
        self.alert_panel = AlertPanel(store)
        self.monitor = self.alert_panel.monitor

        self.scope = AlertScopeView(store, cfg.max_range_nm, self.monitor,
                                    cfg.render_fps)
        self.scope.set_map_enabled(getattr(cfg, "map_enabled", True))
        self.panel = DetailPanel(store)

        # scope click -> panel detail; panel row click -> scope highlight
        self.scope.aircraft_clicked.connect(self._on_scope_click)
        self.scope.range_changed.connect(self.panel.set_range_filter)
        self.panel.set_range_filter(self.scope.max_range_nm)
        self.panel.aircraft_selected.connect(self.scope.set_selected)
        self.panel.selection_cleared.connect(lambda: self.scope.set_selected(None))

        split = QSplitter(Qt.Horizontal)
        split.addWidget(self.scope)
        split.addWidget(self.panel)
        split.setStretchFactor(0, 3)     # scope gets ~60% of 1024px
        split.setStretchFactor(1, 2)
        split.setSizes([600, 424])

        radar_page = QWidget()
        radar_layout = QVBoxLayout(radar_page)
        radar_layout.setContentsMargins(0, 0, 0, 0)
        radar_layout.addWidget(self.alert_panel)
        radar_layout.addWidget(split, stretch=1)

        self.pages = QStackedWidget()
        self.pages.addWidget(radar_page)                 # 0
        self.pages.addWidget(CoverageView(tracker))      # 1
        if Scope3DView is not None:
            self.pages.addWidget(Scope3DView(store, self.monitor))   # 2
        else:
            missing = QLabel(
                f"3D view unavailable: {SCOPE3D_IMPORT_ERR}\n"
                "pip install pyqtgraph PyOpenGL numpy")
            missing.setAlignment(Qt.AlignCenter)
            missing.setStyleSheet("color:#00ff88; font-size:14px;")
            self.pages.addWidget(missing)                            # 2
        self.settings_view = SettingsView(self.monitor)
        self.pages.addWidget(self.settings_view)                     # 3

        # bottom bar: view switch, touch-sized
        bar = QHBoxLayout()
        self.radar_btn = QPushButton("RADAR")
        self.cov_btn = QPushButton("COVERAGE")
        self.three_d_btn = QPushButton("3D")
        self.settings_btn = QPushButton("SETUP")
        self.nav_buttons = (self.radar_btn, self.cov_btn,
                            self.three_d_btn, self.settings_btn)
        for btn in self.nav_buttons:
            btn.setMinimumHeight(42)
            btn.setCheckable(True)
            btn.setStyleSheet(NAV_CSS)
            bar.addWidget(btn)
        self.radar_btn.setChecked(True)
        for i, btn in enumerate(self.nav_buttons):
            btn.clicked.connect(lambda _=False, idx=i: self._show_page(idx))
        bar.addStretch()

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.pages, stretch=1)
        layout.addLayout(bar)
        self.setCentralWidget(central)

        self._status_timer = QTimer(self)
        self._status_timer.timeout.connect(self._update_status)
        self._status_timer.start(1000)
        self._save_timer = QTimer(self)
        self._save_timer.timeout.connect(self.tracker.save)
        self._save_timer.start(30_000)
        self._feed_timer = QTimer(self)
        self._feed_timer.timeout.connect(self._feed_coverage)
        self._feed_timer.start(1000)

    # ---- auto-calibration callbacks (called from worker threads' owners) ----

    def on_altimeter_estimate(self, inhg: float, sample_count: int):
        """A derived altimeter setting from observed traffic."""
        s = self.monitor.settings
        if s.auto_altimeter:
            s.altimeter_inhg = inhg
        self.settings_view.note_auto_altimeter(inhg, sample_count)

    def on_site_elevation(self, elev_ft: float):
        """Site elevation from a 3D GPS fix."""
        s = self.monitor.settings
        if s.auto_site_elev:
            s.site_elev_ft = round(elev_ft)
        self.settings_view.note_auto_elevation(elev_ft)

    def _show_page(self, index: int):
        self.pages.setCurrentIndex(index)
        for i, btn in enumerate(self.nav_buttons):
            btn.setChecked(i == index)

    def _on_scope_click(self, hex_id: str):
        self.scope.set_selected(hex_id)
        self.panel.select(hex_id)

    def _feed_coverage(self):
        for ac in self.store.snapshot():
            if ac.has_position and ac.dist_nm is not None:
                self.tracker.record(ac.bearing, ac.dist_nm)

    def _update_status(self):
        state = "connected" if self.client.connected else "reconnecting…"
        gps_state = ""
        if self.gps is not None:
            gps_state = "   GPS: fix" if self.gps.has_fix else "   GPS: searching…"
        self.statusBar().showMessage(
            f"{self.client.host}:{self.client.port}  [{state}]   "
            f"aircraft: {len(self.store.snapshot())}   "
            f"messages: {self.store.message_count:,}"
            f"{gps_state}   "
            f"pos: {self.store.home_lat:.3f}, {self.store.home_lon:.3f}   "
            f"alerts: {self.monitor.max_level().name}")

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Plus, Qt.Key_Equal):
            self.scope.zoom_in()
        elif event.key() == Qt.Key_Minus:
            self.scope.zoom_out()
        elif event.key() == Qt.Key_M:
            self.scope.toggle_map()
        elif event.key() == Qt.Key_F11:
            self.showNormal() if self.isFullScreen() else self.showFullScreen()
        elif event.key() == Qt.Key_Escape:
            if self.panel.selected_hex is not None:
                self.panel.show_list()      # Esc backs out of detail first
            elif self.isFullScreen():
                self.showNormal()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event):
        self.tracker.save()
        self.client.stop()
        if self.gps is not None:
            self.gps.stop()
        super().closeEvent(event)
