"""EUROCAE ED-318 and EU GeoJSON UAS GeoZones adapter.

Supports:
- EUROCAE ED-318 FeatureCollection (e.g. Sweden LFV, Netherlands LVNL, future EASA states)
  - Polygon, MultiPolygon, Point + extent.subType == "Circle", and GeometryCollection
  - Layered vertical limits via geometry.layer.{lower, upper, lowerReference, upperReference, uom}
  - Multilingual name/message arrays (prefers English or local text)
  - zoneAuthority contact + direct application URL extraction
- EU GeoJSON UAS feeds (e.g. Estonia EANS utm.eans.ee/avm/utm/uas.geojson)
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pyproj import Geod
from shapely.geometry import MultiPolygon, Polygon

from .ed269_adapter import (
    convert_altitude,
    extract_authority,
    map_ed269_category,
    resolve_effect,
)
from .geom_codec import normalize_polygon_geometry

_GEOD = Geod(ellps="WGS84")


def _geodesic_circle(lon: float, lat: float, radius_m: float, steps: int = 64) -> MultiPolygon:
    """Build an outward-safe geodesic circle polygon around (lon, lat)."""
    if radius_m <= 0:
        raise ValueError(f"Non-positive circle radius: {radius_m}")
    # Expand slightly by 1 / cos(pi / steps) so the inscribed polygon never under-covers the true circle.
    safe_r = radius_m / math.cos(math.pi / steps)
    ring = []
    for i in range(steps):
        az = (360.0 * i) / steps
        lon2, lat2, _ = _GEOD.fwd(lon, lat, az, safe_r)
        ring.append((lon2, lat2))
    ring.append(ring[0])
    poly = Polygon(ring)
    if not poly.is_valid:
        poly = poly.buffer(0)
    return MultiPolygon([poly]) if isinstance(poly, Polygon) else poly


def _pick_localized_text(val: Any) -> Optional[str]:
    """Extract a human-readable string from an ED-318 localized array or plain string."""
    if val is None:
        return None
    if isinstance(val, str):
        s = val.strip()
        return s or None
    if isinstance(val, list):
        # Prefer English first, otherwise first non-empty entry.
        fallback = None
        for item in val:
            if isinstance(item, dict):
                text = (item.get("text") or item.get("message") or "").strip()
                lang = str(item.get("lang") or item.get("language") or "").lower()
                if text:
                    if lang.startswith("en"):
                        return text
                    if fallback is None:
                        fallback = text
            elif isinstance(item, str) and item.strip():
                if fallback is None:
                    fallback = item.strip()
        return fallback
    return str(val).strip() or None


def _normalize_reasons(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(r).strip().upper().replace(" ", "_") for r in raw if str(r).strip()]
    if isinstance(raw, str):
        return [p.strip().upper().replace(" ", "_") for p in raw.split(",") if p.strip()]
    return [str(raw).strip().upper()]


def _extract_ed318_geometries(geom: dict) -> List[Tuple[MultiPolygon, dict]]:
    """Return list of (MultiPolygon, layer_dict) from an ED-318 or GeoJSON geometry."""
    if not isinstance(geom, dict):
        return []
    gtype = geom.get("type")
    layer = geom.get("layer") if isinstance(geom.get("layer"), dict) else {}

    if gtype == "GeometryCollection":
        out: List[Tuple[MultiPolygon, dict]] = []
        for sub in geom.get("geometries") or []:
            out.extend(_extract_ed318_geometries(sub))
        return out

    if gtype in ("Polygon", "MultiPolygon"):
        try:
            mp = normalize_polygon_geometry(geom, max_seg_m=1000.0)
            return [(mp, layer)]
        except Exception:
            return []

    if gtype == "Point":
        coords = geom.get("coordinates") or []
        extent = geom.get("extent") if isinstance(geom.get("extent"), dict) else {}
        radius = extent.get("radius")
        if len(coords) >= 2 and radius is not None:
            try:
                mp = _geodesic_circle(float(coords[0]), float(coords[1]), float(radius))
                return [(mp, layer)]
            except Exception:
                return []
    return []


def _parse_layer_limits(layer: dict, props: dict) -> Tuple[Optional[float], str, Optional[str], Optional[float], str, Optional[str]]:
    uom = layer.get("uom") or props.get("uom") or "M"
    lower_val = layer.get("lower") if "lower" in layer else props.get("lowerLimit")
    lower_ref = layer.get("lowerReference") or props.get("lowerVerticalReference")
    upper_val = layer.get("upper") if "upper" in layer else props.get("upperLimit")
    upper_ref = layer.get("upperReference") or props.get("upperVerticalReference")

    floor_m, floor_datum, floor_raw = convert_altitude(lower_val, uom, lower_ref, is_upper=False)
    ceil_m, ceil_datum, ceil_raw = convert_altitude(upper_val, uom, upper_ref, is_upper=True)
    return floor_m, floor_datum, floor_raw, ceil_m, ceil_datum, ceil_raw


def parse_ed318_source(
    source_cfg: dict,
    mapping_cfg: dict,
    repo_root: Path,
    max_features: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Parse an ED-318 or EU GeoJSON UAS FeatureCollection into canonical zones."""
    raw_path = repo_root / source_cfg["raw_path"]
    with open(raw_path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    now_utc = int(datetime.now(timezone.utc).timestamp())
    source_id = source_cfg["id"]
    jurisdiction = source_cfg["jurisdiction"]
    tz = source_cfg.get("tz", "UTC")
    license_str = source_cfg.get("license", "unknown")
    attribution = source_cfg.get("attribution", source_cfg.get("publisher", source_id))
    default_app_url = source_cfg.get("default_application_url")

    meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    eff_date = str(
        meta.get("validFrom")
        or meta.get("issued")
        or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    )[:10]

    features = doc.get("features") or []
    if max_features is not None:
        features = features[:max_features]

    zones: List[Dict[str, Any]] = []
    seen_ids: Dict[str, int] = {}

    for idx, ft in enumerate(features):
        if not isinstance(ft, dict):
            continue
        props = ft.get("properties") if isinstance(ft.get("properties"), dict) else {}
        geom = ft.get("geometry")
        geoms = _extract_ed318_geometries(geom)
        if not geoms:
            continue

        # ED-318 uses properties.type ("PROHIBITED", "REQ_AUTHORIZATION", "CONDITIONAL", "NO_RESTRICTION");
        # EU GeoJSON (e.g. Estonia) uses properties.restriction ("REQ_AUTHORISATION", etc.).
        raw_restriction = (
            props.get("restriction")
            or props.get("type")
            or "RESTRICTED"
        )
        raw_restriction = str(raw_restriction).strip().upper()
        # Normalize US/UK spelling for consistent mapping lookup
        if raw_restriction == "REQ_AUTHORIZATION":
            raw_restriction = "REQ_AUTHORISATION"

        effect, effect_rank, effect_conditions, mapping_id = resolve_effect(
            mapping_cfg, source_id, raw_restriction
        )

        reasons = _normalize_reasons(props.get("reason"))
        category = map_ed269_category(reasons, raw_restriction)

        ident = str(props.get("identifier") or props.get("id") or f"feat_{idx}").strip()
        cnt = seen_ids.get(ident, 0) + 1
        seen_ids[ident] = cnt
        zone_id = f"{source_id}:{ident}" if cnt == 1 else f"{source_id}:{ident}#{cnt}"

        name = _pick_localized_text(props.get("name")) or ident
        message = _pick_localized_text(props.get("message"))
        if not message and isinstance(props.get("extendedProperties"), dict):
            message = _pick_localized_text(props["extendedProperties"].get("localizedMessages"))

        authority_name, contact = extract_authority(
            props.get("zoneAuthority"),
            default_application_url=default_app_url,
        )
        authority_name = _pick_localized_text(authority_name) or source_cfg.get("publisher")

        volumes: List[Dict[str, Any]] = []
        for v_idx, (mp, layer) in enumerate(geoms):
            floor_m, floor_datum, floor_raw, ceil_m, ceil_datum, ceil_raw = _parse_layer_limits(
                layer, props
            )
            volumes.append({
                "volume_id": f"{zone_id}:v{v_idx}",
                "kind": "multipolygon",
                "multipolygon": mp,
                "floor_m": floor_m,
                "floor_datum": floor_datum,
                "floor_raw": floor_raw,
                "ceil_m": ceil_m,
                "ceil_datum": ceil_datum,
                "ceil_raw": ceil_raw,
                "vertical_confidence": "high",
                "drone_relevant": 1,
            })

        content_hash = hashlib.sha256(
            f"{zone_id}:{name}:{effect}:{len(volumes)}".encode("utf-8")
        ).hexdigest()[:16]

        zones.append({
            "zone_id": zone_id,
            "jurisdiction": jurisdiction,
            "category": category,
            "effect": effect,
            "effect_rank": effect_rank,
            "effect_raw": raw_restriction,
            "effect_mapping_id": mapping_id,
            "effect_conditions": effect_conditions or (str(props.get("restrictionConditions") or "").strip() or None),
            "geometry_source": source_cfg.get("geometry_source", "official"),
            "confidence": "high",
            "derivation_json": None,
            "name_original": name,
            "text_original": message,
            "legal_basis": source_cfg.get("legal_basis"),
            "authority": authority_name,
            "contact_json": json.dumps(contact, ensure_ascii=False) if contact else None,
            "tz": tz,
            "permanent": 1,
            "valid_from_utc": None,
            "valid_to_utc": None,
            "schedules_json": None,
            "source_id": source_id,
            "source_url": source_cfg.get("url"),
            "source_eff_date": eff_date,
            "retrieved_at_utc": now_utc,
            "license": license_str,
            "attribution": attribution,
            "content_hash": content_hash,
            "superseded_by": None,
            "volumes": volumes,
        })

    return zones
