"""Right-hand data panel: live traffic list, or detail on one aircraft.

Two stacked pages. The list is always the default; tapping an aircraft
(here or on the scope) swaps to detail, and Back returns.
"""
import time

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel,
                               QPushButton, QStackedWidget, QTableWidget,
                               QTableWidgetItem, QHeaderView, QGridLayout)

NEON = "#00ff88"
HEADER_CSS = f"color:{NEON}; font-weight:bold; letter-spacing:2px; font-size:14px;"
VALUE_CSS = "color:#ffffff; font-size:17px; font-weight:bold;"
KEY_CSS = f"color:{NEON}; font-size:11px; letter-spacing:1px;"

# Qt's default table palette is dark-on-dark here; set it explicitly.
TABLE_CSS = f"""
QTableWidget {{
    background-color: #060a08;
    color: #ffffff;
    font-size: 15px;
    gridline-color: #14301f;
    selection-background-color: #1d5c3a;
    selection-color: #ffffff;
    border: none;
}}
QHeaderView::section {{
    background-color: #0d1a12;
    color: {NEON};
    font-weight: bold;
    letter-spacing: 1px;
    padding: 6px;
    border: none;
    border-bottom: 1px solid #14301f;
}}
"""

BUTTON_CSS = f"""
QPushButton {{
    background-color: #0d1a12;
    color: {NEON};
    border: 1px solid #1d5c3a;
    border-radius: 4px;
    font-weight: bold;
    letter-spacing: 1px;
    font-size: 14px;
}}
QPushButton:pressed {{ background-color: #1d5c3a; color: #ffffff; }}
"""


class DetailPanel(QWidget):
    """Emits hex ids when the user picks an aircraft from the list."""

    aircraft_selected = Signal(str)
    selection_cleared = Signal()

    def __init__(self, store, parent=None):
        super().__init__(parent)
        self.store = store
        self.selected_hex: str | None = None
        self.range_filter_nm: float | None = None   # set by the scope's zoom

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_list_page())
        self.stack.addWidget(self._build_detail_page())
        root.addWidget(self.stack)

        timer = QTimer(self)
        timer.timeout.connect(self.refresh)
        timer.start(1000)

    # ---------- pages ----------

    def _build_list_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)

        self.list_header = QLabel("TRAFFIC")
        self.list_header.setStyleSheet(HEADER_CSS)
        lay.addWidget(self.list_header)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Callsign", "Alt", "Dist", "Brg"])
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(30)  # touch-friendly rows
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setStyleSheet(TABLE_CSS)
        self.table.cellClicked.connect(self._on_row_clicked)
        lay.addWidget(self.table)
        return page

    def _build_detail_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)

        top = QHBoxLayout()
        self.back_btn = QPushButton("‹  Back")
        self.back_btn.setMinimumHeight(38)          # touch target
        self.back_btn.setStyleSheet(BUTTON_CSS)
        self.back_btn.clicked.connect(self.show_list)
        top.addWidget(self.back_btn)
        top.addStretch()
        lay.addLayout(top)

        self.detail_call = QLabel("—")
        self.detail_call.setStyleSheet(
            "color:#ffbe3c; font-size:28px; font-weight:bold; letter-spacing:1px;")
        lay.addWidget(self.detail_call)

        self.detail_hex = QLabel("")
        self.detail_hex.setStyleSheet("color:#ffffff; font-size:12px;")
        lay.addWidget(self.detail_hex)

        grid = QGridLayout()
        grid.setVerticalSpacing(8)
        self.fields: dict[str, QLabel] = {}
        labels = [
            ("Altitude", "alt"), ("Vertical", "vert"),
            ("Ground speed", "gs"), ("Track", "track"),
            ("Distance", "dist"), ("Bearing", "brg"),
            ("Latitude", "lat"), ("Longitude", "lon"),
            ("Last seen", "age"), ("Squawk", "sqk"),
        ]
        for i, (title, key) in enumerate(labels):
            if not key:
                continue
            row, col = divmod(i, 2)
            box = QVBoxLayout()
            # no layout margins: on the 600 px panel the default 11 px a side
            # squeezed the values until Qt clipped the tops off the digits
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(1)
            k = QLabel(title.upper())
            k.setStyleSheet(KEY_CSS)
            v = QLabel("—")
            v.setStyleSheet(VALUE_CSS)
            v.setMinimumHeight(26)     # 17 px bold digits need ~24 px
            k.setMinimumHeight(15)
            box.addWidget(k)
            box.addWidget(v)
            holder = QWidget()
            holder.setLayout(box)
            grid.addWidget(holder, row, col)
            self.fields[key] = v
        lay.addLayout(grid)
        lay.addStretch()
        return page

    # ---------- behaviour ----------

    def _on_row_clicked(self, row, _col):
        item = self.table.item(row, 0)
        if item is None:
            return
        hex_id = item.data(Qt.UserRole)
        if hex_id:
            self.select(hex_id)
            self.aircraft_selected.emit(hex_id)

    def select(self, hex_id: str):
        self.selected_hex = hex_id
        self.stack.setCurrentIndex(1)
        self.refresh()

    def show_list(self):
        self.selected_hex = None
        self.stack.setCurrentIndex(0)
        self.selection_cleared.emit()
        self.refresh()

    @staticmethod
    def _fmt(value, spec="{}", suffix=""):
        return f"{spec.format(value)}{suffix}" if value is not None else "—"

    def set_range_filter(self, nm: float):
        """Only list aircraft inside the scope's current range."""
        self.range_filter_nm = nm
        self.refresh()

    def _in_range(self, ac) -> bool:
        if self.range_filter_nm is None:
            return True
        return ac.dist_nm is not None and ac.dist_nm <= self.range_filter_nm

    def refresh(self):
        aircraft = [a for a in self.store.snapshot() if self._in_range(a)]
        if self.selected_hex is not None:
            self._refresh_detail(aircraft)
        else:
            self._refresh_list(aircraft)

    def _refresh_list(self, aircraft):
        if self.range_filter_nm is not None:
            self.list_header.setText(
                f"TRAFFIC   ({len(aircraft)})   \u2264 {self.range_filter_nm:.0f} NM")
        else:
            self.list_header.setText(f"TRAFFIC   ({len(aircraft)})")
        self.table.setRowCount(len(aircraft))
        for row, ac in enumerate(aircraft):
            cells = [
                ac.callsign or ac.hex_id.upper(),
                self._fmt(ac.altitude_ft, "{:,}"),
                self._fmt(ac.dist_nm, "{:.1f}"),
                self._fmt(ac.bearing, "{:.0f}"),
            ]
            for col, text in enumerate(cells):
                item = QTableWidgetItem(str(text))
                if col == 0:
                    item.setData(Qt.UserRole, ac.hex_id)
                else:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(row, col, item)

    def _refresh_detail(self, aircraft):
        # search the unfiltered set: a selected aircraft stays visible even
        # if it drifts outside the current range
        ac = next((a for a in self.store.snapshot()
                   if a.hex_id == self.selected_hex), None)
        if ac is None:
            self.detail_call.setText("LOST")
            self.detail_hex.setText(f"{self.selected_hex.upper()}  no longer tracked")
            for v in self.fields.values():
                v.setText("—")
            return
        self.detail_call.setText(ac.callsign or "(no callsign)")
        self.detail_hex.setText(f"ICAO {ac.hex_id.upper()}")
        vert = ac.vert_rate_fpm
        self.fields["alt"].setText(self._fmt(ac.altitude_ft, "{:,}", " ft"))
        self.fields["vert"].setText(self._fmt(vert, "{:+,}", " fpm") if vert else
                                    ("level" if vert == 0 else "—"))
        self.fields["sqk"].setText(ac.squawk or "—")
        self.fields["gs"].setText(self._fmt(ac.ground_speed_kt, "{}", " kt"))
        self.fields["track"].setText(self._fmt(ac.track_deg, "{:.0f}", "°"))
        self.fields["dist"].setText(self._fmt(ac.dist_nm, "{:.1f}", " nm"))
        self.fields["brg"].setText(self._fmt(ac.bearing, "{:.0f}", "°"))
        self.fields["lat"].setText(self._fmt(ac.lat, "{:.4f}"))
        self.fields["lon"].setText(self._fmt(ac.lon, "{:.4f}"))
        self.fields["age"].setText(f"{time.time() - ac.last_seen:.0f} s ago")
