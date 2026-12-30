"""ED-269 JSON adapter and Taiwan guardrail test fixture builder."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml
from shapely.geometry import MultiPolygon, Polygon

from .geom_codec import geodesic_circle, normalize_polygon_geometry

FT_TO_M = 0.3048


def load_yaml(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def resolve_effect(
    mapping_cfg: dict, source_id: str, raw_restriction: Optional[str]
) -> Tuple[str, int, Optional[str], str]:
    """Fail-closed effect resolver. Raises ValueError if unmapped."""
    for rule in mapping_cfg.get("rules", []):
        if rule.get("source_id") != source_id:
            continue
        match = rule.get("match", {})
        if match.get("restriction") == raw_restriction:
            out = rule["output"]
            return (
                out["effect"],
                int(out["effect_rank"]),
                out.get("conditions"),
                rule["id"],
            )
    raise ValueError(f"Unmapped restriction value: source={source_id}, restriction={raw_restriction!r}")


def map_ed269_category(reasons: List[str], restriction: Optional[str]) -> str:
    rset = {str(r).upper() for r in (reasons or [])}
    if restriction == "NO_RESTRICTION":
        return "advisory_info"
    if "NATURE" in rset or "ECOLOGY" in rset:
        return "national_park"
    if "MILITARY" in rset or "SECURITY" in rset:
        return "military_fortress"
    if "AIR_TRAFFIC" in rset:
        return "airport_vicinity"
    if restriction == "PROHIBITED":
        return "prohibited_airspace"
    return "restricted_airspace"


def convert_altitude(value: Any, uom: Optional[str], ref: Optional[str], is_upper: bool) -> Tuple[Optional[float], str, Optional[str]]:
    datum = (ref or ("UNL" if is_upper else "SFC")).upper()
    if value is None:
        if is_upper:
            return None, "UNL", None
        return 0.0, "SFC", None
    num = float(value)
    unit = (uom or "M").upper()
    raw_str = f"{num:g} {unit} {datum}"
    if is_upper and num >= 99999:
        return None, "UNL", raw_str
    meters = num * FT_TO_M if unit == "FT" else num
    return round(meters, 2), datum, raw_str


def extract_authority(
    zone_authority: Any, default_application_url: Optional[str] = None
) -> Tuple[Optional[str], Optional[dict]]:
    if not zone_authority:
        if default_application_url:
            return None, {
                "application_url": default_application_url,
                "application_url_is_fallback": True,
            }
        return None, None
    auth_list = zone_authority if isinstance(zone_authority, list) else [zone_authority]
    dict_list = [a for a in auth_list if isinstance(a, dict)]
    if not dict_list:
        return str(auth_list[0]), None
    # Prefer the entry whose purpose is AUTHORIZATION
    primary = next(
        (a for a in dict_list if str(a.get("purpose") or "").upper() == "AUTHORIZATION"),
        dict_list[0],
    )
    name = primary.get("name") or primary.get("service")
    site_url = primary.get("siteURL") or primary.get("url")
    app_url = site_url or default_application_url
    contact = {
        "phone": primary.get("phone"),
        "email": primary.get("email"),
        "url": site_url,
        "application_url": app_url,
        "application_url_is_fallback": bool(app_url and not site_url),
        "interval_before": primary.get("intervalBefore"),
    }
    if not any(v for k, v in contact.items() if k != "application_url_is_fallback"):
        contact = None
    return name, contact


def parse_ed269_source(
    source_cfg: dict,
    mapping_cfg: dict,
    repo_root: Path,
    max_features: Optional[int] = None,
) -> List[Dict[str, Any]]:
    raw_path = repo_root / source_cfg["raw_path"]
    with open(raw_path, "r", encoding="utf-8-sig") as f:
        doc = json.load(f)

    now_utc = int(datetime.now(timezone.utc).timestamp())
    source_id = source_cfg["id"]
    # Mirrors (e.g. SkyCheck) share one rule set across many source ids.
    mapping_source_id = source_cfg.get("mapping_source_id", source_id)
    jurisdiction = source_cfg["jurisdiction"]
    tz = source_cfg.get("tz", "UTC")
    features = doc if isinstance(doc, list) else doc.get("features", [])
    if max_features is not None:
        features = features[:max_features]

    zones: List[Dict[str, Any]] = []
    seen_ids: Dict[str, int] = {}
    skipped_volumes = 0
    for idx, ft in enumerate(features):
        raw_restriction = ft.get("restriction") or "UNKNOWN"
        effect, effect_rank, conditions, mapping_id = resolve_effect(mapping_cfg, mapping_source_id, raw_restriction)
        orig_id = str(ft.get("identifier") or f"idx_{idx}")
        count = seen_ids.get(orig_id, 0) + 1
        seen_ids[orig_id] = count
        unique_id = orig_id if count == 1 else f"{orig_id}#{count}"
        zone_id = f"{source_id}:{unique_id}"
        reasons = ft.get("reason") or []
        category = map_ed269_category(reasons, raw_restriction)
        authority, contact = extract_authority(
            ft.get("zoneAuthority"),
            default_application_url=source_cfg.get("default_application_url"),
        )
        name_original = str(ft.get("name") or orig_id)
        text_original = ft.get("message") or ft.get("restrictionConditions") or ft.get("otherReasonInfo")

        volumes = []
        for g_idx, g in enumerate(ft.get("geometry") or []):
            hp = g.get("horizontalProjection")
            if not hp or hp.get("type") not in ("Polygon", "MultiPolygon", "Circle"):
                continue
            try:
                if hp["type"] == "Circle":
                    lon, lat = hp["center"][:2]
                    mp = geodesic_circle(float(lon), float(lat), float(hp["radius"]))
                else:
                    mp = normalize_polygon_geometry(hp, max_seg_m=1000.0)
            except Exception:
                skipped_volumes += 1
                continue
            uom = g.get("uomDimensions", "M")
            floor_m, floor_datum, floor_raw = convert_altitude(
                g.get("lowerLimit"), uom, g.get("lowerVerticalReference"), is_upper=False
            )
            ceil_m, ceil_datum, ceil_raw = convert_altitude(
                g.get("upperLimit"), uom, g.get("upperVerticalReference"), is_upper=True
            )
            # Conservative drone relevance: only exclude if AGL and floor > 150m
            drone_relevant = not (floor_datum == "AGL" and floor_m is not None and floor_m > 150.0)
            volumes.append({
                "volume_id": f"{zone_id}:v{g_idx}",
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
            })

        if not volumes:
            continue

        content_hash = hashlib.sha256(
            json.dumps({"id": zone_id, "name": name_original, "effect": effect, "vols": len(volumes)}, sort_keys=True).encode()
        ).hexdigest()[:16]

        zones.append({
            "zone_id": zone_id,
            "jurisdiction": jurisdiction,
            "category": category,
            "effect": effect,
            "effect_rank": effect_rank,
            "effect_raw": raw_restriction,
            "effect_mapping_id": mapping_id,
            "effect_conditions": conditions,
            "geometry_source": "official",
            "confidence": "high",
            "derivation_json": None,
            "name_original": name_original,
            "text_original": str(text_original) if text_original else None,
            "legal_basis": None,
            "authority": authority,
            "contact_json": json.dumps(contact, ensure_ascii=False) if contact else None,
            "tz": tz,
            "permanent": 1,
            "valid_from_utc": None,
            "valid_to_utc": None,
            "schedules_json": None,
            "source_id": source_id,
            "source_url": source_cfg.get("url"),
            "source_eff_date": "2026-12-28",
            "retrieved_at_utc": now_utc,
            "license": source_cfg.get("license", "unknown"),
            "attribution": source_cfg.get("attribution", ""),
            "content_hash": content_hash,
            "superseded_by": None,
            "volumes": volumes,
        })

    if skipped_volumes:
        print(f"[WARN] {source_id}: {skipped_volumes} unparseable volume(s) skipped")
    return zones


def build_tw_guardrail_fixture_zones() -> List[Dict[str, Any]]:
    """Build deterministic Taiwan test fixture zones for verifying INV-2 and INV-4 guardrails."""
    now_utc = int(datetime.now(timezone.utc).timestamp())
    # Small synthetic inferred military zone near Zuoying (purely for automated guardrail testing)
    inferred_poly = MultiPolygon([
        Polygon([
            (120.275, 22.695),
            (120.285, 22.695),
            (120.285, 22.705),
            (120.275, 22.705),
            (120.275, 22.695),
        ])
    ])
    # Official test prohibited zone near Songshan Airport
    official_poly = MultiPolygon([
        Polygon([
            (121.545, 25.065),
            (121.560, 25.065),
            (121.560, 25.075),
            (121.545, 25.075),
            (121.545, 25.065),
        ])
    ])
    return [
        {
            "zone_id": "tw_military_inferred_sample:zuoying_ref",
            "jurisdiction": "TW",
            "category": "military_fortress",
            "effect": "suspected_inferred",
            "effect_rank": 40,
            "effect_raw": "INFERRED_MILITARY",
            "effect_mapping_id": "tw_military_inferred",
            "effect_conditions": "Suspected military/fortress zone (inferred, non-official). Verify with authorities.",
            "geometry_source": "inferred",
            "confidence": "low",
            "derivation_json": None,
            "name_original": "Zuoying Reference Military Area (Inferred Fixture)",
            "text_original": "Non-official inferred reference layer for guardrail testing.",
            "legal_basis": "Fortress Zone Act (要塞堡壘地帶法)",
            "authority": "Ministry of National Defense (Reference Only)",
            "contact_json": None,
            "tz": "Asia/Taipei",
            "permanent": 1,
            "valid_from_utc": None,
            "valid_to_utc": None,
            "schedules_json": None,
            "source_id": "tw_military_inferred_sample",
            "source_url": None,
            "source_eff_date": "2026-12-29",
            "retrieved_at_utc": now_utc,
            "license": "ODbL 1.0",
            "attribution": "Inferred reference layer (Non-official)",
            "content_hash": "tw_inferred_0001",
            "superseded_by": None,
            "volumes": [
                {
                    "volume_id": "tw_military_inferred_sample:zuoying_ref:v0",
                    "kind": "multipolygon",
                    "multipolygon": inferred_poly,
                    "floor_m": 0.0,
                    "floor_datum": "SFC",
                    "floor_raw": "0 M SFC",
                    "ceil_m": None,
                    "ceil_datum": "UNL",
                    "ceil_raw": "UNL",
                    "vertical_confidence": "low",
                    "drone_relevant": True,
                }
            ],
        },
        {
            "zone_id": "tw_caa_fixture:songshan_prohibited",
            "jurisdiction": "TW",
            "category": "prohibited_airspace",
            "effect": "prohibited",
            "effect_rank": 100,
            "effect_raw": "PROHIBITED",
            "effect_mapping_id": "tw_fixture_prohibited",
            "effect_conditions": "Airport prohibited zone (test fixture).",
            "geometry_source": "official",
            "confidence": "high",
            "derivation_json": None,
            "name_original": "Taipei Songshan Airport Prohibited Zone (Fixture)",
            "text_original": "Civil Aviation Act Art. 99-13",
            "legal_basis": "Civil Aviation Act Art. 99-13",
            "authority": "Civil Aviation Administration (CAA)",
            "contact_json": json.dumps({"phone": "02-23496284", "email": "drone@mail.caa.gov.tw"}),
            "tz": "Asia/Taipei",
            "permanent": 1,
            "valid_from_utc": None,
            "valid_to_utc": None,
            "schedules_json": None,
            "source_id": "tw_caa_fixture",
            "source_url": "https://drone.caa.gov.tw/",
            "source_eff_date": "2026-12-29",
            "retrieved_at_utc": now_utc,
            "license": "Internal Test Fixture",
            "attribution": "CAA Test Fixture",
            "content_hash": "tw_official_0001",
            "superseded_by": None,
            "volumes": [
                {
                    "volume_id": "tw_caa_fixture:songshan_prohibited:v0",
                    "kind": "multipolygon",
                    "multipolygon": official_poly,
                    "floor_m": 0.0,
                    "floor_datum": "SFC",
                    "floor_raw": "0 M SFC",
                    "ceil_m": None,
                    "ceil_datum": "UNL",
                    "ceil_raw": "UNL",
                    "vertical_confidence": "high",
                    "drone_relevant": True,
                }
            ],
        },
    ]
