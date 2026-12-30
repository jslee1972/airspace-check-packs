"""Geometry validation, geodesic densification, binary geom_blob codec, and ENU reference math."""

from __future__ import annotations

import math
import struct
from typing import Iterable, List, Tuple

from pyproj import Geod
from shapely.geometry import MultiPolygon, Point, Polygon, shape
from shapely.geometry.polygon import orient
from shapely.validation import make_valid

GEOD = Geod(ellps="WGS84")
EARTH_R_M = 6378137.0
EARTH_FLATTENING = 1.0 / 298.257223563
EARTH_E2 = 2 * EARTH_FLATTENING - EARTH_FLATTENING * EARTH_FLATTENING
E7 = 10_000_000


def densify_ring_geodesic(coords: Iterable[Tuple[float, float]], max_seg_m: float = 1000.0) -> List[Tuple[float, float]]:
    pts = [(float(x), float(y)) for x, y in coords]
    if len(pts) < 2:
        return pts
    out: List[Tuple[float, float]] = [pts[0]]
    for (lon1, lat1), (lon2, lat2) in zip(pts[:-1], pts[1:]):
        if abs(lon1 - lon2) < 1e-12 and abs(lat1 - lat2) < 1e-12:
            continue
        _, _, dist_m = GEOD.inv(lon1, lat1, lon2, lat2)
        if dist_m > max_seg_m:
            n_pts = max(1, int(math.ceil(dist_m / max_seg_m)) - 1)
            inter = GEOD.npts(lon1, lat1, lon2, lat2, n_pts)
            out.extend((float(x), float(y)) for x, y in inter)
        out.append((lon2, lat2))
    if out[0] != out[-1]:
        out.append(out[0])
    return out


def geodesic_circle(lon: float, lat: float, radius_m: float, steps: int = 64) -> MultiPolygon:
    """Build an outward-safe geodesic circle polygon around (lon, lat)."""
    if radius_m <= 0:
        raise ValueError(f"Non-positive circle radius: {radius_m}")
    # Expand slightly by 1 / cos(pi / steps) so the inscribed polygon never under-covers the true circle.
    safe_r = radius_m / math.cos(math.pi / steps)
    ring = []
    for i in range(steps):
        az = (360.0 * i) / steps
        lon2, lat2, _ = GEOD.fwd(lon, lat, az, safe_r)
        ring.append((lon2, lat2))
    ring.append(ring[0])
    poly = Polygon(ring)
    if not poly.is_valid:
        poly = poly.buffer(0)
    return MultiPolygon([poly]) if isinstance(poly, Polygon) else poly


MAX_LON_SPAN_DEG = 180.0
WEB_MERCATOR_MAX_LAT = 85.0


def orient_multipolygon(mp: MultiPolygon) -> MultiPolygon:
    """RFC 7946 winding: CCW exterior rings, CW holes."""
    return MultiPolygon([orient(p, sign=1.0) for p in mp.geoms])


def assert_not_world_spanning(mp: MultiPolygon, label: str = "geometry") -> None:
    """Reject polygons that wrap the antimeridian (lon span > 180) or cover the whole globe.

    Such rings (e.g. an "outside country" world rectangle with a country-shaped hole) render as a
    world-complement fill in tippecanoe/MapLibre and as a global hit in point queries.
    """
    for p in mp.geoms:
        minx, miny, maxx, maxy = p.bounds
        if maxx - minx > MAX_LON_SPAN_DEG:
            raise ValueError(f"{label}: ring spans {maxx - minx:.1f} deg longitude (antimeridian wrap / world cover)")
        if maxy - miny >= 90.0 and maxx - minx >= 90.0:
            raise ValueError(f"{label}: polygon bbox covers a hemisphere-scale area")


def normalize_polygon_geometry(geojson_geom: dict, max_seg_m: float = 1000.0) -> MultiPolygon:
    """Validate, repair (<=1% area delta), and geodesically densify a GeoJSON Polygon/MultiPolygon."""
    raw = shape(geojson_geom)
    if raw.is_empty:
        raise ValueError("Empty geometry")

    if not raw.is_valid:
        orig_area = abs(raw.area)
        repaired = make_valid(raw)
        rep_area = abs(repaired.area)
        if orig_area > 0 and abs(rep_area - orig_area) / orig_area > 0.01:
            raise ValueError(f"Geometry repair area delta > 1%: {orig_area} -> {rep_area}")
        raw = repaired

    polys: List[Polygon] = []
    if isinstance(raw, Polygon):
        polys = [raw]
    elif isinstance(raw, MultiPolygon):
        polys = list(raw.geoms)
    else:
        # GeometryCollection from make_valid: keep polygonal parts only (parts may be MultiPolygons)
        for part in getattr(raw, "geoms", []):
            if isinstance(part, Polygon) and not part.is_empty:
                polys.append(part)
            elif isinstance(part, MultiPolygon):
                polys.extend(p for p in part.geoms if not p.is_empty)

    if not polys:
        raise ValueError(f"No polygonal geometry found: {raw.geom_type}")

    densified: List[Polygon] = []
    for p in polys:
        ext = densify_ring_geodesic(p.exterior.coords, max_seg_m=max_seg_m)
        holes = [densify_ring_geodesic(r.coords, max_seg_m=max_seg_m) for r in p.interiors]
        densified.append(Polygon(ext, holes))

    result = orient_multipolygon(MultiPolygon(densified))
    assert_not_world_spanning(result, "normalize_polygon_geometry")
    return result


def encode_multipolygon_blob(mp: MultiPolygon) -> bytes:
    """Encode MultiPolygon per CANONICAL_SCHEMA.md §3.1 (version=1, int32 1e-7 deg, per-ring bbox)."""
    buf = bytearray()
    polys = list(mp.geoms)
    buf.extend(struct.pack("<BH", 1, len(polys)))
    for p in polys:
        rings = [list(p.exterior.coords)] + [list(r.coords) for r in p.interiors]
        buf.extend(struct.pack("<H", len(rings)))
        for ring in rings:
            # Strip closing duplicate if identical to save bytes? Keep closed ring for simplicity & direct parity.
            e7_pts = [(int(round(lon * E7)), int(round(lat * E7))) for lon, lat in ring]
            lons = [pt[0] for pt in e7_pts]
            lats = [pt[1] for pt in e7_pts]
            buf.extend(struct.pack("<iiiiI", min(lons), max(lons), min(lats), max(lats), len(e7_pts)))
            for lon_e7, lat_e7 in e7_pts:
                buf.extend(struct.pack("<ii", lon_e7, lat_e7))
    return bytes(buf)


def encode_circle_blob(lon: float, lat: float, radius_m: float) -> bytes:
    return struct.pack("<ddd", float(lon), float(lat), float(radius_m))


def wgs84_to_local_enu(lon: float, lat: float, lon0: float, lat0: float) -> Tuple[float, float]:
    """Local tangent plane (East, North in meters) centered at (lon0, lat0) on WGS84 ellipsoid."""
    lat0_rad = math.radians(lat0)
    sin_lat = math.sin(lat0_rad)
    cos_lat = math.cos(lat0_rad)
    n_rad = EARTH_R_M / math.sqrt(1.0 - EARTH_E2 * sin_lat * sin_lat)
    m_rad = EARTH_R_M * (1.0 - EARTH_E2) / ((1.0 - EARTH_E2 * sin_lat * sin_lat) ** 1.5)
    east_m = math.radians(lon - lon0) * n_rad * cos_lat
    north_m = math.radians(lat - lat0) * m_rad
    return east_m, north_m


def distance_point_to_multipolygon_enu_m(lon0: float, lat0: float, mp: MultiPolygon) -> float:
    """Returns 0.0 if (lon0, lat0) is inside mp, else Euclidean distance in meters in local ENU."""
    enu_polys: List[Polygon] = []
    for p in mp.geoms:
        ext = [wgs84_to_local_enu(x, y, lon0, lat0) for x, y in p.exterior.coords]
        holes = [[wgs84_to_local_enu(x, y, lon0, lat0) for x, y in r.coords] for r in p.interiors]
        enu_polys.append(Polygon(ext, holes))
    enu_mp = MultiPolygon(enu_polys)
    origin = Point(0.0, 0.0)
    if enu_mp.covers(origin):
        return 0.0
    return float(enu_mp.distance(origin))
