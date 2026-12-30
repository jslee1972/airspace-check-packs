"""Taiwan 22 Official Fortress Zones reference circles (inferred, Zone 1: 600m + Zone 2: 4,600m).

Uses strictly public geographic place names (mountains, islands, harbors) combined with
statutory concept distances from Fortress Zone Act Art. 3 (Zone 1: 400-600m, Zone 2: +3,000-4,000m).
All records are strictly tagged geometry_source='inferred', confidence='low', effect='suspected_inferred'.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple

from pyproj import Geod
from shapely.geometry import MultiPolygon, Polygon

GEOD = Geod(ellps="WGS84")

# (key, name_zh_en, lon, lat, authority, region_note)
FORTRESS_SITES: List[Tuple[str, str, float, float, str, str]] = [
    # Northern Taiwan (4)
    ("neimushan", "內木山要塞 (Neimushan Fortress)", 121.7270, 25.1585, "國防部陸軍司令部", "基隆市"),
    ("dazhi", "大直要塞 (Dazhi Fortress)", 121.5520, 25.0850, "國防部憲兵指揮部", "臺北市（近年曾公告縮小管制，以國防部最新公告為準）"),
    ("leigongshan", "雷公山要塞 (Leigongshan Fortress)", 121.4040, 25.1340, "國防部陸軍司令部", "新北市八里區（近年曾公告縮小管制，以國防部最新公告為準）"),
    ("kengzikoushan", "坑子口山要塞 (Kengzikoushan Fortress)", 120.9730, 24.8880, "國防部陸軍司令部", "新竹縣"),
    # Eastern Taiwan (2)
    ("meilunshan", "美崙山要塞 (Meilunshan Fortress)", 121.6130, 23.9870, "國防部陸軍司令部", "花蓮縣"),
    ("houzishan", "猴子山要塞 (Houzishan Fortress)", 121.1780, 22.7900, "國防部陸軍司令部", "臺東縣"),
    # Southern Taiwan (3)
    ("dagangshan", "大崗山要塞 (Dagangshan Fortress)", 120.3450, 22.8570, "國防部陸軍司令部", "高雄市"),
    ("wanshoushan", "萬壽山要塞 (Wanshoushan Fortress)", 120.2640, 22.6370, "國防部海軍司令部", "高雄市"),
    ("zuoying", "左營軍港要塞 (Zuoying Naval Base Fortress)", 120.2780, 22.7000, "國防部海軍司令部", "高雄市"),
    # Penghu (1)
    ("gongbeishan", "拱北山要塞 (Gongbeishan Fortress)", 119.6130, 23.5820, "國防部陸軍司令部", "澎湖縣"),
    # Kinmen & Wuqiu (12)
    ("taiwushan", "太武山要塞 (Taiwushan Fortress)", 118.4140, 24.4580, "國防部陸軍司令部", "金門縣"),
    ("longpanshan", "龍蟠山要塞 (Longpanshan Fortress)", 118.4420, 24.4920, "國防部陸軍司令部", "金門縣"),
    ("dadan", "大膽要塞 (Dadan Island Fortress)", 118.1670, 24.3910, "國防部陸軍司令部", "金門縣"),
    ("erdan", "二膽要塞 (Erdan Island Fortress)", 118.1630, 24.3800, "國防部陸軍司令部", "金門縣"),
    ("fuxingyu", "復興嶼要塞 (Fuxingyu Fortress)", 118.2150, 24.3990, "國防部陸軍司令部", "金門縣"),
    ("menghuyu", "猛虎嶼要塞 (Menghuyu Fortress)", 118.1940, 24.3910, "國防部陸軍司令部", "金門縣"),
    ("shiyu", "獅嶼要塞 (Shiyu Fortress)", 118.2240, 24.4550, "國防部陸軍司令部", "金門縣"),
    ("dongding", "東碇島要塞 (Dongding Island Fortress)", 118.2340, 24.1610, "國防部陸軍司令部", "金門縣"),
    ("houyu", "后嶼要塞 (Houyu Fortress)", 118.4230, 24.5350, "國防部陸軍司令部", "金門縣"),
    ("caoyu", "草嶼要塞 (Caoyu Fortress)", 118.4750, 24.5130, "國防部陸軍司令部", "金門縣"),
    ("beiding", "北碇要塞 (Beiding Island Fortress)", 118.5020, 24.4280, "國防部陸軍司令部", "金門縣"),
    ("wuqiu", "烏坵鄉要塞 (Wuqiu Fortress)", 119.4520, 24.9910, "海軍陸戰隊烏坵守備大隊", "金門縣烏坵鄉"),
]


def _geodesic_circle_polygon(lon: float, lat: float, radius_m: float, vertices: int = 48) -> MultiPolygon:
    """Build an outer-circumscribed geodesic circle polygon on WGS84 (never undersized)."""
    # Circumscribe regular polygon so every edge stays >= radius_m from center
    outer_r = radius_m / math.cos(math.pi / vertices)
    pts = []
    for i in range(vertices):
        az = (360.0 * i) / vertices
        elon, elat, _ = GEOD.fwd(lon, lat, az, outer_r)
        pts.append((round(elon, 6), round(elat, 6)))
    pts.append(pts[0])
    return MultiPolygon([Polygon(pts)])


def build_tw_fortress_reference_zones() -> List[Dict[str, Any]]:
    """Generate 44 inferred reference circles (Zone 1: 600m, Zone 2: 4,600m) for all 22 Taiwan fortresses."""
    now_utc = int(datetime.now(timezone.utc).timestamp())
    zones: List[Dict[str, Any]] = []

    for key, name, lon, lat, authority, region_note in FORTRESS_SITES:
        for zone_num, radius_m, label_zh, label_en, rule_note in [
            (
                1,
                600.0,
                "第一區示意（半徑 600m）",
                "Zone 1 Ref (600m)",
                "《要塞堡壘地帶法》第3、4、9、13條：第一區（約400–600m）非受國防部特別命令不得攝影、測量，違者處1年以上7年以下徒刑並得沒收航空器。",
            ),
            (
                2,
                4600.0,
                "第二區示意（半徑 4.6km）",
                "Zone 2 Ref (4.6km)",
                "《要塞堡壘地帶法》第3、5條：第二區（第一區外再加3,000–4,000m）未經要塞司令許可不得攝影、測量。",
            ),
        ]:
            mp = _geodesic_circle_polygon(lon, lat, radius_m)
            zone_id = f"tw_mnd_fortress_ref:{key}:z{zone_num}"
            full_name = f"{name} — {label_zh}"
            text = (
                f"【參考示意範圍，非官方地籍界線】{region_note}。"
                f"{rule_note} 實際界線請以國防部最新公告為準。"
            )
            contact = {
                "url": "https://www.mnd.gov.tw/",
                "application_url": "https://www.mnd.gov.tw/",
                "application_url_is_fallback": True,
            }
            zones.append({
                "zone_id": zone_id,
                "jurisdiction": "TW",
                "category": "military_fortress",
                "effect": "suspected_inferred",
                "effect_rank": 40,
                "effect_raw": f"FORTRESS_ZONE_{zone_num}_REF",
                "effect_mapping_id": "tw_mnd_fortress_inferred",
                "effect_conditions": f"{label_en}: Suspected fortress reference circle (non-official). Verify with MND before flying.",
                "geometry_source": "inferred",
                "confidence": "low",
                "derivation_json": json.dumps({
                    "rule_id": f"tw_fortress_art3_z{zone_num}",
                    "params": {"center_lon": lon, "center_lat": lat, "radius_m": radius_m},
                    "legal_basis": "要塞堡壘地帶法第3條 (Fortress Zone Act Art. 3)",
                }, ensure_ascii=False),
                "name_original": full_name,
                "text_original": text,
                "legal_basis": "要塞堡壘地帶法第3、4、5、9、13條",
                "authority": authority,
                "contact_json": json.dumps(contact, ensure_ascii=False),
                "tz": "Asia/Taipei",
                "permanent": 1,
                "valid_from_utc": None,
                "valid_to_utc": None,
                "schedules_json": None,
                "source_id": "tw_mnd_fortress_ref",
                "source_url": "https://law.moj.gov.tw/LawClass/LawAll.aspx?pcode=F0070001",
                "source_eff_date": "2026-12-29",
                "retrieved_at_utc": now_utc,
                "license": "Public Statutory Reference (Non-official)",
                "attribution": "要塞堡壘地帶法 22 處公開地名示意參考（非國防部官方界線）",
                "content_hash": hashlib.sha256(f"{zone_id}:{lon}:{lat}:{radius_m}".encode()).hexdigest()[:16],
                "superseded_by": None,
                "volumes": [{
                    "volume_id": f"{zone_id}:v0",
                    "kind": "multipolygon",
                    "multipolygon": mp,
                    "floor_m": 0.0,
                    "floor_datum": "SFC",
                    "floor_raw": "0 M SFC",
                    "ceil_m": None,
                    "ceil_datum": "UNL",
                    "ceil_raw": "UNL",
                    "vertical_confidence": "low",
                    "drone_relevant": True,
                }],
            })
    return zones
