"""Taipei FIR restricted areas (data.gov.tw/dataset/49021, KML edition 2018-08).

Civil Aviation Act art. 99-13 bans drones inside restricted areas whatever the altitude limits for crewed
aircraft are, so each area is published as prohibited from the ground up.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List

from shapely.geometry import LineString, MultiPolygon
from shapely.ops import polygonize_full, unary_union

from .extra_adapters import _now, _volume, _zone

SOURCE_ID = "tw_caa_49021"
RAW_PATH = "data/raw/tw-restricted/rcr_all.kml"
URL = "https://www.caa.gov.tw/FileAtt.ashx?lang=1&id=5617"
EDITION = "107年8月"
EXPECTED = 29
_K = "{http://www.opengis.net/kml/2.2}"


def read_areas(path: Path) -> Dict[str, MultiPolygon]:
    """Name -> area for every RCR folder; raises when an outline does not close."""
    out: Dict[str, MultiPolygon] = {}
    for folder in ET.parse(path).getroot().iter(_K + "Folder"):
        name = (folder.findtext(_K + "name") or "").strip()
        if not name.startswith("RCR") or name.endswith("點"):
            continue
        lines = [LineString([tuple(map(float, c.split(",")[:2])) for c in (ls.findtext(_K + "coordinates") or "").split()])
                 for pm in folder.findall(_K + "Placemark") for ls in pm.iter(_K + "LineString")]
        if not lines:
            continue
        faces, dangles, _, invalid = polygonize_full(unary_union(lines))
        if not faces.geoms or dangles.geoms or invalid.geoms:
            raise ValueError(f"{name}: outline does not close")
        u = unary_union(list(faces.geoms))
        out[name] = MultiPolygon([u]) if u.geom_type == "Polygon" else u
    if len(out) < EXPECTED:
        raise ValueError(f"{path.name}: {len(out)} restricted areas, expected {EXPECTED}")
    return out


def parse_taiwan_restricted(repo_root: Path) -> List[Dict[str, Any]]:
    now = _now()
    zones = []
    for name, area in read_areas(repo_root / RAW_PATH).items():
        zid = f"{SOURCE_ID}:{name.split('(')[0].lower()}"
        zones.append(_zone(
            zid, "TW", "prohibited_airspace", "prohibited", 100, name=f"{name} 限航區",
            source_id=SOURCE_ID, source_url="https://data.gov.tw/dataset/49021",
            license_="政府資料開放授權條款第1版 (OGDL v1)",
            attribution=f"交通部民用航空局 (data.gov.tw/dataset/49021，{EDITION}版，以民航局最新公告為準)",
            tz="Asia/Taipei", volumes=[_volume(zid, 0, area)], effect_raw="限航區", mapping_id="tw_caa_art99_13",
            conditions="Restricted area: drones are banned. Only government bodies, schools and legal entities can apply.",
            text=f"限航區內禁止從事遙控無人機飛航活動；政府機關（構）、學校或法人可申請同意。民航局{EDITION}版圖資。",
            legal_basis="民用航空法第99條之13第1項 (Civil Aviation Act Art. 99-13)",
            authority="交通部民用航空局 (Taiwan CAA)", eff_date="2018-08-31", retrieved=now))
    return zones
