"""Taiwan CAA airport areas where objects hazardous to flight (drones included) may not be released.

data.gov.tw/dataset/45701, KML edition 2018-08 (Civil Aviation Act art. 34). The KML files hold only
lines and points, so the areas are assembled from the line segments. Each runway has two areas:

* inner: the closed outline around the runway and its two approach fans, banned from the ground up;
* outer: a rectangle where the ban starts 60 m above the aerodrome elevation.

Anything that does not assemble into exactly the expected shapes raises instead of being guessed.
"""

from __future__ import annotations

import csv
import io
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Tuple
from urllib.parse import parse_qs, urlparse

from pyproj import Geod
from shapely.geometry import LineString, MultiPolygon, Point, Polygon
from shapely.ops import polygonize_full, unary_union

from .extra_adapters import _now, _volume, _zone

SOURCE_ID = "tw_caa_45701"
SOURCE_URL = "https://data.gov.tw/dataset/45701"
INDEX_URL = "https://www.caa.gov.tw/FileAtt.ashx?lang=1&id=25061"
RAW_DIR = "data/raw/tw-airport"
ATTRIBUTION = "交通部民用航空局 (data.gov.tw/dataset/45701，107年8月版，以民航局最新公告為準)"
LICENSE = "政府資料開放授權條款第1版 (OGDL v1)"
LEGAL = "民用航空法第34條、第99條之13 (Civil Aviation Act Art. 34, 99-13)"
INNER_LABEL = "禁止施放有礙飛航安全物體範圍"
OUTER_LABEL = "機場標高60公尺以上禁止施放有礙飛航安全物體範圍"
ELEVATIONS = "data/raw/global/ourairports_airports.csv"
OUTER_LIMIT_M = 60.0
_KML = "{http://www.opengis.net/kml/2.2}"
_GEOD = Geod(ellps="WGS84")

# file id -> (key, English name, number of runways)
AIRPORTS: Dict[str, Tuple[str, str, int]] = {
    "5536": ("rctp", "Taoyuan", 2),
    "5535": ("rcss", "Taipei Songshan", 1),
    "5534": ("rckh", "Kaohsiung", 1),
    "5533": ("rcyu", "Hualien", 1),
    "5532": ("rcnn", "Tainan", 1),
    "5531": ("rcqc", "Penghu Magong", 1),
    "5530": ("rcfn", "Taitung", 1),
    "5529": ("rcbs", "Kinmen", 1),
    "5528": ("rcmq", "Taichung", 1),
    "5527": ("rcku", "Chiayi", 1),
    "5526": ("rccm", "Qimei", 1),
    "5525": ("rcwa", "Wang'an", 1),
    "5524": ("rcly", "Lanyu", 1),
    "5523": ("rcgi", "Ludao", 1),
    "5522": ("rcfg", "Matsu Nangan", 1),
    "5521": ("rcmt", "Matsu Beigan", 1),
    "5520": ("rckw", "Hengchun", 1),
}


def read_index(path: Path) -> List[Dict[str, str]]:
    """Rows of the CSV index with the `id` of each KML file added."""
    rows = []
    for row in csv.DictReader(io.StringIO(path.read_text(encoding="utf-8-sig"))):
        row["id"] = parse_qs(urlparse(row["路徑"]).query)["id"][0]
        rows.append(row)
    return rows


def _elevations_m(path: Path) -> Dict[str, float]:
    """Aerodrome elevation by lower-case ICAO code (the CAA files do not state it)."""
    wanted = {key for key, _, _ in AIRPORTS.values()}
    with open(path, encoding="utf-8-sig", newline="") as f:
        found = {r["ident"].lower(): float(r["elevation_ft"]) * 0.3048
                 for r in csv.DictReader(f) if r["ident"].lower() in wanted and r["elevation_ft"]}
    if set(found) != wanted:
        raise ValueError(f"no aerodrome elevation for {sorted(wanted - set(found))}")
    return found


def _area_km2(geom) -> float:
    return abs(_GEOD.geometry_area_perimeter(geom)[0]) / 1e6


def _read_kml(path: Path) -> Tuple[List[LineString], List[Tuple[str, Point]]]:
    root = ET.fromstring(path.read_bytes())
    lines: List[LineString] = []
    points: List[Tuple[str, Point]] = []
    for pm in root.iter(f"{_KML}Placemark"):
        name = (pm.findtext(f"{_KML}name") or "").strip()
        for tag in ("LineString", "Point"):
            for el in pm.iter(f"{_KML}{tag}"):
                # 1e-6 deg (~0.1 m) joins segment ends that differ only by float noise.
                pts = [tuple(round(float(v), 6) for v in c.split(",")[:2])
                       for c in (el.findtext(f"{_KML}coordinates") or "").split()]
                if tag == "Point":
                    points.append((name, Point(pts[0])))
                elif len(set(pts)) > 1:
                    lines.append(LineString(pts))
    return lines, points


def _node(lines: List[LineString], tol: float = 3e-5) -> List[LineString]:
    """Joins end points closer than `tol` (~3 m) and ends lying on another line (T-junctions).

    The two side lines of an inner area end part-way along the fan edges, so those edges need a vertex there.
    """
    nodes: List[Point] = []

    def node(c) -> Tuple[float, float]:
        p = Point(c)
        for n in nodes:
            if n.distance(p) <= tol:
                return n.coords[0]
        nodes.append(p)
        return p.coords[0]

    joined = [LineString([node(l.coords[0]), *l.coords[1:-1], node(l.coords[-1])]) for l in lines]
    out: List[LineString] = []
    for line in joined:
        ends = {line.coords[0], line.coords[-1]}
        used = [p for p in nodes if p.coords[0] not in ends and line.distance(p) <= tol]
        coords = [(line.project(Point(c)), c) for c in line.coords[1:-1]]
        coords += [(line.project(p), p.coords[0]) for p in used]
        out.append(LineString([line.coords[0], *[c for _, c in sorted(coords)], line.coords[-1]]))
    return out


def assemble_areas(path: Path, runways: int) -> Tuple[List[Polygon], List[Polygon]]:
    """(inner, outer) outlines of one airport, one of each per runway."""
    lines, points = _read_kml(path)
    lines = _node(lines)

    # Lines of different runways cross each other, so group them by shared vertices first.
    groups: List[List[LineString]] = []
    for line in lines:
        touching = [g for g in groups if any(set(line.coords) & set(l.coords) for l in g)]
        merged = [line] + [l for g in touching for l in g]
        groups = [g for g in groups if g not in touching] + [merged]

    areas: List[Polygon] = []
    for g in groups:
        faces, dangles, cuts, invalid = polygonize_full(unary_union(g))
        if not faces.geoms or dangles.geoms or invalid.geoms:
            raise ValueError(f"{path.name}: {len(g)} lines do not close")
        hull = unary_union(list(faces.geoms))
        if hull.geom_type != "Polygon" or hull.interiors:
            raise ValueError(f"{path.name}: lines do not form one solid area ({hull.geom_type})")
        areas.append(hull)
    areas.sort(key=_area_km2)
    if len(areas) != 2 * runways:
        raise ValueError(f"{path.name}: {len(areas)} areas, expected {2 * runways}")
    inner, outer = areas[:runways], areas[runways:]
    for label, group in ((INNER_LABEL, inner), (OUTER_LABEL, outer)):
        marks = [p for n, p in points if n == label]
        if len(marks) != runways or not all(any(a.covers(p) for a in group) for p in marks):
            raise ValueError(f"{path.name}: label points do not match '{label}'")
    if not all(any(o.contains(i) for o in outer) for i in inner):
        raise ValueError(f"{path.name}: inner area outside the outer one")
    return inner, outer


def parse_taiwan_airports(repo_root: Path) -> List[Dict[str, Any]]:
    raw = repo_root / RAW_DIR
    index = {r["id"]: r for r in read_index(raw / "index.csv")}
    elevations = _elevations_m(repo_root / ELEVATIONS)
    now = _now()
    zones: List[Dict[str, Any]] = []
    for file_id, (key, name_en, runways) in AIRPORTS.items():
        row = index[file_id]
        inner, outer = assemble_areas(raw / f"tw_{file_id}.kml", runways)
        edition = f"民航局 {row['版本']}版圖資，實際範圍以民航局最新公告為準。"
        common = dict(
            source_id=SOURCE_ID, source_url=SOURCE_URL, license_=LICENSE,
            tz="Asia/Taipei", legal_basis=LEGAL, authority="交通部民用航空局 (Taiwan CAA)",
            eff_date=row["時間"], retrieved=now,
        )
        zid = f"{SOURCE_ID}:{key}:inner"
        zones.append(_zone(
            zid, "TW", "airport_vicinity", "prohibited", 100,
            name=f"{row['名稱']} ({name_en} Airport) — 禁止施放範圍",
            volumes=[_volume(zid, i, MultiPolygon([a])) for i, a in enumerate(inner)],
            effect_raw=INNER_LABEL, mapping_id="tw_caa_art34_inner",
            conditions="Drone flights are banned here from the ground up. Only government bodies, schools "
                       "and legal entities can apply to the CAA. 2018-08 edition; check the latest CAA notice.",
            text=f"機場四周禁止施放有礙飛航安全物體（含遙控無人機）範圍，自地面起禁止。{edition}",
            attribution=ATTRIBUTION, **common,
        ))
        zid = f"{SOURCE_ID}:{key}:outer"
        elevation = elevations[key]
        zones.append(_zone(
            zid, "TW", "airport_vicinity", "altitude_cap", 50,
            name=f"{row['名稱']} ({name_en} Airport) — 機場標高60公尺以上禁止",
            # AMSL: the ground may already be higher than the limit, so the query engine treats the
            # area as relevant at every planned altitude. The elevation is not from the CAA.
            volumes=[{**_volume(zid, i, MultiPolygon([a]), floor_m=round(elevation + OUTER_LIMIT_M, 1),
                                floor_datum="AMSL", floor_raw="機場標高+60公尺"),
                      "vertical_confidence": "medium"} for i, a in enumerate(outer)],
            effect_raw=OUTER_LABEL, mapping_id="tw_caa_art34_outer",
            conditions="Drone flights are banned above the aerodrome elevation + 60 m. On high ground the limit "
                       "can be at or below ground level. 2018-08 edition; check the latest CAA notice.",
            text=f"高於機場標高60公尺處禁止施放有礙飛航安全物體（含遙控無人機）。限高自機場標高起算，"
                 f"地勢較高處可能從地面起就禁止。機場標高約 {elevation:.0f} 公尺（參考 OurAirports，非民航局數據）。{edition}",
            attribution=f"{ATTRIBUTION}；機場標高參考 OurAirports", **common,
        ))
    return zones
