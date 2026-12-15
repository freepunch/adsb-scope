"""Offline ATC-style video map: coastlines, borders, lakes, airports, runways.

Pure Python, no Qt, so it can be tested headless. The bundled data file is
global; at runtime we cut out a window around the receiver and project it
into local (east_nm, north_nm) with the same great-circle bearing/distance
the aircraft use, so map and traffic can never disagree.
"""
import gzip
import json
import math
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .geo import bearing_deg, haversine_nm

DATA_PATH = Path(__file__).resolve().parent / "data" / "videomap.json.gz"
WINDOW_NM = 450.0          # a little past the 400 nm outer range step
REPROJECT_NM = 2.0         # home must move this far before we rebuild


def project(home_lat, home_lon, lat, lon):
    """(east_nm, north_nm) on an azimuthal-equidistant plane at home."""
    d = haversine_nm(home_lat, home_lon, lat, lon)
    b = math.radians(bearing_deg(home_lat, home_lon, lat, lon))
    return d * math.sin(b), d * math.cos(b)


CENTERLINE_NM = 10.0       # extended centerline length off each threshold
CENTERLINE_MIN_FT = 3000   # only paved runways at least this long get one
FAF_NM = 5.0               # long cross tick, roughly where a final approach fix sits


@dataclass
class Runway:
    le: tuple              # (east_nm, north_nm) of the low-numbered threshold
    he: tuple
    le_ident: str = ""
    he_ident: str = ""
    length_ft: int = 0
    paved: bool = False

    @property
    def has_centerline(self) -> bool:
        return self.paved and self.length_ft >= CENTERLINE_MIN_FT


def centerline(threshold, far_end, length_nm=CENTERLINE_NM):
    """Extended centerline for landing on the runway that starts at
    `threshold`: returns (outer end point, [(tick_point, unit_perp, is_faf)])
    with a tick every nm. Aircraft on final fly in along this line."""
    (x1, y1), (x2, y2) = threshold, far_end
    dx, dy = x1 - x2, y1 - y2
    d = math.hypot(dx, dy) or 1.0
    ux, uy = dx / d, dy / d                 # pointing out, away from the runway
    px, py = -uy, ux
    ticks = [((x1 + ux * i, y1 + uy * i), (px, py), i == FAF_NM)
             for i in range(1, int(length_nm) + 1)]
    return (x1 + ux * length_nm, y1 + uy * length_nm), ticks


@dataclass
class LocalMap:
    """Everything the scope needs, already in nm relative to home."""
    home: tuple
    lines: dict = field(default_factory=dict)     # layer -> [[(e,n),...], ...]
    runways: list = field(default_factory=list)   # [Runway, ...]
    airports: list = field(default_factory=list)  # [(ident, e, n, cls), ...]


def _window(home_lat, home_lon, radius_nm):
    dlat = radius_nm / 60.0
    dlon = radius_nm / (60.0 * max(math.cos(math.radians(home_lat)), 0.05))
    return home_lat - dlat, home_lat + dlat, home_lon - dlon, home_lon + dlon


def localize(doc, home_lat, home_lon, radius_nm=WINDOW_NM) -> LocalMap:
    lat0, lat1, lon0, lon1 = _window(home_lat, home_lon, radius_nm)

    def inside(lat, lon):
        return lat0 <= lat <= lat1 and lon0 <= lon <= lon1

    out = LocalMap(home=(home_lat, home_lon))
    for layer, lines in doc["lines"].items():
        kept = []
        for flat in lines:
            run = []
            # keep runs of in-window points; one neighbour either side so
            # lines leave the window at the edge instead of stopping short
            n = len(flat) // 2
            flags = [inside(flat[2 * i + 1], flat[2 * i]) for i in range(n)]
            for i in range(n):
                if flags[i] or (i > 0 and flags[i - 1]) or (i + 1 < n and flags[i + 1]):
                    run.append(project(home_lat, home_lon, flat[2 * i + 1], flat[2 * i]))
                elif run:
                    if len(run) > 1:
                        kept.append(run)
                    run = []
            if len(run) > 1:
                kept.append(run)
        out.lines[layer] = kept
    for rw in doc["runways"]:
        la1, lo1, la2, lo2 = rw[:4]
        if inside(la1, lo1):
            le, he, length, paved = (rw[4:8] if len(rw) >= 8 else ("", "", 0, 0))
            out.runways.append(Runway(project(home_lat, home_lon, la1, lo1),
                                      project(home_lat, home_lon, la2, lo2),
                                      le, he, length, bool(paved)))
    for ident, lat, lon, cls in doc["airports"]:
        if inside(lat, lon):
            e, n = project(home_lat, home_lon, lat, lon)
            out.airports.append((ident, e, n, cls))
    # big fields first so their labels win when text would collide
    out.airports.sort(key=lambda a: -a[3])
    return out


def runway_detail(range_nm: float):
    """(centerline minimum runway ft or None, nm ticks, runway numbers).

    Close in, every paved runway of 3000 ft or more gets a ticked centerline.
    At 25 nm only the long runways keep one, with just the 5 nm fix tick,
    otherwise the ticks from a dozen strips turn into noise."""
    if range_nm <= 10:
        return CENTERLINE_MIN_FT, True, True
    if range_nm <= 25:
        return 5000, False, False
    return None, False, False


def airport_visibility(range_nm: float):
    """(min class drawn, min class labelled, draw runways) for a range."""
    if range_nm <= 10:
        return 1, 1, True
    if range_nm <= 25:
        return 1, 1, True
    if range_nm <= 50:
        return 2, 2, True
    if range_nm <= 100:
        return 2, 3, False
    return 3, 3, False


class VideoMap:
    """Loads the data file once in the background and keeps a LocalMap for
    the current home position. Never blocks the UI thread: until the data is
    ready, `current()` returns None and the scope just draws without it."""

    def __init__(self, path: Path = DATA_PATH, on_ready=None):
        self.path = path
        self.on_ready = on_ready
        self._doc = None
        self._local = None
        self._pending = None
        self._lock = threading.Lock()
        self._busy = False
        self.error = None

    def current(self):
        return self._local

    def set_home(self, lat: float, lon: float):
        """Request a map for this position. Cheap to call on every GPS fix:
        it only rebuilds once the receiver has moved REPROJECT_NM."""
        loc = self._local
        if loc and haversine_nm(loc.home[0], loc.home[1], lat, lon) < REPROJECT_NM:
            return
        with self._lock:
            self._pending = (lat, lon)
            if self._busy:
                return
            self._busy = True
        threading.Thread(target=self._worker, daemon=True).start()

    def _worker(self):
        try:
            if self._doc is None:
                if not self.path.exists():
                    self.error = f"map data missing: {self.path.name}"
                    return
                with gzip.open(self.path, "rt", encoding="utf-8") as fh:
                    self._doc = json.load(fh)
            while True:
                with self._lock:
                    target, self._pending = self._pending, None
                    if target is None:
                        self._busy = False
                        return
                self._local = localize(self._doc, *target)
                if self.on_ready:
                    self.on_ready()
        except Exception as exc:  # a bad map must never take the scope down
            self.error = str(exc)
        finally:
            with self._lock:
                if self._pending is None:
                    self._busy = False
