"""Global (OurAirports) and Asia-Pacific / UK / CA / DK adapters.

Every adapter returns canonical zone dicts (see pack_builder.write_sqlite_pack).
Raw archives are untrusted: ZIPs are read member-by-member in memory, never extracted.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from shapely import force_2d
from shapely.geometry import MultiPolygon, Polygon, mapping, shape
from shapely.ops import unary_union
from shapely.validation import make_valid

from .geom_codec import geodesic_circle, normalize_polygon_geometry

FT_TO_M = 0.3048
MAX_ZIP_MEMBER_BYTES = 400_000_000


def _now() -> int:
    return int(datetime.now(timezone.utc).timestamp())


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _yyyymmdd(v: Any) -> Optional[str]:
    t = str(v or "")
    return f"{t[:4]}-{t[4:6]}-{t[6:8]}" if len(t) >= 8 and t[:8].isdigit() else None


def _hash(*parts: Any) -> str:
    return hashlib.sha256(":".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:16]


def _volume(zone_id: str, idx: int, mp: MultiPolygon, floor_m=0.0, floor_datum="SFC", floor_raw="SFC",
            ceil_m=None, ceil_datum="UNL", ceil_raw="UNL", drone_relevant=1) -> Dict[str, Any]:
    return {
        "volume_id": f"{zone_id}:v{idx}",
        "kind": "multipolygon",
        "multipolygon": mp,
        "floor_m": floor_m,
        "floor_datum": floor_datum,
        "floor_raw": floor_raw,
        "ceil_m": ceil_m,
        "ceil_datum": ceil_datum,
        "ceil_raw": ceil_raw,
        "vertical_confidence": "high",
        "drone_relevant": drone_relevant,
    }


def _zone(zone_id: str, jurisdiction: str, category: str, effect: str, rank: int, *, name: str,
          source_id: str, source_url: Optional[str], license_: str, attribution: str, tz: str,
          volumes: List[Dict[str, Any]], effect_raw: Optional[str] = None,
          mapping_id: Optional[str] = None, conditions: Optional[str] = None,
          text: Optional[str] = None, legal_basis: Optional[str] = None,
          authority: Optional[str] = None, contact: Optional[dict] = None,
          geometry_source: str = "official", confidence: str = "high",
          derivation: Optional[dict] = None, eff_date: Optional[str] = None,
          retrieved: Optional[int] = None) -> Dict[str, Any]:
    return {
        "zone_id": zone_id,
        "jurisdiction": jurisdiction,
        "category": category,
        "effect": effect,
        "effect_rank": rank,
        "effect_raw": effect_raw,
        "effect_mapping_id": mapping_id,
        "effect_conditions": conditions,
        "geometry_source": geometry_source,
        "confidence": confidence,
        "derivation_json": json.dumps(derivation, ensure_ascii=False) if derivation else None,
        "name_original": name,
        "text_original": text,
        "legal_basis": legal_basis,
        "authority": authority,
        "contact_json": json.dumps(contact, ensure_ascii=False) if contact else None,
        "tz": tz,
        "permanent": 1,
        "valid_from_utc": None,
        "valid_to_utc": None,
        "schedules_json": None,
        "source_id": source_id,
        "source_url": source_url,
        "source_eff_date": eff_date or _today(),
        "retrieved_at_utc": retrieved if retrieved is not None else _now(),
        "license": license_,
        "attribution": attribution,
        "content_hash": _hash(zone_id, name, effect, len(volumes)),
        "superseded_by": None,
        "volumes": volumes,
    }


def _skip(source_id: str, idx: int, exc: Exception) -> None:
    print(f"[WARN] {source_id}: feature #{idx} skipped: {type(exc).__name__}: {str(exc)[:120]}")


def _unique_id(seen: Dict[str, int], source_id: str, ident: str) -> str:
    n = seen.get(ident, 0) + 1
    seen[ident] = n
    return f"{source_id}:{ident}" if n == 1 else f"{source_id}:{ident}#{n}"


def simplify_outward(geom, tol_deg: float):
    """Simplify to `tol_deg`, then grow by the same tolerance (mitre) so the result still covers the original.

    Douglas-Peucker moves vertices by at most `tol_deg`, so buffering the simplified shape by `tol_deg`
    always covers the source. The restriction can therefore only get slightly larger, never smaller.
    """
    simp = geom.simplify(tol_deg, preserve_topology=True)
    grown = simp.buffer(tol_deg, join_style=2, mitre_limit=2.0)
    if not grown.covers(geom):
        grown = grown.union(geom.simplify(tol_deg / 10.0, preserve_topology=True))
    return grown


def _as_multipolygon(geom, max_seg_m: float) -> MultiPolygon:
    geom = force_2d(geom)
    if not geom.is_valid:  # keep every polygonal part of the repaired shape (never drop area)
        fixed = make_valid(geom)
        parts = list(fixed.geoms) if hasattr(fixed, "geoms") else [fixed]
        polys = [q for part in parts for q in (part.geoms if hasattr(part, "geoms") else [part])
                 if isinstance(q, Polygon) and not q.is_empty]
        geom = unary_union(polys)
    return normalize_polygon_geometry(mapping(geom), max_seg_m=max_seg_m)


# ---------------------------------------------------------------- OurAirports (global)

OURAIRPORTS_CSV_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
OURAIRPORTS_TYPES = ("large_airport", "medium_airport")
OURAIRPORTS_RADIUS_M = 5000.0
OURAIRPORTS_CIRCLE_STEPS = 24


def _airport_circle(lon: float, lat: float) -> MultiPolygon:
    """Outward-safe circle; polar caps and antimeridian crossings are handled explicitly."""
    from shapely.affinity import translate
    from shapely.geometry import box

    deg_r = OURAIRPORTS_RADIUS_M / 111_000.0 * 1.05
    if abs(lat) + deg_r >= 90.0:  # circle contains (or touches) a pole: cap spanning every longitude
        edge = (90.0 - 2 * deg_r) if lat > 0 else (-90.0 + 2 * deg_r)
        return MultiPolygon([box(-180.0, min(edge, 90.0), 180.0, 90.0) if lat > 0 else box(-180.0, -90.0, 180.0, edge)])
    mp = geodesic_circle(lon, lat, OURAIRPORTS_RADIUS_M, steps=OURAIRPORTS_CIRCLE_STEPS)
    minx, _, maxx, _ = mp.bounds
    if maxx - minx > 180.0:  # crossed the antimeridian: unwrap, then split back into two valid halves
        ring = [(x + 360.0 if x < 0 else x, y) for x, y in mp.geoms[0].exterior.coords]
        from shapely.geometry import Polygon as _P
        shifted = _P(ring)
        east = shifted.intersection(box(0.0, -90.0, 180.0, 90.0))
        west = translate(shifted.intersection(box(180.0, -90.0, 540.0, 90.0)), xoff=-360.0)
        parts = [g for g in (east, west) if not g.is_empty]
        polys = [p for g in parts for p in (g.geoms if hasattr(g, "geoms") else [g])]
        return MultiPolygon(polys)
    return mp


def parse_ourairports(source_cfg: dict, repo_root: Path) -> List[Dict[str, Any]]:
    """5 km rule-derived circles around large/medium airports (Public Domain data).

    Not an official UAS zone: rule_derived/medium, jurisdiction GLOBAL so it can never complete any
    national jurisdiction (see the 'GLOBAL' completeness rows written by auto_update).
    """
    raw_path = repo_root / source_cfg["raw_path"]
    now = _now()
    zones: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    with open(raw_path, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if row.get("type") not in OURAIRPORTS_TYPES:
                continue
            try:
                lat = float(row["latitude_deg"])
                lon = float(row["longitude_deg"])
            except (KeyError, TypeError, ValueError):
                continue
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) or (lat == 0.0 and lon == 0.0):
                continue
            ident = (row.get("ident") or row.get("id") or "").strip()
            if not ident:
                continue
            zone_id = _unique_id(seen, source_cfg["id"], ident)
            name = (row.get("name") or ident).strip()
            code = (row.get("icao_code") or row.get("iata_code") or ident).strip()
            mp = _airport_circle(lon, lat)
            zones.append(_zone(
                zone_id, "GLOBAL", "airport_vicinity", "authorization", 80,
                name=f"{name} ({code})",
                source_id=source_cfg["id"], source_url=source_cfg.get("url"),
                license_="Public Domain", attribution="Source: OurAirports (Public Domain)",
                tz="UTC",
                volumes=[_volume(zone_id, 0, mp)],
                effect_raw=row["type"], mapping_id="ourairports_5km_rule",
                conditions="Rule-derived 5 km radius around the airport reference point; not an official "
                           "UAS zone. Check the national rules and ask the airport / ATC before flying.",
                text="Drones are commonly restricted near airports. This circle is generated from the airport "
                     "location, not from official national UAS data.",
                authority="OurAirports (community data)",
                geometry_source="rule_derived", confidence="medium",
                derivation={"rule": "airport_ref_point_buffer", "radius_m": OURAIRPORTS_RADIUS_M,
                            "vertices": OURAIRPORTS_CIRCLE_STEPS, "iso_country": row.get("iso_country"),
                            "airport_type": row["type"], "ident": ident},
                eff_date=_today(), retrieved=now,
            ))
    return zones


# ---------------------------------------------------------------- Japan DID (MLIT A16)

JP_APPLICATION_URL = "https://www.ossportal.dips.mlit.go.jp/portal/top/"
JP_SIMPLIFY_DEG = 0.0005


def _read_zip_member(zip_path: Path, suffix: str) -> bytes:
    with zipfile.ZipFile(zip_path) as z:
        info = next((i for i in z.infolist() if i.filename.lower().endswith(suffix)), None)
        if info is None:
            raise ValueError(f"{zip_path.name}: no member ending with {suffix}")
        if info.file_size > MAX_ZIP_MEMBER_BYTES:
            raise ValueError(f"{zip_path.name}: member {info.filename} too large ({info.file_size})")
        return z.read(info)


def parse_japan_did(source_cfg: dict, repo_root: Path) -> List[Dict[str, Any]]:
    doc = json.loads(_read_zip_member(repo_root / source_cfg["raw_path"], ".geojson"))
    now = _now()
    zones: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for idx, ft in enumerate(doc.get("features") or []):
        geom = ft.get("geometry")
        if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        props = ft.get("properties") or {}
        try:
            g = shape(geom)
            if not g.is_valid:
                g = g.buffer(0)
            mp = _as_multipolygon(simplify_outward(g, JP_SIMPLIFY_DEG), max_seg_m=5000.0)
        except Exception as exc:
            _skip(source_cfg['id'], idx, exc)
            continue
        code = str(props.get("A16_001") or f"idx{idx}").strip()
        city = str(props.get("A16_003") or code).strip()
        zone_id = _unique_id(seen, source_cfg["id"], code)
        zones.append(_zone(
            zone_id, "JP", "local_government", "authorization", 80,
            name=f"{city} 人口集中地区 (DID)",
            source_id=source_cfg["id"], source_url=source_cfg.get("url"),
            license_=source_cfg.get("license", "国土数値情報利用規約"),
            attribution=source_cfg.get("attribution", ""),
            tz="Asia/Tokyo",
            volumes=[_volume(zone_id, 0, mp)],
            effect_raw="DID", mapping_id="jp_did_authorization",
            conditions="Flying over a Densely Inhabited District requires prior permission/approval "
                       "from MLIT (Civil Aeronautics Act).",
            text=f"{city}: 人口集中地区（令和2年国勢調査）。無人航空機の飛行には国土交通大臣の許可・承認が必要です。",
            legal_basis="航空法 第132条の85",
            authority="国土交通省 (MLIT)",
            contact={"url": JP_APPLICATION_URL, "application_url": JP_APPLICATION_URL,
                     "application_url_is_fallback": False},
            derivation={"simplify_deg": JP_SIMPLIFY_DEG, "outward_buffered": True},
            eff_date="2020-10-01", retrieved=now,
        ))
    return zones


# ---------------------------------------------------------------- UK NATS UAS FRZ / ENR 5.1

UK_APPLICATION_URL = "https://www.caa.co.uk/drones/"
_KML = "{http://www.opengis.net/kml/2.2}"


def _plain(html: str) -> str:
    t = re.sub(r"<br\s*/?>", "\n", html)
    t = re.sub(r"</t[dr]>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    return re.sub(r"\n{2,}", "\n", t).strip()


def _uk_limit(raw: Optional[str], is_upper: bool):
    """('SFC'|'UNL'|'FLnnn'|'n FT ALT'|'n FT AGL') -> (meters, datum, raw)."""
    s = (raw or "").strip().upper()
    if not s or s == "SFC" or s == "GND":
        return 0.0, "SFC", s or None
    if s == "UNL":
        return None, "UNL", s
    m = re.fullmatch(r"FL\s?(\d+)", s)
    if m:
        return round(int(m.group(1)) * 100 * FT_TO_M, 2), "FL", s
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*FT\s*(ALT|AMSL|AGL)?", s)
    if m:
        datum = "AGL" if m.group(2) == "AGL" else "AMSL"
        return round(float(m.group(1)) * FT_TO_M, 2), datum, s
    # Unrecognised vertical limit: fail closed (whole column)
    return (None, "UNL", s) if is_upper else (0.0, "SFC", s)


def _kml_polygons(pm) -> List[Polygon]:
    polys: List[Polygon] = []
    for poly in pm.iter(f"{_KML}Polygon"):
        def ring(el):
            c = el.find(f".//{_KML}coordinates")
            pts = []
            for tok in (c.text or "").split():
                p = tok.split(",")
                pts.append((float(p[0]), float(p[1])))
            return pts
        outer = poly.find(f"{_KML}outerBoundaryIs/{_KML}LinearRing")
        if outer is None:
            continue
        holes = [ring(h) for h in poly.findall(f"{_KML}innerBoundaryIs/{_KML}LinearRing")]
        pg = Polygon(ring(outer), holes)
        if not pg.is_valid:
            # Self-touching / doubled-back AIP rings: keep every polygonal part of the repaired shape.
            fixed = make_valid(pg)
            parts = list(fixed.geoms) if hasattr(fixed, "geoms") else [fixed]
            polys.extend(p for part in parts for p in (part.geoms if hasattr(part, "geoms") else [part])
                         if isinstance(p, Polygon) and not p.is_empty)
        elif not pg.is_empty:
            polys.append(pg)
    return polys


def parse_uk_nats(source_cfg: dict, repo_root: Path) -> List[Dict[str, Any]]:
    zpath = repo_root / source_cfg["raw_path"]
    with zipfile.ZipFile(zpath) as z:
        kmz = next((i for i in z.infolist() if i.filename.lower().endswith(".kmz")), None)
        if kmz is None or kmz.file_size > MAX_ZIP_MEMBER_BYTES:
            raise ValueError(f"{zpath.name}: no usable .kmz")
        kmz_bytes = z.read(kmz)
    with zipfile.ZipFile(io.BytesIO(kmz_bytes)) as kz:
        kml = next((i for i in kz.infolist() if i.filename.lower().endswith(".kml")), None)
        if kml is None or kml.file_size > MAX_ZIP_MEMBER_BYTES:
            raise ValueError("kmz: no usable .kml")
        root = ET.fromstring(kz.read(kml))

    now = _now()
    zones: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for pm in root.iter(f"{_KML}Placemark"):
        name = (pm.findtext(f"{_KML}name") or "").strip()
        if not name:
            continue
        code = name.split()[0]
        desc_html = pm.findtext(f"{_KML}description") or ""
        desc = _plain(desc_html.replace("&amp;", "&"))
        polys = _kml_polygons(pm)
        if not polys:
            continue
        up = re.search(r"Upper limit:\s*([^\n<]+)", desc)
        lo = re.search(r"Lower limit:\s*([^\n<]+)", desc)
        ceil_m, ceil_datum, ceil_raw = _uk_limit(up.group(1) if up else None, True)
        floor_m, floor_datum, floor_raw = _uk_limit(lo.group(1) if lo else None, False)
        # Drones cannot reach a floor of 5000 ft or more
        relevant = 0 if (floor_m is not None and floor_m >= 1524.0) else 1

        is_frz = "FRZ" in name.upper() or "FRZ Active" in desc
        if code.startswith("EGP"):
            category, effect, rank, raw = "prohibited_airspace", "prohibited", 100, "PROHIBITED_AREA"
        elif is_frz:
            category, effect, rank, raw = "airport_vicinity", "authorization", 80, "FRZ"
        elif code.startswith("EGR"):
            category, effect, rank, raw = "prohibited_airspace", "authorization", 80, "RESTRICTED_AREA"
        elif code.startswith("EGD"):
            category, effect, rank, raw = "restricted_airspace", "authorization", 80, "DANGER_AREA"
        else:
            continue

        zone_id = _unique_id(seen, source_cfg["id"], code)
        mp = _as_multipolygon(unary_union(polys), max_seg_m=2000.0)
        auth = re.search(r"SUA Authority:\s*([^\n]+)", desc)
        zones.append(_zone(
            zone_id, "GB", category, effect, rank,
            name=name,
            source_id=source_cfg["id"], source_url=source_cfg.get("url"),
            license_=source_cfg.get("license", "NATS AIS terms"),
            attribution=source_cfg.get("attribution", "Source: NATS (UK AIP ENR 5.1)"),
            tz="Europe/London",
            volumes=[_volume(zone_id, 0, mp, floor_m, floor_datum, floor_raw, ceil_m, ceil_datum, ceil_raw,
                             drone_relevant=relevant)],
            effect_raw=raw, mapping_id=f"gb_nats_{raw.lower()}",
            conditions=("Unmanned aircraft flight not permitted unless permission is granted by the ATS unit "
                        "or aerodrome operator." if is_frz else
                        "Prohibited/restricted/danger airspace: obtain permission from the area authority."),
            text=desc[:1500] or None,
            legal_basis="UK AIP ENR 5.1 / Air Navigation Order 2016",
            authority=(auth.group(1).strip().rstrip(".") if auth else "NATS / UK CAA"),
            contact={"url": UK_APPLICATION_URL, "application_url": UK_APPLICATION_URL,
                     "application_url_is_fallback": True},
            eff_date="2026-12-24", retrieved=now,
        ))
    return zones


# ---------------------------------------------------------------- Singapore NParks

SG_APPLICATION_URL = "https://www.caas.gov.sg/public-passengers/unmanned-aircraft/ua-regulatory-requirements"


def parse_sg_nparks(source_cfg: dict, repo_root: Path) -> List[Dict[str, Any]]:
    doc = json.loads((repo_root / source_cfg["raw_path"]).read_text(encoding="utf-8"))
    now = _now()
    zones: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for idx, ft in enumerate(doc.get("features") or []):
        geom = ft.get("geometry")
        if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        props = ft.get("properties") or {}
        try:
            mp = _as_multipolygon(shape(geom), max_seg_m=1000.0)
        except Exception as exc:
            _skip(source_cfg['id'], idx, exc)
            continue
        name = str(props.get("PARK_NAME") or f"NParks {idx}").strip()
        zone_id = _unique_id(seen, source_cfg["id"], str(props.get("OBJECTID") or idx))
        zones.append(_zone(
            zone_id, "SG", "national_park", "authorization", 80,
            name=name,
            source_id=source_cfg["id"], source_url=source_cfg.get("url"),
            license_=source_cfg.get("license", "Singapore Open Data Licence 1.0"),
            attribution=source_cfg.get("attribution", ""),
            tz="Asia/Singapore",
            volumes=[_volume(zone_id, 0, mp)],
            effect_raw="NPARKS_NO_DRONE", mapping_id="sg_nparks_authorization",
            conditions="Drone flying in NParks parks and nature reserves needs approval.",
            text=props.get("REASON"),
            legal_basis="Parks and Trees Act / Air Navigation Act (Singapore)",
            authority="National Parks Board (NParks)",
            contact={"url": SG_APPLICATION_URL, "application_url": SG_APPLICATION_URL,
                     "application_url_is_fallback": True},
            eff_date=_yyyymmdd(props.get("FMEL_UPD_D")),
            retrieved=now,
        ))
    return zones


# ---------------------------------------------------------------- Canada (Parks Canada)

CA_APPLICATION_URL = "https://parks.canada.ca/voyage-travel/regles-rules/drones"
CA_SIMPLIFY_DEG = 0.001


def _ca_tz(lon: float) -> str:
    if lon < -120:
        return "America/Vancouver"
    if lon < -101:
        return "America/Edmonton"
    if lon < -88:
        return "America/Winnipeg"
    if lon < -63:
        return "America/Toronto"
    if lon < -59:
        return "America/Halifax"
    return "America/St_Johns"


def parse_ca_parks(source_cfg: dict, repo_root: Path) -> List[Dict[str, Any]]:
    doc = json.loads((repo_root / source_cfg["raw_path"]).read_text(encoding="utf-8"))
    now = _now()
    zones: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for idx, ft in enumerate(doc.get("features") or []):
        geom = ft.get("geometry")
        if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        props = ft.get("properties") or {}
        try:
            g = shape(geom)
            if not g.is_valid:
                g = g.buffer(0)
            mp = _as_multipolygon(simplify_outward(g, CA_SIMPLIFY_DEG), max_seg_m=20000.0)
            lon = g.representative_point().x
        except Exception as exc:
            _skip(source_cfg['id'], idx, exc)
            continue
        name = str(props.get("DESC_EN") or props.get("DESC_FR") or f"Parks Canada {idx}").strip()
        zone_id = _unique_id(seen, source_cfg["id"], str(props.get("BAID") or idx))
        zones.append(_zone(
            zone_id, "CA", "national_park", "prohibited", 100,
            name=name,
            source_id=source_cfg["id"], source_url=source_cfg.get("url"),
            license_=source_cfg.get("license", "Open Government Licence – Canada 2.0"),
            attribution=source_cfg.get("attribution", ""),
            tz=_ca_tz(lon),
            volumes=[_volume(zone_id, 0, mp)],
            effect_raw="PARKS_CANADA_UAV_PROHIBITED", mapping_id="ca_parks_prohibited",
            conditions="Launching, landing or operating a drone in a national park is prohibited without a "
                       "Parks Canada permit.",
            text=str(props.get("PLACE_TYPE_E") or "") or None,
            legal_basis="National Parks General Regulations (Canada)",
            authority="Parks Canada",
            contact={"url": CA_APPLICATION_URL, "application_url": CA_APPLICATION_URL,
                     "application_url_is_fallback": False},
            derivation={"simplify_deg": CA_SIMPLIFY_DEG, "outward_buffered": True},
            retrieved=now,
        ))
    return zones


# ---------------------------------------------------------------- Denmark (Trafikstyrelsen ArcGIS)

DK_ORG = "https://services-eu1.arcgis.com/Zvx25KS6sGRl9LIx/arcgis/rest/services"
DK_APPLICATION_URL = ("https://virk.dk/myndigheder/stat/TS/selvbetjening/"
                      "Ansoegning_om_tilladelse_til_droneflyvning_i_national_no-fly_zone/")
# key -> (service path, category, effect, rank)
DK_LAYERS = {
    "red": ("DroneZoner_2025_ny_bekndg/FeatureServer/1", "airport_vicinity", "prohibited", 100),
    "blue": ("DroneZoner_2025_ny_bekndg/FeatureServer/4", "prohibited_airspace", "prohibited", 100),
    "orange": ("DroneZoner_2025_ny_bekndg/FeatureServer/2", "restricted_airspace", "conditional", 60),
    "nature": ("NaturOmraader2024v2/FeatureServer/0", "national_park", "conditional", 60),
}


def dk_layer_query_url(key: str) -> str:
    return (f"{DK_ORG}/{DK_LAYERS[key][0]}/query?where=1%3D1&outFields=*&outSR=4326&f=geojson"
            "&resultRecordCount=2000")


def dk_layer_path(repo_root: Path, key: str) -> Path:
    return repo_root / "data/raw/dk" / f"dk_live_{key}.geojson"


def parse_denmark(source_cfg: dict, repo_root: Path) -> List[Dict[str, Any]]:
    now = _now()
    zones: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for key, (_, category, effect, rank) in DK_LAYERS.items():
        path = dk_layer_path(repo_root, key)
        if not path.exists():
            continue
        doc = json.loads(path.read_text(encoding="utf-8"))
        if len(doc.get("features") or []) >= 2000:
            raise ValueError(f"DK layer {key}: hit the 2000-record page limit; pagination needed")
        for idx, ft in enumerate(doc.get("features") or []):
            geom = ft.get("geometry")
            if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
                continue
            props = ft.get("properties") or {}
            if key != "nature" and str(props.get("Aktiv") or "JA").upper() == "NEJ":
                continue  # explicitly deactivated zone
            try:
                mp = _as_multipolygon(shape(geom), max_seg_m=1000.0)
            except Exception as exc:
                _skip(source_cfg['id'], idx, exc)
                continue
            name = str(props.get("title") or props.get("Hovedtema") or props.get("Fuglebeskyttelsesområder_og_Hab")
                       or props.get("Temanavn") or f"{key}_{idx}").strip()
            ident = f"{key}:{props.get('OBJECTID', idx)}"
            zone_id = _unique_id(seen, source_cfg["id"], ident)
            app_url = props.get("AnsoegningsLink") or (DK_APPLICATION_URL if key in ("red", "blue") else None)
            info = props.get("InfoTekst") or props.get("Årsag__")
            if key == "nature" and props.get("Restriktionsperiode_"):
                info = f"{props['Restriktionsperiode_']}: {info or ''}".strip()
            zones.append(_zone(
                zone_id, "DK", category, effect, rank,
                name=name,
                source_id=source_cfg["id"], source_url=f"{DK_ORG}/{DK_LAYERS[key][0]}",
                license_=source_cfg.get("license", ""), attribution=source_cfg.get("attribution", ""),
                tz="Europe/Copenhagen",
                volumes=[_volume(zone_id, 0, mp)],
                effect_raw=f"DK_{key.upper()}", mapping_id=f"dk_{key}",
                conditions={"red": "Flight-safety-critical zone: flying is prohibited without permission.",
                            "blue": "Security-critical zone: flying is prohibited without permission.",
                            "orange": "Awareness area: follow the published conditions.",
                            "nature": "Nature protection area: restrictions may apply in the protection period."}[key],
                text=str(info) if info else None,
                legal_basis="Danish Drone Order (Bekendtgørelse om droneflyvning)",
                authority="Trafikstyrelsen",
                contact={"url": props.get("InfoLink") or "https://www.droneregler.dk/dronezoner",
                         "application_url": app_url, "application_url_is_fallback": not props.get("AnsoegningsLink")}
                if app_url else None,
                retrieved=now,
            ))
    return zones
