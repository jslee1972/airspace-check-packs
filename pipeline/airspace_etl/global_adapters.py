"""Global & Asia-Pacific official open-data adapters (US NPS, US FAA ADDS, etc.)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .geom_codec import normalize_polygon_geometry


def parse_us_nps_parks(
    source_cfg: dict,
    repo_root: Path,
    max_features: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Parse official US National Park Service boundary GeoJSON (Public Domain).

    Under 36 CFR § 1.5, launching, landing, or operating unmanned aircraft from
    or on lands and waters administered by the National Park Service is
    prohibited nationwide without a Special Use Permit.
    """
    raw_path = repo_root / source_cfg["raw_path"]
    with open(raw_path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    now_utc = int(datetime.now(timezone.utc).timestamp())
    source_id = source_cfg["id"]
    eff_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    features = doc.get("features") or []
    if max_features is not None:
        features = features[:max_features]

    zones: List[Dict[str, Any]] = []
    seen_ids: Dict[str, int] = {}

    for idx, ft in enumerate(features):
        geom = ft.get("geometry")
        if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        try:
            mp = normalize_polygon_geometry(geom, max_seg_m=2000.0)
        except Exception:
            continue

        props = ft.get("properties") or {}
        code = str(props.get("UNIT_CODE") or f"NPS_{idx}").strip()
        name = str(props.get("UNIT_NAME") or code).strip()
        state = str(props.get("STATE") or "").strip()
        full_name = f"{name} ({state})" if state else name

        cnt = seen_ids.get(code, 0) + 1
        seen_ids[code] = cnt
        zone_id = f"{source_id}:{code}" if cnt == 1 else f"{source_id}:{code}#{cnt}"

        app_url = (
            f"https://www.nps.gov/{code.lower()}/index.htm"
            if code.isalpha() and len(code) == 4
            else "https://www.nps.gov/subjects/aviation/unmanned-aircraft.htm"
        )
        contact = {
            "url": "https://www.nps.gov/subjects/aviation/unmanned-aircraft.htm",
            "application_url": app_url,
            "application_url_is_fallback": False,
        }
        content_hash = hashlib.sha256(f"{zone_id}:{full_name}".encode("utf-8")).hexdigest()[:16]

        zones.append({
            "zone_id": zone_id,
            "jurisdiction": "US",
            "category": "national_park",
            "effect": "prohibited",
            "effect_rank": 100,
            "effect_raw": "NPS_UAS_PROHIBITED",
            "effect_mapping_id": "us_nps_36cfr15",
            "effect_conditions": "Launching, landing, or operating unmanned aircraft from or on NPS lands/waters is prohibited (36 CFR § 1.5).",
            "geometry_source": "official",
            "confidence": "high",
            "derivation_json": None,
            "name_original": full_name,
            "text_original": "National Park Service Policy Memorandum 14-05 / 36 CFR § 1.5 prohibits launching, landing, or operating unmanned aircraft on NPS lands and waters without a written permit.",
            "legal_basis": "36 CFR § 1.5 (NPS Policy Memorandum 14-05)",
            "authority": "U.S. National Park Service (NPS)",
            "contact_json": json.dumps(contact, ensure_ascii=False),
            "tz": "America/New_York",
            "permanent": 1,
            "valid_from_utc": None,
            "valid_to_utc": None,
            "schedules_json": None,
            "source_id": source_id,
            "source_url": source_cfg.get("url"),
            "source_eff_date": eff_date,
            "retrieved_at_utc": now_utc,
            "license": "Public Domain (U.S. Government Work)",
            "attribution": "Source: U.S. National Park Service (Public Domain)",
            "content_hash": content_hash,
            "superseded_by": None,
            "volumes": [{
                "volume_id": f"{zone_id}:v0",
                "kind": "multipolygon",
                "multipolygon": mp,
                "floor_m": 0.0,
                "floor_datum": "SFC",
                "floor_raw": "SFC",
                "ceil_m": None,
                "ceil_datum": "UNL",
                "ceil_raw": "UNL",
                "vertical_confidence": "high",
                "drone_relevant": 1,
            }],
        })

    return zones


def parse_germany_dipul(repo_root: Path) -> List[Dict[str, Any]]:
    """Parse BMDV / DFS dipul official GeoJSON layers (CC BY-ND 4.0)."""
    de_dir = repo_root / "data/raw/de"
    layer_rules = {
        "flugbeschraenkungsgebiete.geojson": ("prohibited_airspace", "prohibited", 100),
        "flughaefen.geojson": ("airport_vicinity", "prohibited", 100),
        "flugplaetze.geojson": ("airport_vicinity", "authorization", 80),
        "kontrollzonen.geojson": ("airport_vicinity", "authorization", 80),
        "militaerische_anlagen.geojson": ("military_fortress", "prohibited", 100),
        "nationalparks.geojson": ("national_park", "prohibited", 100),
        "temporaere_betriebseinschraenkungen.geojson": ("temporary_restriction", "prohibited", 100),
    }
    now_utc = int(datetime.now(timezone.utc).timestamp())
    eff_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    zones: List[Dict[str, Any]] = []
    seen_ids: Dict[str, int] = {}

    for fname, (category, effect, rank) in layer_rules.items():
        fpath = de_dir / fname
        if not fpath.exists():
            continue
        doc = json.loads(fpath.read_text(encoding="utf-8"))
        for idx, ft in enumerate(doc.get("features") or []):
            geom = ft.get("geometry")
            if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
                continue
            try:
                mp = normalize_polygon_geometry(geom, max_seg_m=1500.0)
            except Exception:
                continue
            props = ft.get("properties") or {}
            name = str(
                props.get("name")
                or props.get("bezeichnung")
                or props.get("type_code")
                or f"{fname.replace('.geojson', '')}_{idx}"
            ).strip()
            base_id = f"{fname.replace('.geojson', '')}:{props.get('external_reference') or props.get('id') or idx}"
            cnt = seen_ids.get(base_id, 0) + 1
            seen_ids[base_id] = cnt
            zone_id = f"de_dipul_wfs:{base_id}" if cnt == 1 else f"de_dipul_wfs:{base_id}#{cnt}"

            contact = {
                "url": "https://maptool-dipul.dfs.de/",
                "application_url": "https://www.dipul.de/",
                "application_url_is_fallback": True,
            }
            content_hash = hashlib.sha256(f"{zone_id}:{name}".encode("utf-8")).hexdigest()[:16]
            zones.append({
                "zone_id": zone_id,
                "jurisdiction": "DE",
                "category": category,
                "effect": effect,
                "effect_rank": rank,
                "effect_raw": props.get("type_code") or fname.replace(".geojson", ""),
                "effect_mapping_id": f"de_{fname.replace('.geojson', '')}",
                "effect_conditions": "BMDV / DFS dipul official UAS geographical zone.",
                "geometry_source": "official",
                "confidence": "high",
                "derivation_json": None,
                "name_original": name,
                "text_original": str(props.get("legal_ref") or "").strip() or None,
                "legal_basis": "LuftVO § 21h (BMDV / DFS dipul)",
                "authority": "BMDV / DFS Deutsche Flugsicherung",
                "contact_json": json.dumps(contact, ensure_ascii=False),
                "tz": "Europe/Berlin",
                "permanent": 0 if category == "temporary_restriction" else 1,
                "valid_from_utc": None,
                "valid_to_utc": None,
                "schedules_json": None,
                "source_id": "de_dipul_wfs",
                "source_url": "https://www.dipul.de/",
                "source_eff_date": eff_date,
                "retrieved_at_utc": now_utc,
                "license": "CC BY-ND 4.0",
                "attribution": "Source: BMDV / DFS dipul (CC BY-ND 4.0)",
                "content_hash": content_hash,
                "superseded_by": None,
                "volumes": [{
                    "volume_id": f"{zone_id}:v0",
                    "kind": "multipolygon",
                    "multipolygon": mp,
                    "floor_m": 0.0,
                    "floor_datum": "SFC",
                    "floor_raw": "SFC",
                    "ceil_m": None,
                    "ceil_datum": "UNL",
                    "ceil_raw": "UNL",
                    "vertical_confidence": "high",
                    "drone_relevant": 1,
                }],
            })

    return zones
