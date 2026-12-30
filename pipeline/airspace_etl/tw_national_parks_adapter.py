"""Taiwan 10 Official National Parks SHP adapter (data.gov.tw/dataset/174421, Open Government Data License v1)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

import shapefile
from pyproj import CRS, Transformer
from shapely.geometry import MultiPolygon, Polygon, mapping, shape
from shapely.ops import polygonize, transform as shp_transform, unary_union
from shapely.validation import make_valid

from .ed269_adapter import load_yaml, parse_ed269_source
from .geom_codec import normalize_polygon_geometry
from .multi_adapters import parse_sweden_wfs
from .pack_builder import write_sqlite_pack

PARKS_META: List[Tuple[str, str, str, str, List[str]]] = [
    ("kenting", "墾丁國家公園 (Kenting National Park)", "墾丁國家公園管理處", "https://drone.ktnp.gov.tw/ktnp/web/index.html", ["kenting.zip"]),
    ("yushan", "玉山國家公園 (Yushan National Park)", "玉山國家公園管理處", "https://www.gov.tw/News_Content_2_371377", ["yushan.zip"]),
    ("yangmingshan", "陽明山國家公園 (Yangmingshan National Park)", "陽明山國家公園管理處", "https://applyweb.ymsnp.gov.tw/members/index.php?mode=sign_in", ["yangmingshan.zip"]),
    ("taroko", "太魯閣國家公園 (Taroko National Park)", "太魯閣國家公園管理處", "https://www.taroko.gov.tw/ch/titlelist/aerial-photography-application", ["taroko.zip"]),
    ("sheipa", "雪霸國家公園 (Shei-Pa National Park)", "雪霸國家公園管理處", "https://eform.spnp.gov.tw/ap/forms/Dro_New/index.aspx", ["sheipa.zip"]),
    ("kinmen", "金門國家公園 (Kinmen National Park)", "金門國家公園管理處", "https://www.gov.tw/News_Content_2_371377", ["kinmen.zip"]),
    ("dongsha", "東沙環礁國家公園 (Dongsha Atoll National Park)", "海洋國家公園管理處", "https://www.gov.tw/News_Content_2_371377", ["dongsha.zip"]),
    ("penghu", "澎湖南方四島國家公園 (South Penghu Marine National Park)", "海洋國家公園管理處", "https://www.gov.tw/News_Content_2_371377", ["penghu.zip"]),
    ("taijiang", "台江國家公園 (Taijiang National Park)", "台江國家公園管理處", "https://filmaply.tjnp.gov.tw/", ["taijiang_land.zip", "taijiang_sea.zip"]),
    ("shoushan", "壽山國家自然公園 (Shoushan National Nature Park)", "國家自然公園管理處", "https://www.gov.tw/News_Content_2_371377", ["shoushan.zip"]),
]

# Parks with no drone-permit application channel: strictly prohibited.
CLOSED_PARKS = {"dongsha"}


def _load_polygons_from_zip(zip_path: Path, park_key: str) -> List[Polygon]:
    polys: List[Polygon] = []
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(tmp)
        for rar in list(Path(tmp).rglob("*.rar")):
            subprocess.run(["bsdtar", "-xf", str(rar), "-C", str(rar.parent)], check=False)
        shp_files = list(Path(tmp).rglob("*.shp"))
        for shp_file in shp_files:
            prj_file = shp_file.with_suffix(".prj")
            if prj_file.exists():
                try:
                    src_crs = CRS.from_wkt(prj_file.read_text(encoding="utf-8", errors="ignore"))
                except Exception:
                    src_crs = CRS.from_epsg(3825 if park_key in ("kinmen", "penghu") else 3826)
            else:
                src_crs = CRS.from_epsg(3825 if park_key in ("kinmen", "penghu") else 3826)

            transformer = Transformer.from_crs(src_crs, CRS.from_epsg(4326), always_xy=True)
            with open(shp_file, "rb") as shp_fp:
                reader = shapefile.Reader(shp=shp_fp)
                shapes_list = reader.shapes()
            lines_wgs = []
            for s in shapes_list:
                if not s.points:
                    continue
                geom = shape(s.__geo_interface__)
                if geom.is_empty:
                    continue
                if not geom.is_valid:
                    geom = make_valid(geom)
                b = geom.bounds
                if abs(b[0]) <= 180.0 and abs(b[2]) <= 180.0 and abs(b[1]) <= 90.0 and abs(b[3]) <= 90.0:
                    wgs = geom
                else:
                    wgs = shp_transform(transformer.transform, geom)
                if not wgs.is_valid:
                    wgs = make_valid(wgs)
                if isinstance(wgs, Polygon):
                    polys.append(wgs)
                elif isinstance(wgs, MultiPolygon):
                    polys.extend(list(wgs.geoms))
                elif hasattr(wgs, "geoms") and wgs.geom_type == "GeometryCollection":
                    polys.extend([g for g in wgs.geoms if isinstance(g, Polygon) and not g.is_empty])
                else:
                    lines_wgs.append(wgs)
            if lines_wgs:
                polys.extend(list(polygonize(lines_wgs)))
    return polys


def parse_taiwan_national_parks(repo_root: Path) -> List[Dict[str, Any]]:
    zip_dir = repo_root / "data/raw/tw-np/zips"
    now_utc = int(datetime.now(timezone.utc).timestamp())
    zones: List[Dict[str, Any]] = []

    for park_key, park_name, authority, app_url, zip_names in PARKS_META:
        all_polys: List[Polygon] = []
        for zn in zip_names:
            zp = zip_dir / zn
            if zp.exists():
                all_polys.extend(_load_polygons_from_zip(zp, park_key))
        if not all_polys:
            print(f"WARN: no polygons loaded for {park_key}")
            continue

        merged = unary_union(all_polys)
        # Light simplification (~10 m) to keep bundled mobile pack & PMTiles fast while preserving accuracy
        merged = merged.simplify(0.0001, preserve_topology=True)
        if not merged.is_valid:
            merged = make_valid(merged)

        mp = normalize_polygon_geometry(mapping(merged), max_seg_m=1000.0)
        zone_id = f"tw_nps_174421:{park_key}"
        # Parks that accept drone permit applications are authorization zones
        # (apply button shown); strictly closed parks stay prohibited with no
        # application link, so the app never shows both.
        closed = park_key in CLOSED_PARKS
        if closed:
            contact = {}
        else:
            contact = {
                "url": app_url,
                "application_url": app_url,
                "application_url_is_fallback": "gov.tw/News_Content" in app_url,
                "interval_before": "P7D",
            }
        zones.append({
            "zone_id": zone_id,
            "jurisdiction": "TW",
            "category": "national_park",
            "effect": "prohibited" if closed else "authorization",
            "effect_rank": 100 if closed else 80,
            "effect_raw": "NATIONAL_PARK",
            "effect_mapping_id": "tw_nps_national_park",
            "effect_conditions": (
                "東沙環礁國家公園為管制區域，禁止操作遙控無人機。" if closed
                else "國家公園範圍內未經許可禁止操作遙控無人機，請向各管理處確認公告並申請許可。"
            ),
            "geometry_source": "official",
            "confidence": "high",
            "derivation_json": None,
            "name_original": park_name,
            "text_original": f"依國家公園法及{authority}公告辦理空拍申請與管制。",
            "legal_basis": "國家公園法 (National Park Law)",
            "authority": f"內政部國家公園署 {authority}",
            "contact_json": json.dumps(contact, ensure_ascii=False),
            "tz": "Asia/Taipei",
            "permanent": 1,
            "valid_from_utc": None,
            "valid_to_utc": None,
            "schedules_json": None,
            "source_id": "tw_nps_174421",
            "source_url": "https://data.gov.tw/dataset/174421",
            "source_eff_date": "2026-12-29",
            "retrieved_at_utc": now_utc,
            "license": "政府資料開放授權條款第1版 (OGDL v1)",
            "attribution": "內政部國家公園署 (data.gov.tw/dataset/174421)",
            "content_hash": hashlib.sha256(f"{zone_id}:{mp.wkt[:200]}".encode()).hexdigest()[:16],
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
                "vertical_confidence": "high",
                "drone_relevant": True,
            }],
        })
        print(f"PARSED {park_key:13s} bounds={[round(x, 3) for x in mp.bounds]} polys={len(mp.geoms)}")
    return zones


def build_bundled_seed_packs(repo_root: Path) -> None:
    """Build compact, Ed25519-signed seed packs bundled inside app/assets/seed_packs/ for instant out-of-the-box use."""
    import base64
    from datetime import timedelta
    from nacl.signing import SigningKey
    from .tile_builder import export_zones_to_geojson_seq

    sources_cfg = load_yaml(repo_root / "config/sources.yaml")
    mapping_cfg = load_yaml(repo_root / "config/effect_mapping.yaml")
    sources_by_id = {s["id"]: s for s in sources_cfg["sources"]}
    mapping_version = mapping_cfg["mapping_version"]

    out_dir = repo_root / "app/assets/seed_packs"
    out_dir.mkdir(parents=True, exist_ok=True)
    now_utc = int(datetime.now(timezone.utc).timestamp())

    from .tw_fortress_ref import build_tw_fortress_reference_zones

    tw_np_zones = parse_taiwan_national_parks(repo_root)
    tw_fortress_zones = build_tw_fortress_reference_zones()
    tw_zones = tw_np_zones + tw_fortress_zones
    tw_path = out_dir / "tw_np_v1.sqlite"
    tw_sha = write_sqlite_pack(
        tw_path, "tw_np_v1", "TW", mapping_version, tw_zones,
        completeness_rows=[
            ("TW", "national_park", 1, "present", "complete", 0, "tw_nps_174421", now_utc, 30 * 86400),
            ("TW", "prohibited_airspace", 1, "missing", "incomplete", 0, None, now_utc, 7 * 86400),
            ("TW", "military_fortress", 1, "partial", "incomplete", 1, "tw_mnd_fortress_ref", now_utc, 30 * 86400),
        ],
        waiver_rows=[
            ("tw_fortress_waiver", "TW", "military_fortress", 1, "warn.tw_fortress", 0, "categories.military_fortress.completeness=='complete'"),
        ],
    )

    ch_zones = parse_ed269_source(sources_by_id["ch_foca_ed269"], mapping_cfg, repo_root)
    ch_path = out_dir / "ch_pack_v1.sqlite"
    ch_sha = write_sqlite_pack(
        ch_path, "ch_v1", "CH", mapping_version, ch_zones,
        completeness_rows=[
            ("CH", "prohibited_airspace", 1, "present", "complete", 0, "ch_foca_ed269", now_utc, 7 * 86400),
            ("CH", "airport_vicinity", 1, "present", "complete", 0, "ch_foca_ed269", now_utc, 7 * 86400),
            ("CH", "national_park", 1, "present", "complete", 0, "ch_foca_ed269", now_utc, 30 * 86400),
        ],
        waiver_rows=[],
    )

    fi_zones = parse_ed269_source(sources_by_id["fi_traficom_ed269"], mapping_cfg, repo_root)
    fi_path = out_dir / "fi_pack_v1.sqlite"
    fi_sha = write_sqlite_pack(
        fi_path, "fi_v1", "FI", mapping_version, fi_zones,
        completeness_rows=[
            ("FI", "prohibited_airspace", 1, "present", "complete", 0, "fi_traficom_ed269", now_utc, 7 * 86400),
            ("FI", "airport_vicinity", 1, "present", "complete", 0, "fi_traficom_ed269", now_utc, 7 * 86400),
        ],
        waiver_rows=[],
    )

    se_zones = parse_sweden_wfs(repo_root)
    se_path = out_dir / "se_pack_v1.sqlite"
    se_sha = write_sqlite_pack(
        se_path, "se_v1", "SE", mapping_version, se_zones,
        completeness_rows=[
            ("SE", "prohibited_airspace", 1, "present", "complete", 0, "se_lfv_wfs", now_utc, 7 * 86400),
            ("SE", "airport_vicinity", 1, "present", "complete", 0, "se_lfv_wfs", now_utc, 7 * 86400),
        ],
        waiver_rows=[],
    )

    # Compact PMTiles (z2..z13) for bundled app asset
    pmtiles_path = out_dir / "airspace_seed_v1.pmtiles"
    with tempfile.TemporaryDirectory() as tmp:
        geojsonl = Path(tmp) / "seed.geojsonl"
        mbtiles = Path(tmp) / "seed.mbtiles"
        export_zones_to_geojson_seq(tw_zones + ch_zones + fi_zones + se_zones, geojsonl)
        subprocess.run(
            [
                "tippecanoe", "-o", str(mbtiles), "-l", "airspace_zones",
                "-Z", "2", "-z", "13", "--read-parallel",
                "--no-feature-limit", "--no-tile-size-limit",
                "--no-tiny-polygon-reduction", "--force", str(geojsonl),
            ],
            check=True,
        )
        subprocess.run(["pmtiles", "convert", str(mbtiles), str(pmtiles_path)], check=True)

    dev_seed = hashlib.sha256(b"airspace-dev-signing-key-v1").digest()
    sk = SigningKey(dev_seed)
    manifest = {
        "schema_version": 1,
        "key_id": "dev-key-1",
        "generated_at_utc": now_utc,
        "pmtiles": {
            "path": pmtiles_path.name,
            "size": pmtiles_path.stat().st_size,
            "sha256": hashlib.sha256(pmtiles_path.read_bytes()).hexdigest(),
        },
        "packs": [
            {"pack_id": "tw_np_v1", "jurisdiction": "TW", "path": tw_path.name, "size": tw_path.stat().st_size, "sha256": tw_sha, "zones": len(tw_zones)},
            {"pack_id": "ch_v1", "jurisdiction": "CH", "path": ch_path.name, "size": ch_path.stat().st_size, "sha256": ch_sha, "zones": len(ch_zones)},
            {"pack_id": "fi_v1", "jurisdiction": "FI", "path": fi_path.name, "size": fi_path.stat().st_size, "sha256": fi_sha, "zones": len(fi_zones)},
            {"pack_id": "se_v1", "jurisdiction": "SE", "path": se_path.name, "size": se_path.stat().st_size, "sha256": se_sha, "zones": len(se_zones)},
        ],
    }
    manifest_bytes = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")
    (out_dir / "manifest.json").write_bytes(manifest_bytes)
    (out_dir / "manifest.json.sig").write_text(base64.b64encode(sk.sign(manifest_bytes).signature).decode("ascii"))

    ts_obj = {
        "key_id": "dev-key-1",
        "sequence": 3,
        "issued_at_utc": now_utc,
        "expires_at_utc": int((datetime.now(timezone.utc) + timedelta(days=30)).timestamp()),
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
    }
    ts_bytes = json.dumps(ts_obj, indent=2).encode("utf-8")
    (out_dir / "timestamp.json").write_bytes(ts_bytes)
    (out_dir / "timestamp.json.sig").write_text(base64.b64encode(sk.sign(ts_bytes).signature).decode("ascii"))
    print("Built bundled seed packs in", out_dir)


if __name__ == "__main__":
    build_bundled_seed_packs(Path(__file__).resolve().parents[2])
