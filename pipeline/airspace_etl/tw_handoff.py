"""Taiwan zones built on a host that can reach the government sites, handed to the signing run as one file.

Host:   python -m airspace_etl.tw_handoff --out /path/tw.json.gz     (no signing key, no GitHub token)
Signer: auto_update --tw-handoff tw.json.gz --baseline <published>
A missing, damaged or old file leaves the published Taiwan pack as it is.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import time
from pathlib import Path
from typing import Any, Dict

from shapely import wkt

FORMAT = 1
MAX_AGE = 3 * 86400
FILES = ("standing.json", "announcements.json", "review.json", "fingerprint.txt")
REQUIRED = ("national_park", "airport_vicinity", "prohibited_airspace")


def write(path: Path, doc: Dict[str, Any]) -> None:
    """Readers see the old file or the new one, never a half-written one."""
    zones = [{**z, "volumes": [{**v, "multipolygon": v["multipolygon"].wkt} for v in z["volumes"]]} for z in doc["zones"]]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump({**doc, "zones": zones}, f, ensure_ascii=False)
    os.replace(tmp, path)


def load(path: Path, now: int) -> Dict[str, Any]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        doc = json.load(f)
    if doc.get("format") != FORMAT:
        raise ValueError("unknown handoff format")
    # The age is that of the last successful check, not of the file.
    if not 0 <= now - doc["checked_utc"] <= MAX_AGE:
        raise ValueError(f"last successful check is {(now - doc['checked_utc']) / 86400:.1f} days old")
    missing = [c for c in REQUIRED if not any(z["category"] == c for z in doc["zones"])]
    if missing or set(doc["files"]) != set(FILES):
        raise ValueError(f"incomplete handoff: {missing}")
    for z in doc["zones"]:
        for v in z["volumes"]:
            v["multipolygon"] = wkt.loads(v["multipolygon"])
    doc["completeness"] = [tuple(r) for r in doc["completeness"]]
    doc["waivers"] = [tuple(r) for r in doc["waivers"]]
    return doc


def export(repo_root: Path, out: Path) -> Dict[str, int]:
    from . import auto_update as au
    from .tw_ann_build import fingerprint

    now = int(time.time())
    src = next(x for x in au.load_yaml(repo_root / "config/sources.yaml")["sources"] if x["id"] == "global_ourairports")
    au._download_validated(src["url"], repo_root / src["raw_path"], au._is_airports_csv)
    au._fetch_tw_airports(repo_root)
    au._fetch_tw_announcements(repo_root, now)
    zones, completeness, waivers = au.taiwan_pack(repo_root, now)
    gov = next(r for r in completeness if r[1] == "prohibited_airspace")
    if gov[6] != "tw_gov_announcements":
        raise SystemExit("announcements were not built; the previous handoff stays")
    announced = [z for z in zones if z["zone_id"].startswith(("tw_ann:", "tw_evt:"))]
    data = repo_root / "data/tw"
    (data / "fingerprint.txt").write_text(fingerprint(announced), "utf-8")
    doc = {"format": FORMAT, "generated_utc": now, "checked_utc": gov[7], "zones": zones, "completeness": completeness,
           "waivers": waivers, "files": {n: (data / n).read_text("utf-8") for n in FILES}}
    have = {z["category"] for z in zones}
    if not set(REQUIRED) <= have:
        raise SystemExit(f"missing categories {set(REQUIRED) - have}; the previous handoff stays")
    write(out, doc)
    counts: Dict[str, int] = {}
    for z in zones:
        counts[z["category"]] = counts.get(z["category"], 0) + 1
    return counts


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    counts = export(Path(__file__).resolve().parents[2], args.out)
    print(time.strftime("%F %T"), "handoff written:", counts)


if __name__ == "__main__":
    main()
