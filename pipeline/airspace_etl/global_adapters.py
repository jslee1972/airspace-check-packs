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
