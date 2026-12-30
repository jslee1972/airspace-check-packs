"""SkyCheck (mradeck/skycheck-project) ED-269 fallback.

Direct official government feeds always win. SkyCheck mirrors national ED-269 JSON
for extra EU states and is used only:
  * for countries with no direct official source wired up (SKYCHECK_ONLY), or
  * when an official EU feed (OFFICIAL_FALLBACKS) cannot be fetched and no local raw
    file exists / it yields zero zones.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List

from .ed269_adapter import parse_ed269_source

SKYCHECK_RAW_URL = "https://raw.githubusercontent.com/mradeck/skycheck-project/HEAD/data/uas-zones-{cc}.json"
SKYCHECK_MAPPING_ID = "skycheck_ed269"

# No direct official API in sources.yaml -> SkyCheck is the primary source.
SKYCHECK_ONLY = ("at", "be", "bg", "fr", "is", "lu", "ro", "si", "sk")

# Official feed source id per country; SkyCheck is used only if the official feed is unavailable.
OFFICIAL_FALLBACKS = {
    "fi": "fi_traficom_ed269",
    "ee": "ee_eans_geojson",
    "no": "no_caa_ed269",
    "nl": "nl_ienw_ed269",
    "se": "se_lfv_ed318",
}

SECONDS_PER_DAY = 86400


def skycheck_source_cfg(cc: str, by_id: Dict[str, dict]) -> dict:
    """Source config for the SkyCheck mirror of country `cc` (explicit yaml entry or derived)."""
    sid = f"sc_{cc}_ed269"
    if sid in by_id:
        return by_id[sid]
    official = by_id[OFFICIAL_FALLBACKS[cc]]
    publisher = official.get("publisher", official["jurisdiction"])
    return {
        "id": sid,
        "jurisdiction": official["jurisdiction"],
        "publisher": f"{publisher} (via SkyCheck mirror)",
        "raw_path": f"data/raw/skycheck/uas-zones-{cc}.json",
        "url": SKYCHECK_RAW_URL.format(cc=cc),
        "format": "ed269_json",
        "mapping_source_id": SKYCHECK_MAPPING_ID,
        "geometry_source": "official",
        "tz": official.get("tz", "UTC"),
        "default_application_url": official.get("default_application_url"),
        "license": official.get("license", "unknown"),
        "attribution": f"{official.get('attribution', publisher)}; as mirrored by SkyCheck (github.com/mradeck/skycheck-project)",
        "status": "candidate",
    }


def _is_ed269_payload(path: Path) -> bool:
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return False
    feats = doc if isinstance(doc, list) else doc.get("features") if isinstance(doc, dict) else None
    return isinstance(feats, list) and len(feats) > 0


def load_skycheck_zones(
    cc: str,
    by_id: Dict[str, dict],
    mapping_cfg: dict,
    repo_root: Path,
    fetch_live: bool,
    download: Callable[[str, Path], bool],
) -> List[Dict[str, Any]]:
    """Fetch (best effort, cached copy kept on failure) and parse SkyCheck zones. Never raises."""
    cfg = skycheck_source_cfg(cc, by_id)
    raw = repo_root / cfg["raw_path"]
    if fetch_live:
        download(cfg["url"], raw)
    if not raw.exists() or not _is_ed269_payload(raw):
        print(f"[WARN] SkyCheck {cc.upper()}: no usable raw file at {raw}")
        return []
    try:
        zones = parse_ed269_source(cfg, mapping_cfg, repo_root)
    except Exception as exc:  # fail closed: skip the whole country rather than ship a partial pack
        print(f"[WARN] SkyCheck {cc.upper()} skipped: {exc}")
        return []
    print(f"[SKYCHECK] {cc.upper()}: {len(zones)} zones from {cfg['url']}")
    return zones


def skycheck_completeness_rows(cc: str, now_utc: int) -> List[tuple]:
    """Mirror data of unverified freshness: never claims 'complete', so the app will not show a bare all-clear."""
    j = cc.upper()
    sid = f"sc_{cc}_ed269"
    return [
        (j, "prohibited_airspace", 1, "partial", "incomplete", 0, sid, now_utc, 14 * SECONDS_PER_DAY),
        (j, "airport_vicinity", 1, "partial", "incomplete", 0, sid, now_utc, 14 * SECONDS_PER_DAY),
    ]
