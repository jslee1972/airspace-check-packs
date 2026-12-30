"""Sweden OGC WFS (CC BY 4.0) and US FAA ArcGIS adapters."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .geom_codec import normalize_polygon_geometry
from .pack_builder import write_sqlite_pack

FT_TO_M = 0.3048


def parse_altitude_text(raw: Any, is_upper: bool) -> Tuple[Optional[float], str, Optional[str]]:
    if raw is None:
        return (None, "UNL", None) if is_upper else (0.0, "SFC", None)
    s = str(raw).strip().upper()
    if not s or s in ("GND", "SFC", "SURFACE", "0", "0 FT"):
        return (0.0, "SFC", s or "SFC")
    if s in ("UNL", "UNLIMITED"):
        return (None, "UNL", s)
    if s.startswith("FL"):
        m = re.search(r"(\d+)", s)
        if m:
            fl = float(m.group(1))
            return (round(fl * 100.0 * FT_TO_M, 2), "FL", s)
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    if m:
        val = float(m.group(1))
        datum = "AGL" if "AGL" in s else "AMSL"
        if "M" in s and "MSL" not in s and "AMSL" not in s:
            return (round(val, 2), datum, s)
        return (round(val * FT_TO_M, 2), datum, s)
    return (None, "UNL", s) if is_upper else (0.0, "SFC", s)


def parse_sweden_wfs(repo_root: Path) -> List[Dict[str, Any]]:
    se_dir = repo_root / "data/raw/se"
    layer_rules = {
        "se_RSTA.geojson": ("restricted_airspace", "authorization", 80),
        "se_DNGA.geojson": ("restricted_airspace", "conditional", 60),
        "se_CTR.geojson": ("airport_vicinity", "authorization", 80),
        "se_ATZ.geojson": ("airport_vicinity", "authorization", 80),
        "se_TIZ.geojson": ("airport_vicinity", "authorization", 80),
    }
    now_utc = int(datetime.now(timezone.utc).timestamp())
    zones: List[Dict[str, Any]] = []
    seen_ids: Dict[str, int] = {}

    for fname, (category, effect, rank) in layer_rules.items():
        fpath = se_dir / fname
        if not fpath.exists():
            continue
        doc = json.load(open(fpath, "r", encoding="utf-8"))
        for idx, ft in enumerate(doc.get("features", [])):
            geom = ft.get("geometry")
            if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
                continue
            try:
                mp = normalize_polygon_geometry(geom, max_seg_m=1000.0)
            except Exception:
                continue
            props = ft.get("properties") or {}
            name = str(props.get("NAMEOFAREA") or props.get("LOCATION") or f"{fname}_{idx}")
            base_id = f"{props.get('TYPEOFAREA', fname)}:{props.get('POSITIONINDICATOR', '')}:{name}"
            cnt = seen_ids.get(base_id, 0) + 1
            seen_ids[base_id] = cnt
            zone_id = f"se_lfv_wfs:{base_id}" if cnt == 1 else f"se_lfv_wfs:{base_id}#{cnt}"

            floor_m, floor_datum, floor_raw = parse_altitude_text(props.get("LOWER"), is_upper=False)
            ceil_m, ceil_datum, ceil_raw = parse_altitude_text(props.get("UPPER"), is_upper=True)
            se_app_url = (
                "https://sweden.dronerequest.com/"
                if category == "airport_vicinity"
                else "https://www.transportstyrelsen.se/en/aviation/aircraft/drones-unmanned-aircraft/"
            )
            contact = {
                "application_url": se_app_url,
                "application_url_is_fallback": True,
            }
            content_hash = hashlib.sha256(f"{zone_id}:{name}:{floor_raw}:{ceil_raw}".encode()).hexdigest()[:16]
            zones.append({
                "zone_id": zone_id,
                "jurisdiction": "SE",
                "category": category,
                "effect": effect,
                "effect_rank": rank,
                "effect_raw": props.get("TYPEOFAREA"),
                "effect_mapping_id": f"se_{fname}",
                "effect_conditions": props.get("COMMENT_2"),
                "geometry_source": "official",
                "confidence": "high",
                "derivation_json": None,
                "name_original": name,
                "text_original": props.get("COMMENT_2") or props.get("COMMENT_1"),
                "legal_basis": "LFV AIP Sweden",
                "authority": "LFV Sweden / Transportstyrelsen",
                "contact_json": json.dumps(contact, ensure_ascii=False),
                "tz": "Europe/Stockholm",
                "permanent": 1,
                "valid_from_utc": None,
                "valid_to_utc": None,
                "schedules_json": None,
                "source_id": "se_lfv_wfs",
                "source_url": "https://www.lfv.se/",
                "source_eff_date": str(props.get("WEF") or "2026-12-24"),
                "retrieved_at_utc": now_utc,
                "license": "CC BY 4.0",
                "attribution": "Source: LFV Sweden (CC BY 4.0)",
                "content_hash": content_hash,
                "superseded_by": None,
                "volumes": [{
                    "volume_id": f"{zone_id}:v0",
                    "kind": "multipolygon",
                    "multipolygon": mp,
                    "floor_m": floor_m,
                    "floor_datum": floor_datum,
                    "floor_raw": floor_raw,
                    "ceil_m": ceil_m,
                    "ceil_datum": ceil_datum,
                    "ceil_raw": ceil_raw,
                    "vertical_confidence": "high",
                    "drone_relevant": not (floor_datum == "AGL" and floor_m is not None and floor_m > 150.0),
                }],
            })
    return zones


def parse_us_arcgis(repo_root: Path) -> List[Dict[str, Any]]:
    now_utc = int(datetime.now(timezone.utc).timestamp())
    zones: List[Dict[str, Any]] = []

    # 1. FAA Prohibited Areas (Public Use)
    proh_path = repo_root / "data/raw/us-prohibited/Prohibited_Areas.geojson"
    if proh_path.exists():
        doc = json.load(open(proh_path, "r", encoding="utf-8"))
        for idx, ft in enumerate(doc.get("features", [])):
            geom = ft.get("geometry")
            if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
                continue
            try:
                mp = normalize_polygon_geometry(geom, max_seg_m=1000.0)
            except Exception:
                continue
            props = ft.get("properties") or {}
            name = str(props.get("NAME") or f"US_P_{idx}")
            orig_id = str(props.get("GLOBAL_ID") or props.get("OBJECTID") or idx)
            zone_id = f"us_faa_prohibited:{orig_id}"
            floor_m, floor_datum, floor_raw = parse_altitude_text(
                f"{props.get('LOWER_VAL', 0)} {props.get('LOWER_UOM', 'FT')} {props.get('LOWER_CODE', 'SFC')}",
                is_upper=False,
            )
            ceil_m, ceil_datum, ceil_raw = parse_altitude_text(
                f"{props.get('UPPER_VAL', '')} {props.get('UPPER_UOM', 'FT')} {props.get('UPPER_CODE', 'AMSL')}",
                is_upper=True,
            )
            zones.append({
                "zone_id": zone_id,
                "jurisdiction": "US",
                "category": "prohibited_airspace",
                "effect": "prohibited",
                "effect_rank": 100,
                "effect_raw": "PROHIBITED_AREA",
                "effect_mapping_id": "us_faa_prohibited",
                "effect_conditions": "FAA Prohibited Area",
                "geometry_source": "official",
                "confidence": "high",
                "derivation_json": None,
                "name_original": name,
                "text_original": f"FAA Prohibited Area {name}",
                "legal_basis": "14 CFR Part 73",
                "authority": "Federal Aviation Administration (FAA)",
                "contact_json": json.dumps({"url": "https://www.faa.gov/uas/"}, ensure_ascii=False),
                "tz": "America/New_York",
                "permanent": 1,
                "valid_from_utc": None,
                "valid_to_utc": None,
                "schedules_json": None,
                "source_id": "us_faa_prohibited",
                "source_url": "https://adds-faa.opendata.arcgis.com",
                "source_eff_date": "2026-12-29",
                "retrieved_at_utc": now_utc,
                "license": "Public Use (FAA ADDS)",
                "attribution": "Source: FAA ADDS",
                "content_hash": hashlib.sha256(zone_id.encode()).hexdigest()[:16],
                "superseded_by": None,
                "volumes": [{
                    "volume_id": f"{zone_id}:v0",
                    "kind": "multipolygon",
                    "multipolygon": mp,
                    "floor_m": floor_m,
                    "floor_datum": floor_datum,
                    "floor_raw": floor_raw,
                    "ceil_m": ceil_m,
                    "ceil_datum": ceil_datum,
                    "ceil_raw": ceil_raw,
                    "vertical_confidence": "high",
                    "drone_relevant": True,
                }],
            })

    # 2. DoD National Security UAS Flight Restrictions
    nsr_path = repo_root / "data/raw/us-nsr/DoD_Mar_13.geojson"
    if nsr_path.exists():
        doc = json.load(open(nsr_path, "r", encoding="utf-8"))
        for idx, ft in enumerate(doc.get("features", [])):
            geom = ft.get("geometry")
            if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
                continue
            try:
                mp = normalize_polygon_geometry(geom, max_seg_m=1000.0)
            except Exception:
                continue
            props = ft.get("properties") or {}
            name = str(props.get("Facility") or props.get("Base") or f"US_NSR_{idx}")
            orig_id = str(props.get("FAA_ID") or props.get("OBJECTID") or idx)
            zone_id = f"us_faa_nsr:{orig_id}:{idx}"
            floor_m, floor_datum, floor_raw = parse_altitude_text(props.get("Floor"), is_upper=False)
            ceil_m, ceil_datum, ceil_raw = parse_altitude_text(props.get("Ceiling"), is_upper=True)
            contact = {
                "phone": props.get("POC"),
                "application_url": "https://faadronezone-access.faa.gov/",
                "application_url_is_fallback": True,
            }
            zones.append({
                "zone_id": zone_id,
                "jurisdiction": "US",
                "category": "military_fortress",
                "effect": "prohibited",
                "effect_rank": 100,
                "effect_raw": "NATIONAL_SECURITY_UAS",
                "effect_mapping_id": "us_faa_nsr",
                "effect_conditions": f"{props.get('Reason', 'National Security')} ({props.get('Branch', 'DoD')})",
                "geometry_source": "official",
                "confidence": "high",
                "derivation_json": None,
                "name_original": name,
                "text_original": f"Base: {props.get('Base', '')}, State: {props.get('State', '')}",
                "legal_basis": "14 CFR 99.7 Special Security Instructions",
                "authority": f"{props.get('Proponent', 'DoD')} / FAA",
                "contact_json": json.dumps(contact, ensure_ascii=False),
                "tz": "America/New_York",
                "permanent": 1,
                "valid_from_utc": None,
                "valid_to_utc": None,
                "schedules_json": None,
                "source_id": "us_faa_nsr",
                "source_url": "https://udds-faa.opendata.arcgis.com",
                "source_eff_date": "2026-12-29",
                "retrieved_at_utc": now_utc,
                "license": "FAA UDDS Terms (pending legal review)",
                "attribution": "Source: FAA UDDS / DoD",
                "content_hash": hashlib.sha256(zone_id.encode()).hexdigest()[:16],
                "superseded_by": None,
                "volumes": [{
                    "volume_id": f"{zone_id}:v0",
                    "kind": "multipolygon",
                    "multipolygon": mp,
                    "floor_m": floor_m,
                    "floor_datum": floor_datum,
                    "floor_raw": floor_raw,
                    "ceil_m": ceil_m,
                    "ceil_datum": ceil_datum,
                    "ceil_raw": ceil_raw,
                    "vertical_confidence": "high",
                    "drone_relevant": True,
                }],
            })
    return zones


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    out_dir = root / "dist/extra_packs"
    now_utc = int(datetime.now(timezone.utc).timestamp())

    se_zones = parse_sweden_wfs(root)
    se_path = out_dir / "se_pack_v1.sqlite"
    se_sha = write_sqlite_pack(
        se_path, "se_v1", "SE", "2026-12-29.1", se_zones,
        completeness_rows=[
            ("SE", "prohibited_airspace", 1, "present", "complete", 0, "se_lfv_wfs", now_utc, 7 * 86400),
            ("SE", "airport_vicinity", 1, "present", "complete", 0, "se_lfv_wfs", now_utc, 7 * 86400),
        ],
        waiver_rows=[],
    )
    print(f"SE pack: {len(se_zones)} zones, {se_path.stat().st_size} bytes, sha256={se_sha[:12]}")

    us_zones = parse_us_arcgis(root)
    us_path = out_dir / "us_pack_v1.sqlite"
    us_sha = write_sqlite_pack(
        us_path, "us_v1", "US", "2026-12-29.1", us_zones,
        completeness_rows=[
            ("US", "prohibited_airspace", 1, "present", "complete", 0, "us_faa_prohibited", now_utc, 7 * 86400),
            ("US", "military_fortress", 1, "present", "complete", 0, "us_faa_nsr", now_utc, 7 * 86400),
            ("US", "national_park", 0, "missing", "none", 0, None, now_utc, 30 * 86400),
        ],
        waiver_rows=[],
    )
    print(f"US pack: {len(us_zones)} zones, {us_path.stat().st_size} bytes, sha256={us_sha[:12]}")
