"""Keep what is already published for a country whose sources could not be read completely this time.

The update runs on a machine that has only the sources it can download itself. Instead of storing every raw file
(several licences do not clearly allow redistribution), a pack that is missing or clearly smaller than the published
one is replaced by the published, signed one. Its own check dates stay as they were, so the app still sees its age.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import struct
from pathlib import Path
from typing import Any, Dict, List, Optional

from shapely.geometry import MultiPolygon, Polygon

from .geom_codec import E7, geodesic_circle

MIN_KEPT_SHARE = 0.8
# Event bans come and go; their number says nothing about a broken source.
VOLATILE = {"temporary_restriction"}


def category_counts(pack: Path) -> Dict[str, int]:
    db = sqlite3.connect(f"file:{pack}?mode=ro", uri=True)
    try:
        return dict(db.execute("SELECT category, COUNT(*) FROM zone GROUP BY category"))
    finally:
        db.close()


def shrunk(published: Dict[str, int], built: Optional[Dict[str, int]]) -> List[str]:
    """What the new pack lost compared with the published one; empty when it may replace it."""
    if built is None:
        return ["missing"]
    return [f"{c}: {n} -> {built.get(c, 0)}" for c, n in sorted(published.items())
            if c not in VOLATILE and built.get(c, 0) < n * MIN_KEPT_SHARE]


def load_published(folder: Path, verify_key: Any = None) -> Dict[str, Any]:
    """The published manifest, after checking its signature (when the key is the same) and every pack's hash."""
    raw = (folder / "manifest.json").read_bytes()
    if verify_key is not None:
        import base64
        verify_key.verify(raw, base64.b64decode((folder / "manifest.json.sig").read_text()))
    manifest = json.loads(raw)
    for p in manifest["packs"]:
        if hashlib.sha256((folder / p["path"]).read_bytes()).hexdigest() != p["sha256"]:
            raise ValueError(f"published {p['path']} does not match its manifest")
    return manifest


def decode_multipolygon(blob: bytes) -> MultiPolygon:
    version, n = struct.unpack_from("<BH", blob, 0)
    if version != 1:
        raise ValueError(f"unknown geometry version {version}")
    off, polys = 3, []
    for _ in range(n):
        (rings,) = struct.unpack_from("<H", blob, off)
        off += 2
        out = []
        for _ in range(rings):
            count = struct.unpack_from("<iiiiI", blob, off)[4]
            off += 20
            flat = struct.unpack_from(f"<{2 * count}i", blob, off)
            off += 8 * count
            out.append([(flat[i] / E7, flat[i + 1] / E7) for i in range(0, len(flat), 2)])
        polys.append(Polygon(out[0], out[1:]))
    return MultiPolygon(polys)


def zones_for_tiles(pack: Path) -> List[Dict[str, Any]]:
    db = sqlite3.connect(f"file:{pack}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        zones = {r["zone_id"]: {**dict(r), "volumes": []} for r in db.execute("SELECT * FROM zone ORDER BY rowid")}
        for v in db.execute("SELECT zone_id, kind, geom_blob FROM volume ORDER BY vid"):
            mp = (geodesic_circle(*struct.unpack("<ddd", v["geom_blob"])) if v["kind"] == "circle"
                  else decode_multipolygon(v["geom_blob"]))
            zones[v["zone_id"]]["volumes"].append({"multipolygon": mp})
        return list(zones.values())
    finally:
        db.close()


def carry_over(folder: Path, manifest: Dict[str, Any], out_dir: Path, built: List[Dict[str, Any]],
               zones: Dict[str, List[Dict[str, Any]]]) -> List[str]:
    """Replaces lost or shrunken packs in `built`, `zones` and `out_dir` by the published ones; returns what and why."""
    notes = []
    index = {p["pack_id"]: i for i, p in enumerate(built)}
    for p in manifest["packs"]:
        pid, src = p["pack_id"], folder / p["path"]
        new = category_counts(out_dir / built[index[pid]]["path"]) if pid in index else None
        why = shrunk(category_counts(src), new)
        if not why:
            continue
        shutil.copyfile(src, out_dir / p["path"])
        zones[pid] = zones_for_tiles(src)
        if pid in index:
            built[index[pid]] = p
        else:
            built.append(p)
        notes.append(f"{pid} ({'; '.join(why)})")
    return notes
