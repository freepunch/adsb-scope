"""Build the bundled offline video map from public-domain source data.

Sources (download into one folder, then pass that folder as the argument):
  OurAirports   https://github.com/davidmegginson/ourairports-data
                airports.csv, runways.csv
  Natural Earth https://github.com/nvkelso/natural-earth-vector (geojson/)
                ne_10m_coastline, ne_10m_admin_0_boundary_lines_land,
                ne_10m_admin_1_states_provinces_lines, ne_10m_lakes

Usage:
  python3 tools/build_videomap.py /path/to/sources

Writes adsb_scope/data/videomap.json.gz. The app never touches the network:
everything the scope draws comes from that one file.
"""
import csv
import gzip
import json
import math
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "adsb_scope" / "data" / "videomap.json.gz"

AIRPORT_TYPES = {"large_airport": 3, "medium_airport": 2, "small_airport": 1}
PAVED = ("ASP", "CON", "PEM", "BIT", "TAR", "PAV", "ASF")
SIMPLIFY_DEG = 0.004     # ~0.25 nm; invisible even at the 5 nm range
DECIMALS = 4             # ~10 m


def _perp(p, a, b):
    (x, y), (x1, y1), (x2, y2) = p, a, b
    dx, dy = x2 - x1, y2 - y1
    if dx == 0 and dy == 0:
        return math.hypot(x - x1, y - y1)
    t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy)))
    return math.hypot(x - (x1 + t * dx), y - (y1 + t * dy))


def simplify(pts, tol):
    """Iterative Douglas-Peucker (recursion blows the stack on coastlines)."""
    if len(pts) < 3:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        best, idx = 0.0, None
        for k in range(i + 1, j):
            d = _perp(pts[k], pts[i], pts[j])
            if d > best:
                best, idx = d, k
        if idx is not None and best > tol:
            keep[idx] = True
            stack += [(i, idx), (idx, j)]
    return [p for p, k in zip(pts, keep) if k]


def lines_from_geojson(path):
    out = []
    data = json.loads(Path(path).read_text())
    for feat in data["features"]:
        g = feat.get("geometry") or {}
        t, c = g.get("type"), g.get("coordinates")
        if t == "LineString":
            parts = [c]
        elif t == "MultiLineString":
            parts = c
        elif t == "Polygon":
            parts = c
        elif t == "MultiPolygon":
            parts = [ring for poly in c for ring in poly]
        else:
            continue
        for part in parts:
            pts = simplify([(float(x), float(y)) for x, y, *_ in part], SIMPLIFY_DEG)
            if len(pts) >= 2:
                out.append([round(v, DECIMALS) for p in pts for v in p])  # flat lon,lat,...
    return out


def _f(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def build(src: Path):
    airports, ref = [], {}
    with open(src / "airports.csv", newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            cls = AIRPORT_TYPES.get(r["type"])
            lat, lon = _f(r["latitude_deg"]), _f(r["longitude_deg"])
            if cls is None or lat is None or lon is None:
                continue
            ident = r["icao_code"] or r["gps_code"] or r["local_code"] or r["ident"]
            ref[r["id"]] = (lat, lon)
            airports.append([ident, round(lat, DECIMALS), round(lon, DECIMALS), cls])

    runways = []
    with open(src / "runways.csv", newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if r["closed"] == "1" or r["airport_ref"] not in ref:
                continue
            la1, lo1 = _f(r["le_latitude_deg"]), _f(r["le_longitude_deg"])
            la2, lo2 = _f(r["he_latitude_deg"]), _f(r["he_longitude_deg"])
            if None in (la1, lo1, la2, lo2):
                # Most small fields lack threshold coordinates. Synthesize the
                # runway through the airport reference point from its heading
                # (true if given, else the runway number) and length.
                hdg = _f(r["le_heading_degT"])
                if hdg is None:
                    num = "".join(ch for ch in r["le_ident"][:2] if ch.isdigit())
                    hdg = int(num) * 10 if num else None
                length = _f(r["length_ft"])
                if hdg is None or not length or length < 500:
                    continue
                clat, clon = ref[r["airport_ref"]]
                half_deg = length / 2 / 6076.12 / 60
                dlat = half_deg * math.cos(math.radians(hdg))
                dlon = half_deg * math.sin(math.radians(hdg)) / max(math.cos(math.radians(clat)), 0.01)
                la1, lo1, la2, lo2 = clat - dlat, clon - dlon, clat + dlat, clon + dlon
            surface = (r["surface"] or "").upper()
            paved = int(any(k in surface for k in PAVED))
            runways.append([round(la1, DECIMALS), round(lo1, DECIMALS),
                            round(la2, DECIMALS), round(lo2, DECIMALS),
                            r["le_ident"].strip(), r["he_ident"].strip(),
                            int(_f(r["length_ft"]) or 0), paved])

    layers = {
        "coast": lines_from_geojson(src / "ne_10m_coastline.geojson"),
        "border": lines_from_geojson(src / "ne_10m_admin_0_boundary_lines_land.geojson"),
        "state": lines_from_geojson(src / "ne_10m_admin_1_states_provinces_lines.geojson"),
        "lake": lines_from_geojson(src / "ne_10m_lakes.geojson"),
    }
    doc = {"version": 2, "airports": airports, "runways": runways, "lines": layers}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(OUT, "wt", encoding="utf-8") as fh:
        json.dump(doc, fh, separators=(",", ":"))
    print(f"{len(airports)} airports, {len(runways)} runways, "
          + ", ".join(f"{k} {len(v)}" for k, v in layers.items())
          + f" -> {OUT} ({OUT.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    build(Path(sys.argv[1]))
