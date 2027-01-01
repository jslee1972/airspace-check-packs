"""Generate MVT PMTiles from Canonical Zones for MapLibre rendering (Sprint 2)."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from shapely.geometry import mapping

from .geom_codec import WEB_MERCATOR_MAX_LAT, assert_not_world_spanning, orient_multipolygon
from .ed269_adapter import build_tw_guardrail_fixture_zones, load_yaml, parse_ed269_source


def export_zones_to_geojson_seq(zones: List[Dict[str, Any]], out_geojsonl: Path) -> int:
    """Write one GeoJSON feature per volume with RFC 7946 winding; skip unrenderable/world-spanning geometry."""
    count = 0
    skipped: List[str] = []
    with open(out_geojsonl, "w", encoding="utf-8") as f:
        for z in zones:
            for v in z["volumes"]:
                mp = v["multipolygon"]
                minx, miny, maxx, maxy = mp.bounds
                if miny >= WEB_MERCATOR_MAX_LAT or maxy <= -WEB_MERCATOR_MAX_LAT:
                    continue  # polar cap: outside the Web Mercator world, nothing to draw
                try:
                    assert_not_world_spanning(mp, z["zone_id"])
                except ValueError as exc:
                    skipped.append(str(exc))
                    continue
                mp = orient_multipolygon(mp)
                feat = {
                    "type": "Feature",
                    "properties": {
                        "zone_id": z["zone_id"],
                        "jurisdiction": z["jurisdiction"],
                        "category": z["category"],
                        "effect": z["effect"],
                        "effect_rank": z["effect_rank"],
                        "geometry_source": z["geometry_source"],
                        "confidence": z["confidence"],
                        "name": z["name_original"],
                        # The app hides temporary zones outside their period.
                        **({} if z.get("permanent", 1) else
                           {k: z[c] for k, c in (("valid_from", "valid_from_utc"), ("valid_to", "valid_to_utc")) if z[c] is not None}),
                    },
                    "geometry": mapping(mp),
                }
                f.write(json.dumps(feat, ensure_ascii=False) + "\n")
                count += 1
    for msg in skipped:
        print(f"[TILES] skipped world-spanning feature: {msg}")
    return count


def build_dev_pmtiles(repo_root: Path) -> Path:
    sources_cfg = load_yaml(repo_root / "config/sources.yaml")
    mapping_cfg = load_yaml(repo_root / "config/effect_mapping.yaml")
    sources_by_id = {s["id"]: s for s in sources_cfg["sources"]}

    from .multi_adapters import parse_sweden_wfs, parse_us_arcgis

    ch_zones = parse_ed269_source(sources_by_id["ch_foca_ed269"], mapping_cfg, repo_root)
    fi_zones = parse_ed269_source(sources_by_id["fi_traficom_ed269"], mapping_cfg, repo_root)
    se_zones = parse_sweden_wfs(repo_root)
    us_zones = parse_us_arcgis(repo_root)
    tw_zones = build_tw_guardrail_fixture_zones()
    all_zones = ch_zones + fi_zones + se_zones + us_zones + tw_zones

    out_pmtiles = repo_root / "dist/dev_packs/airspace_dev_v1.pmtiles"
    out_pmtiles.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        geojsonl = Path(tmp) / "airspace.geojsonl"
        mbtiles = Path(tmp) / "airspace.mbtiles"
        n_feats = export_zones_to_geojson_seq(all_zones, geojsonl)
        print(f"Exported {n_feats} volume features to GeoJSONSeq")

        # Never drop prohibited/authorization features at low zoom
        subprocess.run(
            [
                "tippecanoe",
                "-o", str(mbtiles),
                "-l", "airspace_zones",
                "-Z", "2",
                "-z", "14",
                "--read-parallel",
                "--no-feature-limit",
                "--no-tile-size-limit",
                "--no-tiny-polygon-reduction",
                "--force",
                str(geojsonl),
            ],
            check=True,
        )
        subprocess.run(
            ["pmtiles", "convert", str(mbtiles), str(out_pmtiles)],
            check=True,
        )
    return out_pmtiles


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    out = build_dev_pmtiles(root)
    print(f"Built PMTiles: {out} ({out.stat().st_size} bytes)")
    subprocess.run(["pmtiles", "show", str(out)], check=True)
