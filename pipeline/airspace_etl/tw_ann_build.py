"""Turn the collected Taiwan announcements into map zones, `tw_announcements.json` and a review list.

Rules: the newest standing table of each county replaces the older one; a table that reads much worse than the
published one never replaces it; events come from their own notices with a start and an end; whatever is incomplete
goes to review and is never drawn. An expired notice removes only its own zone.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from shapely.geometry import MultiPolygon, mapping, shape
from shapely.ops import unary_union

from . import tw_ann_parse as P
from .extra_adapters import _volume, _zone
from .tw_ann_collect import COUNTIES, RAW_DIR, is_event, record_county, wanted_records

SOURCE_ID = "tw_gov_announcements"
STATE = "data/tw/standing.json"  # last good standing table per county, kept in the repository
OUT = "data/tw/announcements.json"
REVIEW = "data/tw/review.json"
LICENSE = "政府公告 (著作權法第9條)"
LEGAL = "民用航空法第99條之13第2項 (Civil Aviation Act Art. 99-13)"
CEIL_M = 121.9  # the tables cover heights up to 400 ft above ground
RANK = {"prohibited": 100, "authorization": 80, "conditional": 60}
_COORD_DOC = re.compile(r"座標|禁限航區|禁航|附件|區域表|區域、|範圍")
_COVER = re.compile(r"函\.pdf$")


def _sha(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def _iso(ts: Optional[int]) -> Optional[str]:
    return datetime.fromtimestamp(ts, P.TPE).isoformat() if ts is not None else None


def _file(root: Path, a: Dict[str, Any]) -> Optional[Path]:
    hit = list((root / "files").glob(f"{a.get('sha256', '-')}.*"))
    return hit[0] if hit else None


# ---------------------------------------------------------------- parsing with a cache per file


def _parse_standing(path: str) -> Dict[str, Any]:
    try:
        rows, how = P.standing_rows(Path(path))
    except Exception as exc:
        return {"how": "error", "error": f"{type(exc).__name__}: {exc}"[:200], "rows": []}
    return {"how": how, "rows": [{**r, "geometry": mapping(r["geometry"]) if r["geometry"] is not None else None} for r in rows]}


def _parse_event(path: str) -> Dict[str, Any]:
    try:
        g, issues, text = P.event_area(Path(path))
    except Exception as exc:
        return {"geometry": None, "issues": [f"無法讀取：{type(exc).__name__}"], "text": ""}
    return {"geometry": mapping(g) if g is not None else None, "issues": issues, "text": text[:6000]}


def _cached(root: Path, jobs: List[Tuple[str, Path]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    cache = root / "parsed"
    cache.mkdir(parents=True, exist_ok=True)
    version = hashlib.sha256(Path(P.__file__).read_bytes()).hexdigest()[:12]
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    todo = []
    for kind, path in dict.fromkeys(jobs):
        f = cache / f"{kind}-{path.stem}-{version}.json"
        if f.exists():
            out[(kind, path.stem)] = json.loads(f.read_text("utf-8"))
        else:
            todo.append((kind, path, f))
    if todo:
        with ProcessPoolExecutor(max_workers=4) as ex:
            futs = [(k, p, f, ex.submit(_parse_standing if k == "table" else _parse_event, str(p))) for k, p, f in todo]
            for k, p, f, fut in futs:
                out[(k, p.stem)] = fut.result()
                f.write_text(json.dumps(out[(k, p.stem)], ensure_ascii=False), "utf-8")
    return out


# ---------------------------------------------------------------- county outlines (sanity check only)


def load_counties(repo_root: Path) -> Dict[str, Any]:
    doc = json.loads((repo_root / "config/tw_counties.geojson").read_text("utf-8"))
    return {f["properties"]["county"]: shape(f["geometry"]) for f in doc["features"]}


def misplaced(geom: MultiPolygon, county: str, counties: Dict[str, Any]) -> Optional[str]:
    """Typing errors usually throw a vertex far away. Zones may straddle a border, so only clear misses count."""
    c = counties.get(county)
    if c is None:
        return None
    # The sea around a county is its water: compare with a 12 nmi (0.2 degree) margin.
    if not geom.intersects(c.buffer(0.02)):
        return f"範圍不在{county}內" if not geom.within(c.buffer(0.2)) else None
    if not geom.within(c.buffer(0.2)):
        return f"有頂點遠離{county}"
    return None


# ---------------------------------------------------------------- standing county tables


def _meta(root: Path, rec: Dict[str, Any], text: str = "") -> Dict[str, Optional[str]]:
    body = rec.get("body") or text
    if not P.issue_date(body):
        for a in rec.get("attachments", []):
            f = _file(root, a)
            if f and f.suffix == ".pdf" and _COVER.search(a["name"]):
                try:
                    body = P.pdf_text(f, 2)
                except Exception:
                    continue
                break
    return {"no": P.issue_no(body), "date": P.issue_date(body) or rec.get("published"), "body": body}


def _pick_table(root: Path, rec: Dict[str, Any], parsed: Dict) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], List[str]]:
    """The attachment with the most usable rows, and remarks when two copies of the table disagree."""
    best, best_a, seen = None, None, []
    for a in rec.get("attachments", []):
        got = parsed.get(("table", a.get("sha256", "-")))
        if not got or not got["rows"]:
            continue
        ok = sum(r["geometry"] is not None and not r["issues"] for r in got["rows"])
        seen.append((a["name"], len(got["rows"]), ok))
        if best is None or (ok, got["how"] in ("ods", "xlsx")) > best[:2]:
            best, best_a = (ok, got["how"] in ("ods", "xlsx"), got), a
    notes = [f"附件筆數不一致：{seen}"] if len({n for _, n, _ in seen}) > 1 else []
    return (best[2] if best else None), best_a, notes


def effective_from(text: str) -> Optional[int]:
    """Start of 「自115年12月22日起生效」 as epoch seconds, Asia/Taipei."""
    m = re.search(r"自(?:民國|中華民國)?(\d{2,3})年(\d{1,2})月(\d{1,2})日(?:零時|0時)?起?生效", re.sub(r"\s+", "", text or ""))
    return P._epoch(int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3)), 0, 0) if m else None


def standing_tables(repo_root: Path, records: Dict[str, Any], parsed: Dict, now: int, counties: Dict[str, Any],
                    review: List[Dict[str, Any]]) -> Dict[str, Any]:
    root = repo_root / RAW_DIR
    state_path = repo_root / STATE
    state = json.loads(state_path.read_text("utf-8")) if state_path.exists() else {}
    per: Dict[str, List[str]] = {}
    for key in wanted_records(records):
        county = record_county(records[key])
        if county and not is_event(records[key]["title"]):
            per.setdefault(county, []).append(key)
    for county, keys in per.items():
        donors: Dict[str, List[Dict[str, Any]]] = {}
        for k in keys:
            for a in records[k].get("attachments", []):
                for r in (parsed.get(("table", a.get("sha256", "-"))) or {"rows": []})["rows"]:
                    if r["geometry"] and not r["issues"]:
                        donors.setdefault(re.sub(r"\s+", "", r["name"]), []).append({**r, "from": records[k]["url"]})
        metas = {k: _meta(root, records[k]) for k in keys}
        # Newest first. Lists are in that order already; pages of single notices are placed by their date.
        dates, last = {}, "9999-12-31"
        for k in sorted(keys, key=lambda k: (k.startswith("page:"), records[k].get("order", 0))):
            # An undated notice is as new as the one listed right above it.
            dates[k] = metas[k]["date"] or (last if not k.startswith("page:") else "")
            last = dates[k] if not k.startswith("page:") else last
        keys = sorted(dates, key=lambda k: dates[k], reverse=True)
        # A table that is announced but not yet in force must not replace the current one.
        later = [k for k in keys if (effective_from(records[k]["title"]) or effective_from(metas[k]["body"]) or 0) > now]
        for k in later:
            review.append({"county": county, "kind": "standing", "title": records[k]["title"], "url": records[k]["url"],
                           "reason": "已公告但尚未生效，生效後自動換用"})
        keys = [k for k in keys if k not in later]
        if not keys:
            continue
        prev = state.get(county)
        key, table, att, notes = keys[0], None, None, []
        for k in keys:
            table, att, notes = _pick_table(root, records[k], parsed)
            if table:
                key = k
                break
        rec = records[key]
        newest = records[keys[0]]
        if table is None or (prev and (prev.get("published_at") or "") > (dates[key] or "")):
            review.append({"county": county, "kind": "standing", "title": newest["title"], "url": newest["url"],
                           "reason": "最新公告沒有可讀取的座標表" + ("，沿用上一版" if prev else "")})
            continue
        older = key != keys[0] and dates[key] < dates[keys[0]]
        if older:
            notes = notes + [f"{dates[keys[0]]} 的新公告沒有可讀取的座標表，暫用 {dates[key]} 版"]
        if "新增" in records[key]["title"]:
            # 「新增及修正」 lists only the changed zones; the earlier full table still holds for all others.
            at = keys.index(key)
            base = next((t for t in (_pick_table(root, records[k], parsed)[0] for k in keys[at + 1:])
                         if t and len(t["rows"]) > 2 * len(table["rows"])), None)
            number = lambda r: re.sub(r"\s+", "", r["name"])
            if base:
                changed = {(re.match(r"\D+\d+(-\d+)?", number(r)) or re.match(".*", number(r))).group() for r in table["rows"]}
                kept = [r for r in base["rows"] if (re.match(r"\D+\d+(-\d+)?", number(r)) or re.match(".*", number(r))).group() not in changed]
                table = {**table, "rows": table["rows"] + kept}
            else:
                notes = notes + ["這是增修公告，尚未取得原有的完整座標表"]
        rows, bad = [], 0
        for r in table["rows"]:
            why, donor = list(r["issues"]), None
            if why == [P.CUT]:
                donor = next((d for d in donors.get(re.sub(r"\s+", "", r["name"]), [])
                              if P.completes(r["vertices"], d["vertices"])), None)
                if donor:
                    r, why = {**r, "geometry": donor["geometry"]}, []
            g = shape(r["geometry"]) if r["geometry"] else None
            if g is not None:
                far = misplaced(g, county, counties)
                if far:
                    why.append(far)
            usable = g is not None and not why
            bad += not usable
            rows.append({"item": r["item"], "name": r["name"], "condition": r["condition"], "issues": why,
                         "geometry": r["geometry"] if usable else None,
                         **({"outline_from": donor["from"]} if donor and usable else {})})
        good = sum(r["geometry"] is not None for r in rows)
        if prev and good < 0.7 * sum(r["geometry"] is not None for r in prev["rows"]):
            review.append({"county": county, "kind": "standing", "title": rec["title"], "url": rec["url"],
                           "reason": f"新表可用區域只有 {good} 筆，遠少於上一版，沿用上一版"})
            continue
        m = metas[key]
        state[county] = {"older_than": dates[keys[0]] if older else None, "key": key, "title": rec["title"], "url": rec["url"], "attachment": att["name"],
                         "attachment_url": att["url"], "sha256": att["sha256"], "announcement_no": m["no"],
                         "published_at": m["date"], "read_as": table["how"], "notes": notes, "parsed_utc": now, "rows": rows}
    for county, s in state.items():
        for n in s["notes"]:
            review.append({"county": county, "kind": "standing", "title": s["title"], "url": s["url"], "reason": n})
        for r in s["rows"]:
            if r["geometry"] is None:
                review.append({"county": county, "kind": "zone", "title": r["name"] or f"項次 {r['item']}", "url": s["url"],
                               "reason": "；".join(r["issues"]) or "無座標"})
    for county in COUNTIES:
        if county not in state:
            review.append({"county": county, "kind": "standing", "title": county, "url": "", "reason": "尚未取得常態禁限航區表"})
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), "utf-8")
    return state


# ---------------------------------------------------------------- event notices


def _iou(a: Any, b: Any) -> float:
    u = a.union(b).area
    return a.intersection(b).area / u if u else 0.0


def _agree(a: List, b: List) -> Optional[List]:
    """One period from two readings: equal, or whole days in one and the hours of those days in the other."""
    if a == b or not b:
        return a
    if not a:
        return b
    whole = lambda ws: all(t is None or (t + 8 * 3600) % 86400 == 0 for w in ws for t in w)
    for days, hours in ((a, b), (b, a)):
        inside = lambda h, d: d[0] <= h[0] and (d[1] is None or (h[1] is not None and h[1] <= d[1]))
        if whole(days) and not whole(hours) and all(any(inside(h, d) for d in days) for h in hours) \
                and all(any(inside(h, d) for h in hours) for d in days):
            return hours
    return None


def events(repo_root: Path, records: Dict[str, Any], parsed: Dict, counties: Dict[str, Any]) -> List[Dict[str, Any]]:
    root = repo_root / RAW_DIR
    out: List[Dict[str, Any]] = []
    for key in wanted_records(records):
        rec = records[key]
        if not is_event(rec["title"]) and not key.startswith("caa:"):
            continue
        reads = []
        for a in rec.get("attachments", []):
            got = parsed.get(("event", a.get("sha256", "-")))
            if got:
                reads.append((a, got))
        m = _meta(root, rec)
        wins = P.notice_windows(m["body"]) if m["body"] else []
        said = m["body"] if wins else ""
        clash = False
        if not m["body"] or not wins:
            for _, got in reads:
                both = _agree(wins, P.notice_windows(got["text"]))
                clash |= both is None
                if both and not wins:
                    said = got["text"]
                wins = both or wins
        issues: List[str] = []
        if not wins:
            issues.append("沒有可確認的起訖時間")
        elif P.unread_dates(said, wins):
            issues.append("公告另有未能判讀的管制時間：" + "、".join(P.unread_dates(said, wins)))
        if clash:
            issues.append("不同附件的起訖時間不一致")
        good = [(a, shape(g["geometry"])) for a, g in reads if g["geometry"] and not g["issues"]]
        geom = None
        if good:
            geom = good[0][1]
            if any(_iou(geom, g) < 0.9 for _, g in good[1:]):
                issues.append("不同附件的座標範圍不一致")
        else:
            issues.append("；".join(dict.fromkeys(i for _, g in reads for i in g["issues"])) or "沒有可讀取的附件")
        county = record_county(rec)
        if geom is not None and county and misplaced(geom, county, counties):
            issues.append(misplaced(geom, county, counties))
        mm = re.search(r"主旨[:：](.*?)(?=依據[:：]|公告事項)", re.sub(r"\s+", "", m["body"] or ""))
        out.append({
            "key": key, "title": (mm.group(1).strip("。") if mm else rec["title"]), "county": county,
            "announcement_no": m["no"], "published_at": m["date"], "windows": wins, "hours": P.daily_hours(said), "geometry": geom, "issues": issues,
            "sources": [{"name": rec.get("source"), "url": rec["url"]}],
            "attachments": [{"name": a["name"], "url": a["url"], "sha256": a.get("sha256")} for a in rec.get("attachments", [])],
            "checked_copies": len(good), "revision": bool(re.search(r"修正|更正|更新", rec["title"])),
            "revoked": bool(re.search(r"廢止|取消|撤銷", rec["title"])),
        })
    return _merge(out)


def _event_name(title: str) -> str:
    t = re.sub(r"\s+", "", title).replace("台", "臺")
    m = re.search(r"[「『“《](.+?)[」』”》]", t)
    t = m.group(1) if m else t
    t = re.split(r"禁止|活動", t)[0]
    return re.sub(r"^.*?政府(交通局|交通處)?(新增|修正|更新)*(公告)?(修正)?|轉知|新增|公告|[「」『』“”《》\s\-–—]", "", t) or t


def _merge(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Same authority + number, or same county with the same event name or the same period and area, is one notice."""
    out: List[Dict[str, Any]] = []
    for it in sorted(items, key=lambda x: (x["published_at"] or "", x["key"]), reverse=True):
        twin = None
        for o in out:
            if o["county"] != it["county"]:
                continue
            same_no = o["announcement_no"] and o["announcement_no"] == it["announcement_no"]
            a, b = _event_name(o["title"]), _event_name(it["title"])
            same_name = len(min(a, b, key=len)) >= 4 and (a in b or b in a)
            same_area = (o["windows"] and o["windows"] == it["windows"] and o["geometry"] is not None
                         and it["geometry"] is not None and _iou(o["geometry"], it["geometry"]) > 0.9)
            if same_no or same_name or same_area:
                twin = o
                break
        if twin is None:
            out.append(it)
            continue
        twin["sources"] += it["sources"]
        have = {a["sha256"] for a in twin["attachments"]}
        twin["attachments"] += [a for a in it["attachments"] if a["sha256"] not in have]
        if twin["revision"] and not it["revision"]:
            twin.setdefault("supersedes", []).append(it["announcement_no"] or it["key"])
            continue  # the older text must not fill gaps in its correction
        if twin["geometry"] is None and it["geometry"] is not None and not [i for i in it["issues"] if "時間" not in i]:
            twin["geometry"], twin["checked_copies"] = it["geometry"], it["checked_copies"]
            twin["issues"] = [i for i in twin["issues"] if "時間" in i]
        elif twin["geometry"] is not None and it["geometry"] is not None:
            if _iou(twin["geometry"], it["geometry"]) < 0.9:
                twin["issues"].append("兩個來源的座標範圍不一致")
            else:
                twin["checked_copies"] += it["checked_copies"]
        if twin.get("hours") != it.get("hours") and twin["windows"] and it["windows"]:
            twin["hours"] = []  # only one copy names daily hours: keep the ban all day
        elif not twin["windows"]:
            twin["hours"] = it.get("hours")
        both = _agree(twin["windows"], it["windows"])
        if both is None:
            twin["issues"].append("兩個來源的起訖時間不一致")
        elif both and not twin["windows"]:
            twin["windows"] = both
            twin["issues"] = [i for i in twin["issues"] if "起訖時間" not in i]
        else:
            twin["windows"] = both
        twin["announcement_no"] = twin["announcement_no"] or it["announcement_no"]
    return out


def event_status(e: Dict[str, Any], now: int) -> str:
    if e["revoked"]:
        return "revoked"
    if e["windows"] and all(b is not None and b <= now for _, b in e["windows"]):
        return "expired"
    if e["issues"]:
        return "pending_review"
    return "active" if any(a <= now and (b is None or now < b) for a, b in e["windows"]) else "scheduled"


# ---------------------------------------------------------------- output


def _standing_zones(state: Dict[str, Any], now: int) -> List[Dict[str, Any]]:
    zones, used = [], set()
    for county in COUNTIES:
        s = state.get(county)
        if not s:
            continue
        for r in s["rows"]:
            if not r["geometry"]:
                continue
            g = shape(r["geometry"])
            zid = f"tw_ann:{_sha(county, r['name'])[:10]}"
            if zid in used:
                zid = f"tw_ann:{_sha(county, r['name'], g.wkt)[:10]}"
            if zid in used:
                continue  # the same row printed twice
            used.add(zid)
            eff = P.effect_of(r["condition"])
            no = f" {s['announcement_no']}" if s["announcement_no"] else ""
            zones.append(_zone(
                zid, "TW", "prohibited_airspace" if eff == "prohibited" else "restricted_airspace", eff, RANK[eff],
                name=r["name"] or f"{county} 項次{r['item']}", source_id=SOURCE_ID, source_url=s["url"], license_=LICENSE,
                attribution=f"{county}政府公告{no}，" + (f"{s['older_than']} 另有較新公告，" if s.get("older_than") else "")
                + "以主管機關最新公告為準", tz="Asia/Taipei",
                volumes=[_volume(zid, 0, g, ceil_m=CEIL_M, ceil_datum="AGL", ceil_raw="400 ft")],
                effect_raw=re.sub(r"\s+", "", r["condition"])[:40] or None, mapping_id=f"tw_county_{eff}",
                conditions=None, text=r["condition"] or "公告表未載明管理事項，請洽主管機關。",
                legal_basis=LEGAL, authority=f"{county}政府", eff_date=s["published_at"], retrieved=s["parsed_utc"]))
    return zones


def _event_zones(evs: List[Dict[str, Any]], now: int) -> List[Dict[str, Any]]:
    zones = []
    for e in evs:
        if event_status(e, now) not in ("active", "scheduled"):
            continue
        for i, (a, b) in enumerate(e["windows"]):
            if b is not None and b <= now:
                continue
            zid = f"tw_evt:{e['key'].replace(':', '_')}:{i}"
            z = _zone(
                zid, "TW", "temporary_restriction", "prohibited", 100, name=_event_name(e["title"]), source_id=SOURCE_ID,
                source_url=e["sources"][0]["url"], license_=LICENSE,
                attribution=f"{e['county']}政府公告 {e['announcement_no'] or ''}".strip() + "，以主管機關最新公告為準",
                tz="Asia/Taipei", volumes=[_volume(zid, 0, e["geometry"], ceil_m=CEIL_M, ceil_datum="AGL", ceil_raw="400 ft")],
                effect_raw="臨時禁止遙控無人機飛航活動", mapping_id="tw_event", text=e["title"], legal_basis=LEGAL,
                authority=f"{e['county']}政府", eff_date=e["published_at"], retrieved=now)
            z.update(permanent=0, valid_from_utc=a, valid_to_utc=b,
                     schedules_json=json.dumps(e["hours"]) if e.get("hours") else None)
            zones.append(z)
    return zones


def _notify(lines: List[str]) -> None:
    """LINE Messaging API push; silent unless both variables are set (LINE Notify was shut down in 2025)."""
    token, to = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN"), os.environ.get("LINE_TO")
    if not lines:
        return
    print("[TW-ANN] changes:\n  " + "\n  ".join(lines))
    if not (token and to):
        return
    body = json.dumps({"to": to, "messages": [{"type": "text", "text": "\n".join(lines)[:4800]}]}).encode()
    req = urllib.request.Request("https://api.line.me/v2/bot/message/push", data=body,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=20).close()
    except Exception as exc:
        print(f"[WARN] LINE notification failed: {type(exc).__name__}")


def build(repo_root: Path, now: int) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """(zones, summary). Writes data/tw/{standing,announcements,review}.json."""
    root = repo_root / RAW_DIR
    idx_path = root / "index.json"
    idx = json.loads(idx_path.read_text("utf-8")) if idx_path.exists() else {"records": {}, "sources": {}}
    records = idx["records"]
    counties = load_counties(repo_root)
    jobs = []
    for key in wanted_records(records):
        rec = records[key]
        event = is_event(rec["title"]) or key.startswith("caa:")
        for a in rec.get("attachments", []):
            f = _file(root, a)
            if not f or _COVER.search(a["name"]) or "申請書" in a["name"]:
                continue
            if event or f.suffix in (".pdf", ".ods", ".xlsx"):
                jobs.append(("event" if event else "table", f))
    parsed = _cached(root, jobs)

    review: List[Dict[str, Any]] = []
    state = standing_tables(repo_root, records, parsed, now, counties, review)
    evs = events(repo_root, records, parsed, counties)
    zones = _standing_zones(state, now) + _event_zones(evs, now)

    items = []
    for county, s in state.items():
        items.append({
            "id": f"standing:{county}", "name": f"{county}遙控無人機禁止或限制區域", "country_code": "TW", "region": county,
            "authority": f"{county}政府", "announcement_no": s["announcement_no"], "published_at": s["published_at"],
            "valid_from": None, "valid_until": None, "timezone": "Asia/Taipei", "is_temporary": False,
            "zones": sum(r["geometry"] is not None for r in s["rows"]), "zones_in_review": sum(r["geometry"] is None for r in s["rows"]),
            "lower_altitude": 0, "upper_altitude": 400, "altitude_reference": "ft AGL", "legal_basis": LEGAL,
            "source_url": s["url"], "attachment_urls": [s["attachment_url"]], "content_hash": s["sha256"],
            "last_verified_at": _iso(now), "validation_status": "parsed", "status": "active"})
    for e in evs:
        st = event_status(e, now)
        items.append({
            "id": e["key"], "name": _event_name(e["title"]), "country_code": "TW", "region": e["county"],
            "authority": f"{e['county']}政府" if e["county"] else None, "announcement_no": e["announcement_no"],
            "published_at": e["published_at"],
            "valid_from": _iso(min(a for a, _ in e["windows"])) if e["windows"] else None,
            "valid_until": _iso(max(b for _, b in e["windows"])) if e["windows"] and all(b for _, b in e["windows"]) else None,
            "schedule": [[_iso(a), _iso(b)] for a, b in e["windows"]], "daily_hours": e.get("hours") or [], "timezone": "Asia/Taipei",
            "restriction_type": "prohibited", "is_temporary": True,
            "geometry": mapping(e["geometry"]) if e["geometry"] is not None and st != "pending_review" else None,
            "lower_altitude": 0, "upper_altitude": 400, "altitude_reference": "ft AGL", "reason": e["title"],
            "legal_basis": LEGAL, "source_url": e["sources"][0]["url"], "republished_at": [s["url"] for s in e["sources"][1:]],
            "attachment_urls": [a["url"] for a in e["attachments"]],
            "content_hash": _sha(*sorted(a["sha256"] or "" for a in e["attachments"])), "supersedes": e.get("supersedes", []),
            "last_verified_at": _iso(now), "checked_copies": e["checked_copies"],
            "validation_status": "pending_review" if e["issues"] else "parsed", "issues": e["issues"], "status": st})
        if st == "pending_review":
            review.append({"county": e["county"], "kind": "event", "title": _event_name(e["title"]),
                           "url": e["sources"][0]["url"], "reason": "；".join(e["issues"]),
                           "valid_until": items[-1]["valid_until"]})
    sources = {k: {x: y for x, y in v.items() if x not in ("titles",)} for k, v in idx["sources"].items()}
    for sid, s in sources.items():
        for t in s.get("new_titles", []):
            review.append({"county": None, "kind": "watch", "title": t, "url": s["url"], "reason": f"{s['name']}出現新標題，請確認是否已收錄"})

    out_path = repo_root / OUT
    old = json.loads(out_path.read_text("utf-8")) if out_path.exists() else {"announcements": []}
    before = {a["id"]: (a["content_hash"], a["status"]) for a in old["announcements"]}
    label = {"active": "生效", "scheduled": "未生效", "expired": "到期", "revoked": "撤銷", "pending_review": "待審核"}
    changes = [f"[{label[a['status']]}] {a['region']} {a['name']}" for a in items
               if before and before.get(a["id"]) != (a["content_hash"], a["status"])]
    changes += [f"[來源失敗] {s['name']}：{s['error']}" for k, s in sources.items()
                if s.get("error") and not old.get("sources", {}).get(k, {}).get("error")]
    changes += [f"[長期未更新] {s['name']}" for s in sources.values()
                if 3 * 86400 < now - s.get("last_success_utc", now) <= 4 * 86400]
    _notify(changes)

    dump = lambda o: json.dumps(o, ensure_ascii=False, indent=1)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(dump({"generated_at": _iso(now), "sources": sources, "announcements": items,
                              "not_collected": ["NOTAM（aiss.anws.gov.tw 尚無取得授權的介接方式）"]}), "utf-8")
    (repo_root / REVIEW).write_text(dump(review), "utf-8")
    summary = {"standing_zones": sum(z["permanent"] == 1 for z in zones), "event_zones": sum(z["permanent"] == 0 for z in zones),
               "counties": len(state), "review": len(review), "changes": changes,
               # A source that fails keeps its data but must not make it look fresh.
               "checked_utc": min([s.get("last_success_utc") or 0 for s in sources.values() if s["kind"] != "watch"] or [0])}
    return zones, summary


def fingerprint(zones: List[Dict[str, Any]]) -> str:
    """Changes when a zone, its period or its rules change; not with the time of the check."""
    return _sha(*sorted("|".join(map(str, (
        z["zone_id"], z["effect"], z.get("valid_from_utc"), z.get("valid_to_utc"), z.get("schedules_json") or "", z["text_original"],
        _sha(*(v["multipolygon"].wkt for v in z["volumes"]))))) for z in zones))


def main() -> None:
    import argparse
    import time

    ap = argparse.ArgumentParser(description="Collect and read Taiwanese drone-restriction announcements")
    ap.add_argument("--fetch", action="store_true", help="Ask the sources first")
    args = ap.parse_args()
    repo_root = Path(__file__).resolve().parents[2]
    now = int(time.time())
    if args.fetch:
        from .ed269_adapter import load_yaml
        from .tw_ann_collect import collect
        collect(repo_root, load_yaml(repo_root / "config/tw_sources.yaml"), now)
    zones, summary = build(repo_root, now)
    (repo_root / "data/tw/fingerprint.txt").write_text(fingerprint(zones))
    print({k: v for k, v in summary.items() if k != "changes"})


if __name__ == "__main__":
    main()
