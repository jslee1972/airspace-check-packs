"""Automated multi-country airspace pack updater & Ed25519 release publisher.

Designed to run both locally and in GitHub Actions (weekly cron or manual
workflow_dispatch). Fetches live official government feeds, converts them to
canonical SQLite R-Tree packs + PMTiles, enforces safety/completeness guards,
and signs manifest.json + timestamp.json with an auto-incrementing sequence.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from nacl.signing import SigningKey

from .carry_over import carry_over, load_published
from .ed269_adapter import load_yaml, parse_ed269_source
from .ed318_adapter import parse_ed318_source
from .extra_adapters import (
    DK_LAYERS,
    dk_layer_path,
    dk_layer_query_url,
    parse_ca_parks,
    parse_denmark,
    parse_japan_did,
    parse_ourairports,
    parse_sg_nparks,
    parse_uk_nats,
)
from .global_adapters import parse_us_nps_parks
from .multi_adapters import parse_sweden_wfs, parse_us_arcgis
from .pack_builder import write_sqlite_pack
from .skycheck_fallback import (
    SKYCHECK_ONLY,
    load_skycheck_zones,
    skycheck_completeness_rows,
)
from .tile_builder import export_zones_to_geojson_seq
from .tw_airport_adapter import (
    AIRPORTS as TW_AIRPORTS,
    INDEX_URL as TW_AIRPORT_INDEX,
    RAW_DIR as TW_AIRPORT_DIR,
    assemble_areas,
    parse_taiwan_airports,
    read_index,
)
from . import tw_handoff
from .tw_fortress_ref import build_tw_fortress_reference_zones
from .tw_ann_build import build as build_tw_announcements
from .tw_ann_collect import collect as collect_tw_announcements
from .tw_national_parks_adapter import parse_taiwan_national_parks
from .tw_restricted_adapter import RAW_PATH as TW_RESTRICTED_KML, URL as TW_RESTRICTED_URL, parse_taiwan_restricted

UA = "AirspaceCheckETL/1.0 (+com.jsleex95.drone)"
DEFAULT_DEV_SEED = hashlib.sha256(b"airspace-dev-signing-key-v1").digest()


def _download_file(url: str, dest: Path, timeout: int = 45, total: int = 240) -> bool:
    """`timeout` limits each wait, `total` the whole transfer: a server that trickles must not hold up the update."""
    deadline = time.monotonic() + total
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                print(f"[WARN] {url} -> HTTP {resp.status}")
                return False
            parts = []
            while part := resp.read1(1 << 20):
                parts.append(part)
                if time.monotonic() > deadline:
                    raise TimeoutError(f"still incomplete after {total} s")
            data = b"".join(parts)
            if resp.length:
                raise ValueError(f"connection closed {resp.length} bytes early")
        if len(data) < 64:
            print(f"[WARN] {url} -> suspiciously small payload ({len(data)} bytes)")
            return False
        tmp.write_bytes(data)
        tmp.replace(dest)
        print(f"[FETCH] {dest.name}: {len(data):,} bytes")
        return True
    except Exception as exc:
        print(f"[WARN] Fetch failed for {url}: {exc}")
        if tmp.exists():
            tmp.unlink()
        return False


def _download_validated(url: str, dest: Path, validate: Callable[[Path], bool], timeout: int = 90) -> bool:
    """Download to a side file and replace `dest` only if `validate` accepts it (keeps the cached copy otherwise)."""
    side = dest.with_name(dest.name + ".new")
    if not _download_file(url, side, timeout=timeout):
        return False
    try:
        ok = validate(side)
    except Exception:
        ok = False
    if not ok:
        print(f"[WARN] {url} -> payload failed validation, keeping cached {dest.name}")
        side.unlink(missing_ok=True)
        return False
    side.replace(dest)
    return True


def _is_geojson_with_features(path: Path) -> bool:
    doc = json.loads(path.read_text(encoding="utf-8-sig"))
    return isinstance(doc, dict) and len(doc.get("features") or []) > 0


def _is_geojson_with_features_or_list(path: Path) -> bool:
    doc = json.loads(path.read_text(encoding="utf-8-sig"))
    feats = doc if isinstance(doc, list) else doc.get("features") if isinstance(doc, dict) else None
    return isinstance(feats, list) and len(feats) > 0


def _is_airports_csv(path: Path) -> bool:
    head = path.read_text(encoding="utf-8-sig")[:400]
    return head.startswith('"id","ident","type"') and "latitude_deg" in head


def _fetch_tw_airports(repo_root: Path) -> None:
    """CAA airport areas (data.gov.tw 45701). Only files that are missing or whose index row changed are fetched
    (the server is slow), and a file that does not assemble never replaces the cached one."""
    raw = repo_root / TW_AIRPORT_DIR
    index = raw / "index.csv"
    before = {r["id"]: r for r in read_index(index)} if index.exists() else {}
    fresh = raw / "index.latest.csv"
    if not _download_validated(TW_AIRPORT_INDEX, fresh,
                               lambda p: set(TW_AIRPORTS) <= {r["id"] for r in read_index(p)}):
        return

    def fetch(row: Dict[str, str]) -> bool:
        kml = raw / f"tw_{row['id']}.kml"
        if kml.exists() and before.get(row["id"]) == row:
            return True
        return urlparse(row["路徑"]).hostname == "www.caa.gov.tw" and _download_validated(
            row["路徑"], kml, lambda p: bool(assemble_areas(p, TW_AIRPORTS[row["id"]][2])))

    rows = [r for r in read_index(fresh) if r["id"] in TW_AIRPORTS]
    with ThreadPoolExecutor(max_workers=3) as pool:
        ok = all(list(pool.map(fetch, rows)))
    # Keep the old index until every file matches it, so its edition dates stay true and the rest is retried.
    if ok:
        fresh.replace(index)
    else:
        fresh.unlink(missing_ok=True)


def _discover_ireland_url() -> Optional[str]:
    page = "https://www.iaa.ie/general-aviation/drones/uas-geographic-zones"
    try:
        req = urllib.request.Request(page, headers={"User-Agent": UA})
        html = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", errors="replace")
        m = re.search(r'href="([^"]+\.geojson[^"]*)"', html)
        if not m:
            return None
        url = urljoin(page, m.group(1).replace("&amp;", "&"))
        return url if urlparse(url).hostname == "www.iaa.ie" else None
    except Exception as exc:
        print(f"[WARN] Ireland discovery failed: {exc}")
        return None


def _discover_norway_url() -> Optional[str]:
    try:
        req = urllib.request.Request("https://dronesoner.no/", headers={"User-Agent": UA})
        html = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", errors="replace")
        m = re.search(r"Downloads/NOR_ED269_compliant_geozones_[0-9-]+\.json", html)
        return f"https://dronesoner.no/{m.group(0)}" if m else None
    except Exception as exc:
        print(f"[WARN] Norway discovery failed: {exc}")
        return None


def _verify_sqlite_pack(pack_path: Path, expected_jurisdiction: str) -> int:
    conn = sqlite3.connect(str(pack_path))
    try:
        count = conn.execute("SELECT COUNT(*) FROM zone").fetchone()[0]
        if count <= 0:
            raise ValueError(f"{pack_path.name} has 0 zones")
        if expected_jurisdiction == "TW":
            row = conn.execute(
                "SELECT locked FROM jurisdiction_completeness "
                "WHERE jurisdiction='TW' AND category='military_fortress'"
            ).fetchone()
            if not row or row[0] != 1:
                raise ValueError("INV-4 safety violation: TW military_fortress must stay locked=1")
        return count
    finally:
        conn.close()


def _load_signing_key() -> tuple[str, SigningKey]:
    key_id = os.environ.get("AIRSPACE_SIGNING_KEY_ID", "dev-key-1")
    seed_b64 = os.environ.get("AIRSPACE_SIGNING_KEY_B64")
    if seed_b64:
        return key_id, SigningKey(base64.b64decode(seed_b64))
    return key_id, SigningKey(DEFAULT_DEV_SEED)


def _next_sequence(out_dir: Path, explicit: Optional[int]) -> int:
    if explicit is not None:
        return explicit
    ts_path = out_dir / "timestamp.json"
    if ts_path.exists():
        try:
            prev = json.loads(ts_path.read_text(encoding="utf-8"))
            return int(prev.get("sequence", 0)) + 1
        except Exception:
            pass
    return 4


def _fetch_tw_announcements(repo_root: Path, now_utc: int, skip_collect: bool = False) -> None:
    """Failing sources keep what was collected before; nothing here may stop the other countries."""
    try:
        if not skip_collect:
            collect_tw_announcements(repo_root, load_yaml(repo_root / "config/tw_sources.yaml"), now_utc)
    except Exception as exc:
        print(f"[WARN] TW announcements not refreshed: {type(exc).__name__}: {exc}")
    _download_validated(TW_RESTRICTED_URL, repo_root / TW_RESTRICTED_KML, _is_kml)


def _is_kml(path: Path) -> bool:
    body = path.read_bytes()
    return b"<kml" in body[:4000] and b"</kml>" in body[-200:]


def taiwan_pack(repo_root: Path, now_utc: int) -> tuple[List[Dict[str, Any]], List[tuple], List[tuple]]:
    """(zones, completeness rows, waiver rows): 10 national parks, 17 CAA airports, 22 fortress circles (INV-4 locked)."""
    zones: List[Dict[str, Any]] = []
    try:
        zones.extend(parse_taiwan_national_parks(repo_root))
    except Exception as exc:
        print(f"[WARN] TW national parks skipped: {exc}")
    # 2018 edition and civil airports only, so airport_vicinity never counts as complete.
    airport_row = ("TW", "airport_vicinity", 1, "missing", "none", 0, None, now_utc, 7 * 86400)
    try:
        zones.extend(parse_taiwan_airports(repo_root))
        airport_row = ("TW", "airport_vicinity", 1, "partial", "incomplete", 0, "tw_caa_45701", now_utc, 30 * 86400)
    except Exception as exc:
        print(f"[WARN] TW airports skipped: {exc}")
    # County announcements (standing tables and event bans) and the restricted areas R-xx. Cut-off or unreadable
    # entries stay out of the map (data/tw/review.json) and NOTAMs are not collected, so never "complete".
    gov_row = ("TW", "prohibited_airspace", 1, "missing", "none", 0, None, now_utc, 7 * 86400)
    try:
        restricted = parse_taiwan_restricted(repo_root)
    except Exception as exc:
        print(f"[WARN] TW restricted areas skipped: {exc}")
        restricted = []
    try:
        announced, summary = build_tw_announcements(repo_root, now_utc)
        print(f"[TW-ANN] {summary['standing_zones']} standing, {summary['event_zones']} temporary zones, "
              f"{summary['counties']} counties, {summary['review']} items to review")
    except Exception as exc:
        print(f"[WARN] TW announcements skipped: {type(exc).__name__}: {exc}")
        announced = []
    if announced or restricted:
        zones.extend(restricted)
        zones.extend(announced)
        gov_row = ("TW", "prohibited_airspace", 1, "partial", "incomplete", 0,
                   "tw_gov_announcements" if announced else "tw_caa_restricted",
                   summary["checked_utc"] if announced else now_utc, 7 * 86400)
    zones.extend(build_tw_fortress_reference_zones())
    completeness = [
        ("TW", "national_park", 1, "present", "complete", 0, "tw_nps_official", now_utc, 30 * 86400),
        gov_row,
        airport_row,
        ("TW", "military_fortress", 1, "missing", "none", 1, None, now_utc, 30 * 86400),
    ]
    waivers = [("tw_fortress_waiver", "TW", "military_fortress", 1, "warn.tw_fortress", 0,
                "categories.military_fortress.completeness=='complete'")]
    return zones, completeness, waivers


def run_update(
    repo_root: Path,
    out_dir: Path,
    fetch_live: bool = True,
    sequence: Optional[int] = None,
    build_tiles: bool = True,
    baseline: Optional[Path] = None,
    tw_collected: bool = False,
    tw_handoff_file: Optional[Path] = None,
) -> Dict[str, Any]:
    if tw_handoff_file is not None and baseline is None:
        raise SystemExit("[GUARD] --tw-handoff needs --baseline, or a bad file would drop Taiwan")
    out_dir.mkdir(parents=True, exist_ok=True)
    sources_cfg = load_yaml(repo_root / "config/sources.yaml")
    mapping_cfg = load_yaml(repo_root / "config/effect_mapping.yaml")
    mapping_version = str(mapping_cfg.get("mapping_version", "2026-12-30.1"))
    by_id = {s["id"]: s for s in sources_cfg.get("sources", [])}
    now_utc = int(datetime.now(timezone.utc).timestamp())

    # 1. Fetch fresh live feeds (best-effort per country; fallback to cached raw file if present)
    if fetch_live:
        direct = [by_id[sid] for sid in ("se_lfv_ed318", "ee_eans_geojson", "ch_foca_ed269", "fi_traficom_ed269", "us_nps_parks")
                  if by_id.get(sid, {}).get("url")]
        with ThreadPoolExecutor(5) as ex:
            list(ex.map(lambda cfg: _download_file(cfg["url"], repo_root / cfg["raw_path"]), direct))
        no_url = _discover_norway_url()
        if no_url and "no_caa_ed269" in by_id:
            _download_file(no_url, repo_root / by_id["no_caa_ed269"]["raw_path"])

        # Sequence 7 feeds (cached copy kept if a fetch or its validation fails)
        _download_validated(by_id["global_ourairports"]["url"], repo_root / by_id["global_ourairports"]["raw_path"],
                            _is_airports_csv)
        for key in DK_LAYERS:
            _download_validated(dk_layer_query_url(key), dk_layer_path(repo_root, key), _is_geojson_with_features)
        if tw_handoff_file is None:
            _fetch_tw_airports(repo_root)
            _fetch_tw_announcements(repo_root, now_utc, skip_collect=tw_collected)
        lv = by_id["lv_lgs_ed269"]
        _download_validated(lv["url"], repo_root / lv["raw_path"], _is_geojson_with_features_or_list)
        ie_url = _discover_ireland_url()
        if ie_url:
            _download_validated(ie_url, repo_root / by_id["ie_iaa_geojson"]["raw_path"], _is_geojson_with_features)

    built_packs: List[Dict[str, Any]] = []
    zones_by_pack: Dict[str, List[Dict[str, Any]]] = {}

    def emit_pack(
        pack_id: str,
        filename: str,
        jurisdiction: str,
        zones: List[Dict[str, Any]],
        completeness_rows: List[tuple],
        waiver_rows: Optional[List[tuple]] = None,
    ) -> None:
        if not zones:
            return
        pack_path = out_dir / filename
        sha = write_sqlite_pack(
            pack_path,
            pack_id,
            jurisdiction,
            mapping_version,
            zones,
            completeness_rows=completeness_rows,
            waiver_rows=waiver_rows or [],
        )
        cnt = _verify_sqlite_pack(pack_path, jurisdiction)
        size = pack_path.stat().st_size
        print(f"[PACK] {pack_id} ({jurisdiction}): {cnt} zones, {size:,} bytes")
        built_packs.append({
            "pack_id": pack_id,
            "jurisdiction": jurisdiction,
            "path": pack_path.name,
            "size": size,
            "sha256": sha,
            "zones": cnt,
        })
        zones_by_pack[pack_id] = zones

    # 2. Build packs per jurisdiction
    if tw_handoff_file is None:
        tw_zones, tw_completeness, tw_waivers = taiwan_pack(repo_root, now_utc)
    else:
        try:
            handed = tw_handoff.load(tw_handoff_file, now_utc)
            tw_zones, tw_completeness, tw_waivers = handed["zones"], handed["completeness"], handed["waivers"]
            (repo_root / "data/tw").mkdir(parents=True, exist_ok=True)
            for name, text in handed["files"].items():
                if name in tw_handoff.FILES:
                    (repo_root / "data/tw" / name).write_text(text, "utf-8")
        except Exception as exc:
            # Nothing is emitted, so the guard below keeps the published Taiwan pack.
            print(f"[WARN] TW handoff not used: {type(exc).__name__}: {exc}")
            tw_zones, tw_completeness, tw_waivers = [], [], []
    emit_pack("tw_np_v1", "tw_np_v1.sqlite", "TW", tw_zones, tw_completeness, tw_waivers)

    # Switzerland (FOCA ED-269)
    if (repo_root / by_id["ch_foca_ed269"]["raw_path"]).exists():
        ch_zones = parse_ed269_source(by_id["ch_foca_ed269"], mapping_cfg, repo_root)
        emit_pack(
            "ch_v1",
            "ch_pack_v1.sqlite",
            "CH",
            ch_zones,
            completeness_rows=[
                ("CH", "prohibited_airspace", 1, "present", "complete", 0, "ch_foca_ed269", now_utc, 7 * 86400),
                ("CH", "airport_vicinity", 1, "present", "complete", 0, "ch_foca_ed269", now_utc, 7 * 86400),
                ("CH", "national_park", 1, "present", "complete", 0, "ch_foca_ed269", now_utc, 30 * 86400),
            ],
        )

    def official_or_skycheck(
        cc: str,
        build_official: Callable[[], List[Dict[str, Any]]],
        completeness_rows: List[tuple],
    ) -> None:
        """Direct official feed first; SkyCheck mirror only if it is unavailable or yields no zones."""
        zones: List[Dict[str, Any]] = []
        try:
            zones = build_official()
        except Exception as exc:
            print(f"[WARN] {cc.upper()} official feed failed: {exc}")
        if zones:
            emit_pack(f"{cc}_v1", f"{cc}_pack_v1.sqlite", cc.upper(), zones, completeness_rows)
            return
        print(f"[FALLBACK] {cc.upper()}: no official data, trying SkyCheck uas-zones-{cc}.json")
        sc_zones = load_skycheck_zones(cc, by_id, mapping_cfg, repo_root, fetch_live, _download_file)
        emit_pack(
            f"{cc}_v1", f"{cc}_pack_v1.sqlite", cc.upper(), sc_zones,
            skycheck_completeness_rows(cc, now_utc),
        )

    def raw_exists(source_id: str) -> bool:
        return (repo_root / by_id[source_id]["raw_path"]).exists()

    # Finland (Traficom ED-269)
    official_or_skycheck(
        "fi",
        lambda: parse_ed269_source(by_id["fi_traficom_ed269"], mapping_cfg, repo_root)
        if raw_exists("fi_traficom_ed269") else [],
        [
            ("FI", "prohibited_airspace", 1, "present", "complete", 0, "fi_traficom_ed269", now_utc, 7 * 86400),
            ("FI", "airport_vicinity", 1, "present", "complete", 0, "fi_traficom_ed269", now_utc, 7 * 86400),
        ],
    )

    # Sweden (LFV WFS + LFV ED-318 merged!)
    def build_se() -> List[Dict[str, Any]]:
        zones: List[Dict[str, Any]] = []
        if (repo_root / "data/raw/se").exists():
            zones.extend(parse_sweden_wfs(repo_root))
        if raw_exists("se_lfv_ed318"):
            zones.extend(parse_ed318_source(by_id["se_lfv_ed318"], mapping_cfg, repo_root))
        return zones

    official_or_skycheck(
        "se",
        build_se,
        [
            ("SE", "prohibited_airspace", 1, "present", "complete", 0, "se_lfv_ed318", now_utc, 7 * 86400),
            ("SE", "airport_vicinity", 1, "present", "complete", 0, "se_lfv_wfs", now_utc, 7 * 86400),
        ],
    )

    # Estonia (EANS GeoJSON)
    official_or_skycheck(
        "ee",
        lambda: parse_ed318_source(by_id["ee_eans_geojson"], mapping_cfg, repo_root)
        if raw_exists("ee_eans_geojson") else [],
        [
            ("EE", "prohibited_airspace", 1, "present", "complete", 0, "ee_eans_geojson", now_utc, 7 * 86400),
            ("EE", "airport_vicinity", 1, "present", "complete", 0, "ee_eans_geojson", now_utc, 7 * 86400),
        ],
    )

    # Norway (Luftfartstilsynet ED-269)
    official_or_skycheck(
        "no",
        lambda: parse_ed269_source(by_id["no_caa_ed269"], mapping_cfg, repo_root)
        if raw_exists("no_caa_ed269") else [],
        [
            ("NO", "prohibited_airspace", 1, "present", "complete", 0, "no_caa_ed269", now_utc, 7 * 86400),
            ("NO", "airport_vicinity", 1, "present", "complete", 0, "no_caa_ed269", now_utc, 7 * 86400),
            ("NO", "national_park", 1, "present", "complete", 0, "no_caa_ed269", now_utc, 30 * 86400),
        ],
    )

    # Netherlands (LVNL / IenW ED-269)
    official_or_skycheck(
        "nl",
        lambda: parse_ed269_source(by_id["nl_ienw_ed269"], mapping_cfg, repo_root)
        if raw_exists("nl_ienw_ed269") else [],
        [
            ("NL", "prohibited_airspace", 1, "present", "complete", 0, "nl_ienw_ed269", now_utc, 7 * 86400),
            ("NL", "airport_vicinity", 1, "present", "complete", 0, "nl_ienw_ed269", now_utc, 7 * 86400),
        ],
    )

    # Cyprus (DCA ED-269)
    if (repo_root / by_id["cy_dca_ed269"]["raw_path"]).exists():
        cy_zones = parse_ed269_source(by_id["cy_dca_ed269"], mapping_cfg, repo_root)
        emit_pack(
            "cy_v1",
            "cy_pack_v1.sqlite",
            "CY",
            cy_zones,
            completeness_rows=[
                ("CY", "prohibited_airspace", 1, "present", "complete", 0, "cy_dca_ed269", now_utc, 7 * 86400),
                ("CY", "airport_vicinity", 1, "present", "complete", 0, "cy_dca_ed269", now_utc, 7 * 86400),
            ],
        )

    # Germany (BMDV / DFS dipul — CC BY-ND 4.0 enabled per product owner)
    de_dir = repo_root / "data/raw/de"
    if de_dir.exists():
        from .global_adapters import parse_germany_dipul
        de_zones = parse_germany_dipul(repo_root)
        emit_pack(
            "de_v1",
            "de_pack_v1.sqlite",
            "DE",
            de_zones,
            completeness_rows=[
                ("DE", "prohibited_airspace", 1, "present", "complete", 0, "de_dipul_wfs", now_utc, 7 * 86400),
                ("DE", "airport_vicinity", 1, "present", "complete", 0, "de_dipul_wfs", now_utc, 7 * 86400),
                ("DE", "military_fortress", 1, "present", "complete", 0, "de_dipul_wfs", now_utc, 14 * 86400),
                ("DE", "national_park", 1, "present", "complete", 0, "de_dipul_wfs", now_utc, 30 * 86400),
            ],
        )

    # United States (FAA ADDS Prohibited + NPS National Parks — both Public Domain!)
    us_zones: List[Dict[str, Any]] = []
    if (repo_root / "data/raw/us-prohibited/Prohibited_Areas.geojson").exists():
        us_zones.extend(parse_us_arcgis(repo_root))
    if (repo_root / by_id["us_nps_parks"]["raw_path"]).exists():
        us_zones.extend(parse_us_nps_parks(by_id["us_nps_parks"], repo_root))
    emit_pack(
        "us_v1",
        "us_pack_v1.sqlite",
        "US",
        us_zones,
        completeness_rows=[
            ("US", "prohibited_airspace", 1, "present", "complete", 0, "us_faa_prohibited", now_utc, 14 * 86400),
            ("US", "national_park", 1, "present", "complete", 0, "us_nps_parks", now_utc, 30 * 86400),
            ("US", "airport_vicinity", 1, "missing", "none", 0, None, now_utc, 7 * 86400),
        ],
    )

    # ---- Sequence 7: global airports + Asia-Pacific / UK / CA / DK / LV / IE ----
    def safe(label: str, build: Callable[[], List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
        try:
            return build()
        except Exception as exc:
            print(f"[WARN] {label} skipped: {exc}")
            return []

    # Global airports: rule-derived circles, never complete for anything (no false Grade A).
    if raw_exists("global_ourairports"):
        emit_pack(
            "global_airports_v1", "global_airports_v1.sqlite", "GLOBAL",
            safe("OurAirports", lambda: parse_ourairports(by_id["global_ourairports"], repo_root)),
            completeness_rows=[
                ("GLOBAL", "airport_vicinity", 1, "partial", "incomplete", 0, "global_ourairports", now_utc, 7 * 86400),
                ("GLOBAL", "prohibited_airspace", 1, "missing", "none", 0, None, now_utc, 7 * 86400),
                ("GLOBAL", "military_fortress", 1, "missing", "none", 0, None, now_utc, 7 * 86400),
                ("GLOBAL", "national_park", 1, "missing", "none", 0, None, now_utc, 30 * 86400),
            ],
        )

    # Japan (MLIT DID): only DID is covered, other categories stay missing => never Grade A.
    if raw_exists("jp_mlit_did"):
        emit_pack(
            "jp_v1", "jp_pack_v1.sqlite", "JP",
            safe("JP DID", lambda: parse_japan_did(by_id["jp_mlit_did"], repo_root)),
            completeness_rows=[
                ("JP", "local_government", 1, "present", "complete", 0, "jp_mlit_did", now_utc, 365 * 86400),
                ("JP", "airport_vicinity", 1, "missing", "none", 0, None, now_utc, 7 * 86400),
                ("JP", "prohibited_airspace", 1, "missing", "none", 0, None, now_utc, 7 * 86400),
            ],
        )

    # United Kingdom (NATS ENR 5.1 UAS restrictions)
    if raw_exists("gb_nats_uas"):
        emit_pack(
            "gb_v1", "gb_pack_v1.sqlite", "GB",
            safe("GB NATS", lambda: parse_uk_nats(by_id["gb_nats_uas"], repo_root)),
            completeness_rows=[
                ("GB", "prohibited_airspace", 1, "present", "complete", 0, "gb_nats_uas", now_utc, 30 * 86400),
                ("GB", "airport_vicinity", 1, "present", "complete", 0, "gb_nats_uas", now_utc, 30 * 86400),
            ],
        )

    # Singapore (NParks only)
    if raw_exists("sg_nparks"):
        emit_pack(
            "sg_v1", "sg_pack_v1.sqlite", "SG",
            safe("SG NParks", lambda: parse_sg_nparks(by_id["sg_nparks"], repo_root)),
            completeness_rows=[
                ("SG", "national_park", 1, "present", "complete", 0, "sg_nparks", now_utc, 30 * 86400),
                ("SG", "airport_vicinity", 1, "missing", "none", 0, None, now_utc, 7 * 86400),
                ("SG", "prohibited_airspace", 1, "missing", "none", 0, None, now_utc, 7 * 86400),
            ],
        )

    # Canada (Parks Canada only)
    if raw_exists("ca_parks_canada"):
        emit_pack(
            "ca_v1", "ca_pack_v1.sqlite", "CA",
            safe("CA Parks", lambda: parse_ca_parks(by_id["ca_parks_canada"], repo_root)),
            completeness_rows=[
                ("CA", "national_park", 1, "present", "complete", 0, "ca_parks_canada", now_utc, 30 * 86400),
                ("CA", "airport_vicinity", 1, "missing", "none", 0, None, now_utc, 7 * 86400),
                ("CA", "prohibited_airspace", 1, "missing", "none", 0, None, now_utc, 7 * 86400),
            ],
        )

    # Denmark (Trafikstyrelsen ArcGIS layers)
    emit_pack(
        "dk_v1", "dk_pack_v1.sqlite", "DK",
        safe("DK", lambda: parse_denmark(by_id["dk_trafikstyrelsen_arcgis"], repo_root)),
        completeness_rows=[
            ("DK", "prohibited_airspace", 1, "present", "complete", 0, "dk_trafikstyrelsen_arcgis", now_utc, 14 * 86400),
            ("DK", "airport_vicinity", 1, "present", "complete", 0, "dk_trafikstyrelsen_arcgis", now_utc, 14 * 86400),
            ("DK", "national_park", 1, "present", "complete", 0, "dk_trafikstyrelsen_arcgis", now_utc, 30 * 86400),
        ],
    )

    # Latvia (LGS ED-269) and Ireland (IAA GeoJSON)
    if raw_exists("lv_lgs_ed269"):
        emit_pack(
            "lv_v1", "lv_pack_v1.sqlite", "LV",
            safe("LV", lambda: parse_ed269_source(by_id["lv_lgs_ed269"], mapping_cfg, repo_root)),
            completeness_rows=[
                ("LV", "prohibited_airspace", 1, "present", "complete", 0, "lv_lgs_ed269", now_utc, 7 * 86400),
                ("LV", "airport_vicinity", 1, "present", "complete", 0, "lv_lgs_ed269", now_utc, 7 * 86400),
            ],
        )
    if raw_exists("ie_iaa_geojson"):
        emit_pack(
            "ie_v1", "ie_pack_v1.sqlite", "IE",
            safe("IE", lambda: parse_ed318_source(by_id["ie_iaa_geojson"], mapping_cfg, repo_root)),
            completeness_rows=[
                ("IE", "prohibited_airspace", 1, "present", "complete", 0, "ie_iaa_geojson", now_utc, 7 * 86400),
                ("IE", "airport_vicinity", 1, "present", "complete", 0, "ie_iaa_geojson", now_utc, 7 * 86400),
            ],
        )

    # SkyCheck-only European countries (no direct official API wired up)
    for cc in SKYCHECK_ONLY:
        emit_pack(
            f"{cc}_v1", f"{cc}_pack_v1.sqlite", cc.upper(),
            load_skycheck_zones(cc, by_id, mapping_cfg, repo_root, fetch_live, _download_file),
            skycheck_completeness_rows(cc, now_utc),
        )

    # 3a. Countries whose sources did not answer keep their published pack
    key_id, sk = _load_signing_key()
    published: Optional[Dict[str, Any]] = None
    if baseline is not None:
        published = load_published(baseline, sk.verify_key if key_id != "dev-key-1" else None)
        for note in carry_over(baseline, published, out_dir, built_packs, zones_by_pack):
            print(f"[KEPT] published pack stays: {note}")
        sequence = sequence if sequence is not None else json.loads((baseline / "timestamp.json").read_text())["sequence"] + 1
    all_zones = [z for zs in zones_by_pack.values() for z in zs]

    # 3b. Build PMTiles if requested
    pmtiles_meta = None
    if build_tiles and all_zones:
        pmtiles_path = out_dir / "airspace_seed_v1.pmtiles"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                geojsonl = Path(tmp) / "all.geojsonl"
                mbtiles = Path(tmp) / "all.mbtiles"
                export_zones_to_geojson_seq(all_zones, geojsonl)
                subprocess.run(
                    [
                        "tippecanoe", "-o", str(mbtiles), "-l", "airspace_zones",
                        "-Z", "2", "-z", "10", "--read-parallel",
                        "--no-feature-limit", "--no-tile-size-limit",
                        "--no-tiny-polygon-reduction", "--force", str(geojsonl),
                    ],
                    check=True,
                )
                subprocess.run(["pmtiles", "convert", str(mbtiles), str(pmtiles_path)], check=True)
            pmtiles_meta = {
                "path": pmtiles_path.name,
                "size": pmtiles_path.stat().st_size,
                "sha256": hashlib.sha256(pmtiles_path.read_bytes()).hexdigest(),
            }
            print(f"[PMTILES] {pmtiles_path.name}: {pmtiles_meta['size']:,} bytes")
        except Exception as exc:
            print(f"[WARN] PMTiles build skipped: {exc}")

    if published and published.get("pmtiles") and pmtiles_meta is None:
        raise SystemExit("[GUARD] map tiles were not built; nothing signed, the published packs stay as they are")

    # 4. Sign manifest.json + timestamp.json
    seq = _next_sequence(out_dir, sequence)
    manifest: Dict[str, Any] = {
        "schema_version": 1,
        "key_id": key_id,
        "generated_at_utc": now_utc,
        "packs": built_packs,
    }
    if pmtiles_meta is not None:
        manifest["pmtiles"] = pmtiles_meta
    manifest_bytes = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")
    (out_dir / "manifest.json").write_bytes(manifest_bytes)
    (out_dir / "manifest.json.sig").write_text(
        base64.b64encode(sk.sign(manifest_bytes).signature).decode("ascii")
    )

    ts_obj = {
        "key_id": key_id,
        "sequence": seq,
        "issued_at_utc": now_utc,
        "expires_at_utc": int((datetime.now(timezone.utc) + timedelta(days=30)).timestamp()),
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
    }
    ts_bytes = json.dumps(ts_obj, indent=2).encode("utf-8")
    (out_dir / "timestamp.json").write_bytes(ts_bytes)
    (out_dir / "timestamp.json.sig").write_text(
        base64.b64encode(sk.sign(ts_bytes).signature).decode("ascii")
    )
    print(f"[SIGNED] sequence={seq}, key_id={key_id}, packs={len(built_packs)}")
    return {"sequence": seq, "packs": built_packs, "pmtiles": pmtiles_meta}


def main() -> None:
    parser = argparse.ArgumentParser(description="Automated Airspace Check pack builder")
    parser.add_argument("--out", default="dist/release_packs", help="Output directory")
    parser.add_argument("--no-fetch", action="store_true", help="Skip live HTTP fetches")
    parser.add_argument("--no-tiles", action="store_true", help="Skip PMTiles generation")
    parser.add_argument("--sequence", type=int, default=None, help="Explicit TUF sequence number")
    parser.add_argument("--baseline", type=Path, default=None,
                        help="Folder with the published release; lost or shrunken packs are taken from it")
    parser.add_argument("--tw-collected", action="store_true", help="tw_ann_build --fetch already ran")
    parser.add_argument("--tw-handoff", type=Path, default=None, help="Taiwan zones built by tw_handoff on another host")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[2]
    run_update(
        repo_root=repo_root,
        out_dir=repo_root / args.out,
        fetch_live=not args.no_fetch,
        sequence=args.sequence,
        build_tiles=not args.no_tiles,
        baseline=args.baseline.resolve() if args.baseline else None,
        tw_collected=args.tw_collected,
        tw_handoff_file=args.tw_handoff.resolve() if args.tw_handoff else None,
    )


if __name__ == "__main__":
    main()
