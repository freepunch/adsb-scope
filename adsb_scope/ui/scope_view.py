"""Radar scope: range rings, sweep, aircraft glyphs, click selection."""
import math

from PySide6.QtCore import Qt, QPointF, QTimer, Signal
from PySide6.QtGui import (QPainter, QPen, QColor, QFont, QPolygonF,
                           QPainterPath, QPixmap)
from PySide6.QtWidgets import QWidget, QPushButton

from ..hittest import polar_to_xy, hit_test
from ..videomap import VideoMap, airport_visibility, runway_detail, centerline

BG = QColor(6, 10, 8)
RING = QColor(0, 80, 0)
RING_TEXT = QColor(0, 235, 120)      # neon green, readable on black
SWEEP = QColor(0, 210, 0)
TEXT = QColor(255, 255, 255)         # aircraft labels: white
SELECTED = QColor(255, 190, 60)

# video map: deliberately dim, it sits under everything else
MAP_PENS = {
    "coast":  (QColor(40, 95, 120), 1.2, Qt.SolidLine),
    "lake":   (QColor(35, 80, 105), 1.0, Qt.SolidLine),
    "border": (QColor(110, 100, 60), 1.2, Qt.DashLine),
    "state":  (QColor(70, 80, 70), 1.0, Qt.DashLine),
}
MAP_RUNWAY = QColor(165, 165, 165)
MAP_CENTERLINE = QColor(120, 120, 120)
MAP_RWY_NUM = QColor(170, 170, 170)
MAP_AIRPORT = QColor(95, 125, 110)
MAP_LABEL = QColor(120, 150, 135)

# selectable scope ranges in nm, nearest first
RANGE_STEPS = [5, 10, 25, 50, 100, 200, 400]

ZOOM_BTN_CSS = """
QPushButton {
    background-color: rgba(13, 26, 18, 220);
    color: #00ff88;
    border: 1px solid #1d5c3a;
    border-radius: 4px;
    font-size: 22px;
    font-weight: bold;
}
QPushButton:pressed { background-color: #1d5c3a; color: #ffffff; }
QPushButton:checked { background-color: #1d5c3a; color: #ffffff; }
"""

# altitude bands -> colour (ft, colour); warm = low, cool = high
ALT_BANDS = [
    (5000,   QColor(255, 110, 90)),
    (12000,  QColor(255, 180, 70)),
    (22000,  QColor(120, 230, 140)),
    (32000,  QColor(90, 200, 255)),
    (99000,  QColor(160, 150, 255)),
]


def altitude_color(alt_ft) -> QColor:
    if not alt_ft:
        return QColor(160, 160, 160)
    for ceiling, colour in ALT_BANDS:
        if alt_ft < ceiling:
            return colour
    return ALT_BANDS[-1][1]


class ScopeView(QWidget):
    """Emits the hex id of a tapped aircraft."""

    aircraft_clicked = Signal(str)
    range_changed = Signal(float)

    def __init__(self, store, max_range_nm: float, render_fps: int = 25, parent=None):
        super().__init__(parent)
        self.store = store
        # snap the configured range onto the nearest selectable step
        self._range_idx = min(
            range(len(RANGE_STEPS)),
            key=lambda i: abs(RANGE_STEPS[i] - max_range_nm))
        self.max_range_nm = float(RANGE_STEPS[self._range_idx])
        self.sweep_angle = 0.0
        self.selected_hex: str | None = None
        self._positions: dict[str, tuple[float, float]] = {}

        # touch-sized zoom controls, bottom-left of the scope
        self.zoom_in_btn = QPushButton("+", self)
        self.zoom_out_btn = QPushButton("\u2212", self)
        for b in (self.zoom_in_btn, self.zoom_out_btn):
            b.setFixedSize(46, 46)
            b.setStyleSheet(ZOOM_BTN_CSS)
            b.setFocusPolicy(Qt.NoFocus)
        self.zoom_in_btn.clicked.connect(self.zoom_in)
        self.zoom_out_btn.clicked.connect(self.zoom_out)

        # video map underlay, toggled from the screen
        self.videomap = VideoMap()
        self.map_enabled = True
        self._map_cache = None          # (key, QPixmap)
        self.map_btn = QPushButton("MAP", self)
        self.map_btn.setCheckable(True)
        self.map_btn.setChecked(True)
        self.map_btn.setFixedSize(64, 46)
        self.map_btn.setStyleSheet(ZOOM_BTN_CSS.replace("font-size: 22px", "font-size: 15px"))
        self.map_btn.setFocusPolicy(Qt.NoFocus)
        self.map_btn.toggled.connect(self.set_map_enabled)

        fps = max(5, min(render_fps, 60))
        self._step = 60.0 / fps          # constant 60 deg/sec regardless of fps
        timer = QTimer(self)
        timer.timeout.connect(self._tick)
        timer.start(int(1000 / fps))

    # ---------- zoom ----------

    def _apply_range(self, idx: int):
        idx = max(0, min(idx, len(RANGE_STEPS) - 1))
        if idx == self._range_idx:
            return
        self._range_idx = idx
        self.max_range_nm = float(RANGE_STEPS[idx])
        self.zoom_in_btn.setEnabled(idx > 0)
        self.zoom_out_btn.setEnabled(idx < len(RANGE_STEPS) - 1)
        self.range_changed.emit(self.max_range_nm)
        self.update()

    def zoom_in(self):
        """Tighter range (fewer nm across the scope)."""
        self._apply_range(self._range_idx - 1)

    def zoom_out(self):
        self._apply_range(self._range_idx + 1)

    def wheelEvent(self, event):
        if event.angleDelta().y() > 0:
            self.zoom_in()
        else:
            self.zoom_out()

    def resizeEvent(self, event):
        margin = 10
        y = self.height() - 46 - margin
        self.zoom_in_btn.move(margin, y - 46 - 6)
        self.zoom_out_btn.move(margin, y)
        self.map_btn.move(self.width() - 64 - margin, y)
        super().resizeEvent(event)

    # ---------- video map ----------

    def set_map_enabled(self, on: bool):
        self.map_enabled = bool(on)
        if self.map_btn.isChecked() != self.map_enabled:
            self.map_btn.setChecked(self.map_enabled)
        self.update()

    def toggle_map(self):
        self.set_map_enabled(not self.map_enabled)

    def _map_pixmap(self, cx, cy, radius):
        """The map only changes with size, range or home, so render it once
        into a pixmap and blit that every frame. Keeps the Pi 3 at frame rate."""
        local = self.videomap.current()
        if local is None:
            return None
        dpr = self.devicePixelRatioF()
        key = (self.width(), self.height(), self.max_range_nm, id(local), dpr)
        if self._map_cache and self._map_cache[0] == key:
            return self._map_cache[1]

        pm = QPixmap(int(self.width() * dpr), int(self.height() * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        clip = QPainterPath()
        clip.addEllipse(QPointF(cx, cy), radius, radius)
        p.setClipPath(clip)

        rng = self.max_range_nm
        k = radius / rng
        reach = rng * 1.5          # skip geometry well outside the scope

        def pt(e, n):
            return QPointF(cx + e * k, cy - n * k)

        for layer in ("lake", "state", "border", "coast"):
            colour, width, style = MAP_PENS[layer]
            p.setPen(QPen(colour, width, style))
            for run in local.lines.get(layer, ()):
                es = [e for e, _ in run]
                ns = [n for _, n in run]
                if min(es) > reach or max(es) < -reach or min(ns) > reach or max(ns) < -reach:
                    continue
                path = QPainterPath(pt(*run[0]))
                for e, n in run[1:]:
                    path.lineTo(pt(e, n))
                p.drawPath(path)

        min_draw, min_label, runways = airport_visibility(rng)
        cl_min_ft, minor_ticks, show_nums = runway_detail(rng)
        near = [rw for rw in local.runways
                if abs(rw.le[0]) <= reach + 10 and abs(rw.le[1]) <= reach + 10]

        if runways and cl_min_ft is not None:
            # STARS-style extended centerlines: dashed, a tick every nm,
            # and a longer cross tick at 5 nm where a final approach fix sits
            dash = QPen(MAP_CENTERLINE, 1, Qt.CustomDashLine)
            dash.setDashPattern([6, 5])
            tick_pen = QPen(MAP_CENTERLINE, 1)
            for rw in near:
                if not rw.has_centerline or rw.length_ft < cl_min_ft:
                    continue
                for thr, far in ((rw.le, rw.he), (rw.he, rw.le)):
                    end, ticks = centerline(thr, far)
                    p.setPen(dash)
                    p.drawLine(pt(*thr), pt(*end))
                    p.setPen(tick_pen)
                    for (tx, ty), (ux, uy), faf in ticks:
                        if not (faf or minor_ticks):
                            continue
                        half = 7 if faf else 3      # pixels, so ticks stay legible
                        c = pt(tx, ty)
                        p.drawLine(QPointF(c.x() - ux * half, c.y() + uy * half),
                                   QPointF(c.x() + ux * half, c.y() - uy * half))

        if runways:
            p.setPen(QPen(MAP_RUNWAY, 3 if rng <= 5 else 2.5 if rng <= 10 else 1.5,
                          Qt.SolidLine, Qt.FlatCap))
            for rw in near:
                p.drawLine(pt(*rw.le), pt(*rw.he))

        if runways and show_nums:
            # runway number just beyond its own threshold, like a chart
            nfont = QFont()
            nfont.setPointSize(8)
            nfont.setBold(True)
            p.setFont(nfont)
            p.setPen(MAP_RWY_NUM)
            fm = p.fontMetrics()
            for rw in near:
                if not rw.paved or rw.length_ft < 1500:
                    continue
                for ident, thr, far in ((rw.le_ident, rw.le, rw.he),
                                        (rw.he_ident, rw.he, rw.le)):
                    if not ident or ident.startswith("H"):
                        continue
                    a, b = pt(*thr), pt(*far)
                    dx, dy = a.x() - b.x(), a.y() - b.y()
                    d = math.hypot(dx, dy) or 1.0
                    w = fm.horizontalAdvance(ident)
                    off = 9 + w / 2
                    c = QPointF(a.x() + dx / d * off, a.y() + dy / d * off)
                    p.drawText(QPointF(c.x() - w / 2, c.y() + fm.ascent() / 2 - 1), ident)

        font = QFont()
        font.setPointSize(7)
        p.setFont(font)
        placed = []
        for ident, e, n, cls in local.airports:
            if cls < min_draw or abs(e) > rng * 1.05 or abs(n) > rng * 1.05:
                continue
            q = pt(e, n)
            p.setPen(QPen(MAP_AIRPORT, 1))
            p.setBrush(Qt.NoBrush)
            r = 3.0 if cls >= 2 else 2.0
            p.drawEllipse(q, r, r)
            # labels near the rim get cut by the circular clip; leave them off,
            # and skip OurAirports' placeholder idents like "US-6460"
            if (cls >= min_label and len(placed) < 60 and "-" not in ident
                    and math.hypot(e, n) < rng * 0.85):
                # crude declutter: skip a label that would sit on another
                if all(abs(q.x() - x) > 34 or abs(q.y() - y) > 12 for x, y in placed):
                    placed.append((q.x(), q.y()))
                    p.setPen(MAP_LABEL)
                    p.drawText(QPointF(q.x() + 5, q.y() + 11), ident)
        p.end()
        self._map_cache = (key, pm)
        return pm

    def set_selected(self, hex_id: str | None):
        self.selected_hex = hex_id
        self.update()

    def _tick(self):
        self.sweep_angle = (self.sweep_angle + self._step) % 360
        self.update()

    def mousePressEvent(self, event):
        pos = event.position()
        hit = hit_test(pos.x(), pos.y(), self._positions)
        if hit:
            self.aircraft_clicked.emit(hit)

    def _draw_aircraft(self, p: QPainter, x: float, y: float,
                       track: float | None, colour: QColor, selected: bool):
        """A small plane glyph pointing along its track (north up = 0 deg)."""
        p.save()
        p.translate(x, y)
        p.rotate(track if track is not None else 0.0)
        body = QPolygonF([
            QPointF(0, -9),      # nose
            QPointF(2.2, -2),
            QPointF(9, 3),       # right wingtip
            QPointF(9, 5),
            QPointF(2.2, 2.5),
            QPointF(2.0, 7),
            QPointF(4.5, 9),     # right tailplane
            QPointF(4.5, 10.5),
            QPointF(0, 9),
            QPointF(-4.5, 10.5), # left tailplane
            QPointF(-4.5, 9),
            QPointF(-2.0, 7),
            QPointF(-2.2, 2.5),
            QPointF(-9, 5),      # left wingtip
            QPointF(-9, 3),
            QPointF(-2.2, -2),
        ])
        if selected:
            p.setPen(QPen(SELECTED, 2))
            p.setBrush(SELECTED)
        else:
            p.setPen(QPen(colour, 1))
            p.setBrush(colour)
        p.drawPolygon(body)
        p.restore()

    def scope_geometry(self) -> tuple[float, float, float]:
        """(centre x, centre y, radius px). Subclasses that overlay the scope
        must use this rather than recomputing, or their overlays drift."""
        side = min(self.width(), self.height())
        return self.width() / 2, self.height() / 2, side / 2 - 18

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), BG)

        cx, cy, radius = self.scope_geometry()

        if self.map_enabled:
            self.videomap.set_home(self.store.home_lat, self.store.home_lon)
            pm = self._map_pixmap(cx, cy, radius)
            if pm is not None:
                p.drawPixmap(0, 0, pm)

        font = QFont()
        font.setPointSize(8)
        p.setFont(font)

        # range rings, crosshair, ring labels, cardinal marks
        p.setPen(QPen(RING, 1))
        for frac in (1/3, 2/3, 1.0):
            p.drawEllipse(QPointF(cx, cy), radius * frac, radius * frac)
        p.drawLine(QPointF(cx, cy - radius), QPointF(cx, cy + radius))
        p.drawLine(QPointF(cx - radius, cy), QPointF(cx + radius, cy))
        p.setPen(RING_TEXT)
        for frac in (1/3, 2/3, 1.0):
            p.drawText(QPointF(cx + 4, cy - radius * frac + 12),
                       f"{self.max_range_nm * frac:.0f}")
        for deg, name in ((0, "N"), (90, "E"), (180, "S"), (270, "W")):
            rad = math.radians(deg)
            p.drawText(QPointF(cx + (radius + 6) * math.sin(rad) - 4,
                               cy - (radius + 6) * math.cos(rad) + 4), name)

        # current range readout
        range_font = QFont()
        range_font.setPointSize(11)
        range_font.setBold(True)
        p.setFont(range_font)
        p.setPen(RING_TEXT)
        p.drawText(QPointF(10, 20), f"RANGE {self.max_range_nm:.0f} NM")
        p.setFont(font)

        # sweep
        rad = math.radians(self.sweep_angle)
        p.setPen(QPen(SWEEP, 2))
        p.drawLine(QPointF(cx, cy),
                   QPointF(cx + radius * math.sin(rad), cy - radius * math.cos(rad)))

        # aircraft
        self._positions = {}
        for ac in self.store.snapshot():
            if not ac.has_position or ac.dist_nm is None:
                continue
            if ac.dist_nm > self.max_range_nm:
                continue
            x, y = polar_to_xy(cx, cy, radius, self.max_range_nm,
                               ac.bearing, ac.dist_nm)
            self._positions[ac.hex_id] = (x, y)
            selected = (ac.hex_id == self.selected_hex)
            self._draw_aircraft(p, x, y, ac.track_deg,
                                altitude_color(ac.altitude_ft), selected)
            p.setPen(SELECTED if selected else TEXT)
            label = ac.callsign or ac.hex_id.upper()
            p.drawText(QPointF(x + 12, y - 6), label)
            if ac.altitude_ft:
                p.drawText(QPointF(x + 12, y + 6), f"{ac.altitude_ft // 100:03d}")
        p.end()
