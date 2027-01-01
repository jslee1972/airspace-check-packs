"""Build SQLite R-Tree query packs, Ed25519 signed manifest/timestamp, and Golden Test Vectors."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from nacl.signing import SigningKey

from .ed269_adapter import build_tw_guardrail_fixture_zones, load_yaml, parse_ed269_source
from .geom_codec import distance_point_to_multipolygon_enu_m, encode_multipolygon_blob

DDL_SQL = """
PRAGMA user_version = 1;

CREATE TABLE pack_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE zone (
  zone_id             TEXT PRIMARY KEY,
  jurisdiction        TEXT NOT NULL,
  category            TEXT NOT NULL,
  effect              TEXT NOT NULL,
  effect_rank         INTEGER NOT NULL,
  effect_raw          TEXT,
  effect_mapping_id   TEXT,
  effect_conditions   TEXT,
  geometry_source     TEXT NOT NULL CHECK (geometry_source IN ('official', 'rule_derived', 'inferred')),
  confidence          TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
  derivation_json     TEXT,
  name_original       TEXT NOT NULL,
  text_original       TEXT,
  legal_basis         TEXT,
  authority           TEXT,
  contact_json        TEXT,
  tz                  TEXT NOT NULL,
  permanent           INTEGER NOT NULL DEFAULT 1,
  valid_from_utc      INTEGER,
  valid_to_utc        INTEGER,
  schedules_json      TEXT,
  source_id           TEXT NOT NULL,
  source_url          TEXT,
  source_eff_date     TEXT,
  retrieved_at_utc    INTEGER NOT NULL,
  license             TEXT NOT NULL,
  attribution         TEXT NOT NULL,
  content_hash        TEXT NOT NULL,
  superseded_by       TEXT
);

CREATE INDEX idx_zone_jurisdiction ON zone(jurisdiction);
CREATE INDEX idx_zone_category ON zone(category);

CREATE TABLE volume (
  vid                 INTEGER PRIMARY KEY AUTOINCREMENT,
  volume_id           TEXT NOT NULL UNIQUE,
  zone_id             TEXT NOT NULL REFERENCES zone(zone_id),
  kind                TEXT NOT NULL CHECK (kind IN ('polygon', 'multipolygon', 'circle')),
  geom_blob           BLOB NOT NULL,
  floor_m             REAL,
  floor_datum         TEXT NOT NULL,
  floor_raw           TEXT,
  ceil_m              REAL,
  ceil_datum          TEXT NOT NULL,
  ceil_raw            TEXT,
  vertical_confidence TEXT NOT NULL DEFAULT 'high',
  drone_relevant      INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX idx_volume_zone_id ON volume(zone_id);

CREATE VIRTUAL TABLE volume_rt USING rtree(
  vid,
  min_lon, max_lon,
  min_lat, max_lat
);

CREATE TABLE jurisdiction_completeness (
  jurisdiction        TEXT NOT NULL,
  category            TEXT NOT NULL,
  required_for_clear  INTEGER NOT NULL DEFAULT 1,
  status              TEXT NOT NULL CHECK (status IN ('present', 'partial', 'missing', 'stale')),
  completeness        TEXT NOT NULL CHECK (completeness IN ('complete', 'incomplete', 'none')),
  locked              INTEGER NOT NULL DEFAULT 0,
  source_id           TEXT,
  checked_at_utc      INTEGER,
  stale_after_sec     INTEGER NOT NULL,
  PRIMARY KEY (jurisdiction, category)
);

CREATE TABLE jurisdiction_waiver (
  waiver_id           TEXT PRIMARY KEY,
  jurisdiction        TEXT NOT NULL,
  category            TEXT NOT NULL,
  allow_clear_result  INTEGER NOT NULL DEFAULT 1,
  banner_i18n_key     TEXT NOT NULL,
  banner_dismissible  INTEGER NOT NULL DEFAULT 0,
  ends_when_expr      TEXT NOT NULL
);

CREATE TABLE i18n_text (
  text_key            TEXT NOT NULL,
  lang                TEXT NOT NULL,
  value               TEXT NOT NULL,
  is_machine_trans    INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (text_key, lang)
);
"""


def _compute_coverage_bboxes(all_bounds: List[tuple], margin_deg: float = 0.05,
                             cell_size: float = 10.0) -> List[List[float]]:
    """Cluster volume bboxes by `cell_size`-deg grid connected components so antimeridian/overseas territories
    never create a single [-180..180] bbox that falsely claims coverage over unrelated countries."""
    if not all_bounds:
        return []
    cells: Dict[tuple, List[tuple]] = {}
    for b in all_bounds:
        cx = int((b[0] + b[2]) * 0.5 // cell_size)
        cy = int((b[1] + b[3]) * 0.5 // cell_size)
        cells.setdefault((cx, cy), []).append(b)

    visited = set()
    bboxes: List[List[float]] = []
    for cell in cells:
        if cell in visited:
            continue
        stack = [cell]
        visited.add(cell)
        cluster_bounds: List[tuple] = []
        while stack:
            cx, cy = stack.pop()
            cluster_bounds.extend(cells[(cx, cy)])
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nb = (cx + dx, cy + dy)
                    if nb in cells and nb not in visited:
                        visited.add(nb)
                        stack.append(nb)
        bboxes.append([
            round(max(-180.0, min(b[0] for b in cluster_bounds) - margin_deg), 6),
            round(max(-90.0, min(b[1] for b in cluster_bounds) - margin_deg), 6),
            round(min(180.0, max(b[2] for b in cluster_bounds) + margin_deg), 6),
            round(min(90.0, max(b[3] for b in cluster_bounds) + margin_deg), 6),
        ])
    bboxes.sort()
    return bboxes


def _checked_date(completeness_rows: List[tuple]) -> Optional[str]:
    """Day (UTC) of the oldest check behind the pack's data; rows without data do not count."""
    checked = [r[7] for r in completeness_rows if r[3] in ("present", "partial", "stale") and r[7]]
    return datetime.fromtimestamp(min(checked), timezone.utc).date().isoformat() if checked else None


def write_sqlite_pack(
    out_path: Path,
    pack_id: str,
    jurisdiction: str,
    mapping_version: str,
    zones: List[Dict[str, Any]],
    completeness_rows: List[tuple],
    waiver_rows: List[tuple],
) -> str:
    if out_path.exists():
        out_path.unlink()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(out_path))
    try:
        conn.executescript(DDL_SQL)
        now_iso = datetime.now(timezone.utc).isoformat()
        all_bounds = [v["multipolygon"].bounds for z in zones for v in z["volumes"]]
        # Smaller cells keep Taiping Island (10 N) from stretching Taiwan's box over Luzon.
        coverage_bboxes = _compute_coverage_bboxes(all_bounds, cell_size=5.0 if jurisdiction == "TW" else 10.0)
        coverage_bboxes_json = json.dumps(coverage_bboxes)
        meta_rows = [
            ("schema_version", "1"),
            ("pack_id", pack_id),
            ("jurisdiction", jurisdiction),
            ("build_time_utc", now_iso),
            ("mapping_version", mapping_version),
            ("data_effective_date", _checked_date(completeness_rows) or now_iso[:10]),
            ("coverage_bboxes", coverage_bboxes_json),
        ]
        # Keep single coverage_bbox only when pack fits in 1 contiguous cluster (never emit a -180..180 bbox)
        if len(coverage_bboxes) == 1:
            b = coverage_bboxes[0]
            meta_rows.append(("coverage_bbox", f"{b[0]:.6f},{b[1]:.6f},{b[2]:.6f},{b[3]:.6f}"))
        content_digest = hashlib.sha256(
            "|".join(sorted(f"{z['zone_id']}:{z['content_hash']}" for z in zones)).encode("utf-8")
        ).hexdigest()
        meta_rows.append(("content_sha256", content_digest))
        conn.executemany("INSERT INTO pack_meta(key, value) VALUES (?, ?)", meta_rows)

        for z in zones:
            conn.execute(
                """
                INSERT INTO zone (
                  zone_id, jurisdiction, category, effect, effect_rank, effect_raw,
                  effect_mapping_id, effect_conditions, geometry_source, confidence,
                  derivation_json, name_original, text_original, legal_basis, authority,
                  contact_json, tz, permanent, valid_from_utc, valid_to_utc, schedules_json,
                  source_id, source_url, source_eff_date, retrieved_at_utc, license,
                  attribution, content_hash, superseded_by
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    z["zone_id"], z["jurisdiction"], z["category"], z["effect"], z["effect_rank"],
                    z["effect_raw"], z["effect_mapping_id"], z["effect_conditions"],
                    z["geometry_source"], z["confidence"], z["derivation_json"],
                    z["name_original"], z["text_original"], z["legal_basis"], z["authority"],
                    z["contact_json"], z["tz"], z["permanent"], z["valid_from_utc"],
                    z["valid_to_utc"], z["schedules_json"], z["source_id"], z["source_url"],
                    z["source_eff_date"], z["retrieved_at_utc"], z["license"], z["attribution"],
                    z["content_hash"], z["superseded_by"],
                ),
            )
            for v in z["volumes"]:
                mp = v["multipolygon"]
                blob = encode_multipolygon_blob(mp)
                minx, miny, maxx, maxy = mp.bounds
                cur = conn.execute(
                    """
                    INSERT INTO volume (
                      volume_id, zone_id, kind, geom_blob, floor_m, floor_datum, floor_raw,
                      ceil_m, ceil_datum, ceil_raw, vertical_confidence, drone_relevant
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        v["volume_id"], z["zone_id"], v["kind"], blob,
                        v["floor_m"], v["floor_datum"], v["floor_raw"],
                        v["ceil_m"], v["ceil_datum"], v["ceil_raw"],
                        v["vertical_confidence"], 1 if v["drone_relevant"] else 0,
                    ),
                )
                vid = cur.lastrowid
                conn.execute(
                    "INSERT INTO volume_rt(vid, min_lon, max_lon, min_lat, max_lat) VALUES (?,?,?,?,?)",
                    (vid, minx, maxx, miny, maxy),
                )

        conn.executemany(
            """
            INSERT INTO jurisdiction_completeness(
              jurisdiction, category, required_for_clear, status, completeness,
              locked, source_id, checked_at_utc, stale_after_sec
            ) VALUES (?,?,?,?,?,?,?,?,?)
            """,
            completeness_rows,
        )
        conn.executemany(
            """
            INSERT INTO jurisdiction_waiver(
              waiver_id, jurisdiction, category, allow_clear_result,
              banner_i18n_key, banner_dismissible, ends_when_expr
            ) VALUES (?,?,?,?,?,?,?)
            """,
            waiver_rows,
        )
        conn.executemany(
            "INSERT INTO i18n_text(text_key, lang, value, is_machine_trans) VALUES (?,?,?,?)",
            [
                ("warn.tw_fortress", "en", "Military fortress zones are not included in this result. Check with the authorities before you fly.", 0),
                ("warn.tw_fortress", "zh_TW", "本結果未包含軍事要塞堡壘範圍，飛行前請自行向主管機關確認。", 0),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    return hashlib.sha256(out_path.read_bytes()).hexdigest()


def evaluate_reference_point(
    zones: List[Dict[str, Any]], lon: float, lat: float, buffer_m: float, planned_alt_agl_m: float
) -> Dict[str, Any]:
    hits = []
    min_dist_m = None
    for z in zones:
        for v in z["volumes"]:
            # Altitude check with AMSL conservative rule
            floor_eff = 0.0 if v["floor_datum"] in ("SFC", "AMSL", "FL", "ELLIPSOID") or v["floor_m"] is None else float(v["floor_m"])
            ceil_eff = float("inf") if v["ceil_datum"] == "UNL" or v["ceil_m"] is None else float(v["ceil_m"])
            if planned_alt_agl_m < floor_eff or 0.0 > ceil_eff:
                continue
            d = distance_point_to_multipolygon_enu_m(lon, lat, v["multipolygon"])
            if min_dist_m is None or d < min_dist_m:
                min_dist_m = d
            if d <= buffer_m:
                hits.append({
                    "zone_id": z["zone_id"],
                    "effect": z["effect"],
                    "effect_rank": z["effect_rank"],
                    "geometry_source": z["geometry_source"],
                    "distance_m": round(d, 2),
                })
                break
    hits.sort(key=lambda h: (-h["effect_rank"], h["zone_id"]))
    return {
        "hit_zone_ids": [h["zone_id"] for h in hits],
        "top_effect": hits[0]["effect"] if hits else None,
        "nearest_distance_m": round(min_dist_m, 2) if min_dist_m is not None else None,
    }


def build_all_dev_packs(repo_root: Path) -> Dict[str, Any]:
    sources_cfg = load_yaml(repo_root / "config/sources.yaml")
    mapping_cfg = load_yaml(repo_root / "config/effect_mapping.yaml")
    sources_by_id = {s["id"]: s for s in sources_cfg["sources"]}
    mapping_version = mapping_cfg["mapping_version"]

    out_dir = repo_root / "dist/dev_packs"
    out_dir.mkdir(parents=True, exist_ok=True)
    now_utc = int(datetime.now(timezone.utc).timestamp())

    # 1. Switzerland (CH)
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

    # 2. Finland (FI)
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

    # 3. Taiwan Guardrail Fixture (TW)
    tw_zones = build_tw_guardrail_fixture_zones()
    tw_path = out_dir / "tw_fixture_v1.sqlite"
    tw_sha = write_sqlite_pack(
        tw_path, "tw_fixture_v1", "TW", mapping_version, tw_zones,
        completeness_rows=[
            ("TW", "prohibited_airspace", 1, "present", "complete", 0, "tw_caa_fixture", now_utc, 7 * 86400),
            ("TW", "national_park", 1, "present", "complete", 0, "tw_caa_fixture", now_utc, 30 * 86400),
            ("TW", "military_fortress", 1, "partial", "incomplete", 1, "tw_military_inferred_sample", now_utc, 30 * 86400),
        ],
        waiver_rows=[
            ("tw_fortress_waiver", "TW", "military_fortress", 1, "warn.tw_fortress", 0, "categories.military_fortress.completeness=='complete'"),
        ],
    )

    # 3b. Sweden (SE, CC BY 4.0) & United States (US, FAA Prohibited + DoD NSR)
    from .multi_adapters import parse_sweden_wfs, parse_us_arcgis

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

    us_zones = parse_us_arcgis(repo_root)
    us_path = out_dir / "us_pack_v1.sqlite"
    us_sha = write_sqlite_pack(
        us_path, "us_v1", "US", mapping_version, us_zones,
        completeness_rows=[
            ("US", "prohibited_airspace", 1, "present", "complete", 0, "us_faa_prohibited", now_utc, 7 * 86400),
            ("US", "military_fortress", 1, "present", "complete", 0, "us_faa_nsr", now_utc, 7 * 86400),
            ("US", "national_park", 0, "missing", "none", 0, None, now_utc, 30 * 86400),
        ],
        waiver_rows=[],
    )

    # 4. Ed25519 dev signing (deterministic dev seed for reproducible S1 verification tests)
    dev_seed = hashlib.sha256(b"airspace-dev-signing-key-v1").digest()
    sk = SigningKey(dev_seed)
    pk_b64 = base64.b64encode(bytes(sk.verify_key)).decode("ascii")

    pmtiles_path = out_dir / "airspace_dev_v1.pmtiles"
    pmtiles_entry = None
    if pmtiles_path.exists():
        pmtiles_entry = {
            "path": pmtiles_path.name,
            "size": pmtiles_path.stat().st_size,
            "sha256": hashlib.sha256(pmtiles_path.read_bytes()).hexdigest(),
        }

    manifest = {
        "schema_version": 1,
        "key_id": "dev-key-1",
        "generated_at_utc": now_utc,
        "pmtiles": pmtiles_entry,
        "packs": [
            {"pack_id": "ch_v1", "jurisdiction": "CH", "path": "ch_pack_v1.sqlite", "size": ch_path.stat().st_size, "sha256": ch_sha, "zones": len(ch_zones)},
            {"pack_id": "fi_v1", "jurisdiction": "FI", "path": "fi_pack_v1.sqlite", "size": fi_path.stat().st_size, "sha256": fi_sha, "zones": len(fi_zones)},
            {"pack_id": "se_v1", "jurisdiction": "SE", "path": "se_pack_v1.sqlite", "size": se_path.stat().st_size, "sha256": se_sha, "zones": len(se_zones)},
            {"pack_id": "us_v1", "jurisdiction": "US", "path": "us_pack_v1.sqlite", "size": us_path.stat().st_size, "sha256": us_sha, "zones": len(us_zones)},
            {"pack_id": "tw_fixture_v1", "jurisdiction": "TW", "path": "tw_fixture_v1.sqlite", "size": tw_path.stat().st_size, "sha256": tw_sha, "zones": len(tw_zones)},
        ],
    }
    manifest_bytes = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")
    (out_dir / "manifest.json").write_bytes(manifest_bytes)
    manifest_sig = sk.sign(manifest_bytes).signature
    (out_dir / "manifest.json.sig").write_text(base64.b64encode(manifest_sig).decode("ascii"), encoding="utf-8")

    ts_obj = {
        "key_id": "dev-key-1",
        "sequence": 1,
        "issued_at_utc": now_utc,
        "expires_at_utc": int((datetime.now(timezone.utc) + timedelta(days=2)).timestamp()),
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
    }
    ts_bytes = json.dumps(ts_obj, indent=2).encode("utf-8")
    (out_dir / "timestamp.json").write_bytes(ts_bytes)
    ts_sig = sk.sign(ts_bytes).signature
    (out_dir / "timestamp.json.sig").write_text(base64.b64encode(ts_sig).decode("ascii"), encoding="utf-8")

    # 5. Golden Test Vectors (language-neutral JSON for Dart S1 engine verification)
    golden = {
        "schema_version": 1,
        "dev_public_key_ed25519_b64": pk_b64,
        "vectors": [
            {
                "id": "ch_zurich_airport_inside",
                "pack": "ch_pack_v1.sqlite",
                "jurisdiction": "CH",
                "lon": 8.5555,
                "lat": 47.4582,
                "buffer_m": 5.0,
                "planned_alt_agl_m": 120.0,
                "expected": evaluate_reference_point(ch_zones, 8.5555, 47.4582, 5.0, 120.0),
            },
            {
                "id": "fi_helsinki_airport_inside",
                "pack": "fi_pack_v1.sqlite",
                "jurisdiction": "FI",
                "lon": 24.9633,
                "lat": 60.3172,
                "buffer_m": 5.0,
                "planned_alt_agl_m": 120.0,
                "expected": evaluate_reference_point(fi_zones, 24.9633, 60.3172, 5.0, 120.0),
            },
            {
                "id": "tw_songshan_official_prohibited",
                "pack": "tw_fixture_v1.sqlite",
                "jurisdiction": "TW",
                "lon": 121.552,
                "lat": 25.070,
                "buffer_m": 5.0,
                "planned_alt_agl_m": 120.0,
                "expected": evaluate_reference_point(tw_zones, 121.552, 25.070, 5.0, 120.0),
                "expected_tier": "prohibited",
                "expect_tw_banner": False,
            },
            {
                "id": "tw_zuoying_inferred_only_inv2",
                "pack": "tw_fixture_v1.sqlite",
                "jurisdiction": "TW",
                "lon": 120.280,
                "lat": 22.700,
                "buffer_m": 5.0,
                "planned_alt_agl_m": 120.0,
                "expected": evaluate_reference_point(tw_zones, 120.280, 22.700, 5.0, 120.0),
                "expected_tier": "suspected_inferred",
                "expect_tw_banner": True,
            },
            {
                "id": "tw_clear_area_must_show_banner_inv4",
                "pack": "tw_fixture_v1.sqlite",
                "jurisdiction": "TW",
                "lon": 121.000,
                "lat": 24.000,
                "buffer_m": 5.0,
                "planned_alt_agl_m": 120.0,
                "expected": evaluate_reference_point(tw_zones, 121.000, 24.000, 5.0, 120.0),
                "expected_tier": "no_restriction_found",
                "expect_tw_banner": True,
            },
        ],
    }
    golden_path = out_dir / "golden_vectors.json"
    golden_path.write_text(json.dumps(golden, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    res = build_all_dev_packs(root)
    print(json.dumps(res, indent=2, ensure_ascii=False))
