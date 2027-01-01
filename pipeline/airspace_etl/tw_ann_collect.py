"""Collect Taiwan drone-restriction announcements (CAA, Miaoli forwarding list, county pages) with attachments.

Everything lands in data/raw/tw-ann/: `index.json` holds one record per announcement page, `files/<sha256>.<ext>`
the attachments. A source that fails keeps its previous records, so an outage never empties the data.
"""

from __future__ import annotations

import base64
import hashlib
import html
import http.cookiejar
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

UA = "Mozilla/5.0 (compatible; AirspaceCheckETL/1.0)"
RAW_DIR = "data/raw/tw-ann"
DRONE = re.compile(r"無人機")
MIAOLI = "https://www.miaoli.gov.tw/"
CAA = "https://drone.caa.gov.tw"
TOTAL_SECONDS = 600  # one file; Miaoli sends 4-60 KB/s
RETRY_SECONDS = 2
MAX_BYTES = 40_000_000
PER_HOST = 3  # simultaneous requests to one government host

_host_slots: Dict[str, threading.Semaphore] = {}
_slots_lock = threading.Lock()


def _slot(url: str) -> threading.Semaphore:
    with _slots_lock:
        return _host_slots.setdefault(urllib.parse.urlparse(url).hostname or "", threading.Semaphore(PER_HOST))


def get(url: str, opener: Any = None, data: Optional[bytes] = None, timeout: int = 60, tries: int = 2) -> bytes:
    url = urllib.parse.quote(url, safe="%/:=&?~#+!$,;'@()*[]")
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, "X-Requested-With": "XMLHttpRequest"}
                                 if data else {"User-Agent": UA})
    body, size, tag, ranges, failures = b"", None, None, False, 0
    deadline = time.monotonic() + TOTAL_SECONDS
    while True:
        # A connection that broke half-way goes on where it stopped.
        start = len(body) if ranges and size else 0
        body = body[:start]
        req.headers.pop("Range", None)
        req.headers.pop("If-range", None)
        if start:
            req.add_header("Range", f"bytes={start}-")
            if tag:
                req.add_header("If-Range", tag)
        try:
            with _slot(url), (opener.open if opener else urllib.request.urlopen)(req, timeout=timeout) as r:
                if start and r.status == 206:
                    # Another offset or total length means another version of the file.
                    if r.headers.get("Content-Range", "") != f"bytes {start}-{size - 1}/{size}":
                        size = None
                        raise ConnectionError("the file changed during the download")
                else:
                    # Yilan's server offers ranges and then ignores them.
                    ignored = start > 0 and r.status == 200 and not tag
                    body, start = b"", 0
                    n = r.headers.get("Content-Length")
                    size = int(n) if n else None
                    etag = r.headers.get("ETag") or ""
                    tag = etag if etag and not etag.startswith("W/") else None
                    ranges = data is None and r.headers.get("Accept-Ranges") == "bytes" and not ignored
                while len(body) <= MAX_BYTES and (part := r.read1(1 << 20)):
                    body += part
                    if time.monotonic() > deadline:
                        raise TimeoutError("transfer too slow")
            if len(body) > MAX_BYTES:
                raise ValueError("file too large")
            if not body:
                raise ValueError("empty response")
            # An early close looks like a normal end to read1().
            if size is not None and len(body) != size:
                raise ConnectionError(f"connection closed after {len(body)} of {size} bytes")
            return body
        except Exception:
            # Real progress on a resumable file is not a failed try.
            if not (ranges and size and size > len(body) > start + 65536):
                failures += 1
            if failures >= tries or time.monotonic() > deadline:
                raise
            time.sleep(RETRY_SECONDS)


def text_of(fragment: str) -> str:
    """Visible text of an HTML fragment, one block per line."""
    t = re.sub(r"(?is)<(script|style).*?</\1>", "", fragment)
    t = re.sub(r"(?i)<(br|/p|/tr|/li|/div|/td|/h\d)[^>]*>", "\n", t)
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    return "\n".join(x for x in (re.sub(r"[ \t\r\xa0\u200b]+", " ", ln).strip() for ln in t.split("\n")) if x)


def _minguo(raw: str) -> Optional[str]:
    m = re.search(r"(\d{2,4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})", raw)
    if not m:
        return None
    y = int(m.group(1))
    try:
        return date(y + 1911 if y < 1911 else y, int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def parse_miaoli_list(page: str, n: str) -> List[Dict[str, Any]]:
    out, seen = [], set()
    for m in re.finditer(r'href="News_Content\.aspx\?n=%s(?:&amp;|&)s=(\d+)"[^>]*title="([^"]+)"' % n, page):
        sid, title = m.group(1), html.unescape(m.group(2)).strip()
        if sid in seen or not DRONE.search(title):
            continue
        seen.add(sid)
        out.append({"key": f"miaoli:{sid}", "title": title, "url": f"{MIAOLI}News_Content.aspx?n={n}&s={sid}"})
    return out


def parse_miaoli_detail(page: str) -> Dict[str, Any]:
    atts, seen = [], set()
    for raw in re.findall(r'href="(https?://webws\.miaoli\.gov\.tw/Download\.ashx[^"]+)"', page):
        url = html.unescape(raw)
        name = (urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("n") or [""])[0].replace(" ", "+")
        name = base64.b64decode(name + "=" * (-len(name) % 4)).decode("utf-8", "replace")
        if url not in seen:
            seen.add(url)
            atts.append({"name": name, "url": url})
    body = text_of(page)
    m = re.search(r"(?:發布|張貼|上版)日期[：:\s]*([\d/.-]+)", body)
    return {"attachments": atts, "published": _minguo(m.group(1)) if m else None}


def parse_page_attachments(page: str, base: str, match: str) -> List[Dict[str, str]]:
    """Attachments of one county notice; the name comes from the link text, its title or the encoded `n=` parameter."""
    out: Dict[str, Dict[str, str]] = {}
    for m in re.finditer(r'(?is)<a\b([^>]*?href\s*=\s*"([^"]+)"[^>]*)>(.*?)</a>', page):
        url = urllib.parse.urljoin(base, html.unescape(m.group(2)))
        if not re.search(r"(?i)download|FileOutput|Attachment|getfile|\.(pdf|ods|xlsx?)\b", url):
            continue
        title = re.search(r'title="([^"]*)"', m.group(1))
        names = [text_of(m.group(3)), html.unescape(title.group(1)) if title else "", urllib.parse.unquote(url)]
        enc = (urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("n") or [""])[0].replace(" ", "+")
        try:
            names.insert(0, base64.b64decode(enc + "=" * (-len(enc) % 4)).decode("utf-8") if enc else "")
        except ValueError:
            pass
        name = next((" ".join(n.split()) for n in names if re.search(match, n)), None)
        if name:
            out.setdefault(url, {"name": name.rsplit("/", 1)[-1].split("?")[0][:120], "url": url})
    return list(out.values())


def _read_page(src: Dict[str, Any]) -> List[Dict[str, Any]]:
    page = get(src["url"], timeout=40).decode("utf-8", "replace")
    atts = parse_page_attachments(page, src["url"], src["match"])
    if not atts:
        raise ValueError("no attachment on the page (layout changed?)")
    return [{"key": f"page:{src['id']}", "title": f"{src['county']}政府公告遙控無人機飛航活動之區域、時間及其他管理事項",
             "url": src["url"], "published": src.get("published"), "body": "", "attachments": atts}]


def _list_miaoli(n: str, sms: str, limit: int) -> List[Dict[str, Any]]:
    page = get(f"{MIAOLI}News.aspx?n={n}&sms={sms}&page=1&PageSize={limit}").decode("utf-8", "replace")
    rows = parse_miaoli_list(page, n)
    if not rows:
        raise ValueError("list page has no drone announcements (layout changed?)")
    return rows


def parse_caa_detail(page: str) -> Dict[str, Any]:
    """The CAA page keeps the announcement as escaped HTML in #content."""
    m = re.search(r'(?s)id="content"[^>]*>(.*?)</div>', page)
    body = text_of(html.unescape(m.group(1))) if m else ""
    d = re.search(r"發布日期：\s*([\d/]+)", text_of(page))
    atts = [{"name": text_of(n), "url": CAA + html.unescape(u)}
            for u, n in re.findall(r'(?s)href="(/UploadFile/DownloadPubData\?[^"]+)"[^>]*>(.*?)</a>', page)]
    return {"published": _minguo(d.group(1)) if d else None, "body": body, "attachments": atts}


def parse_caa_list(page: str) -> List[Dict[str, str]]:
    out = []
    for tr in re.findall(r"(?s)<tr.*?</tr>", page):
        m = re.search(r"detail\(\s*['\"]?(\d+)", tr) or re.search(r"DataDetail1/(\d+)", tr)
        if m:
            title = " ".join(text_of(tr).split())
            out.append({"id": m.group(1), "title": re.sub(r"[\s.…]*\d{4}[/.]\d{1,2}[/.]\d{1,2}\s*$", "", title)})
    return out


def _list_caa(days: int) -> List[Dict[str, Any]]:
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    page = get(f"{CAA}/zh-TW/Default/DataList1", op).decode("utf-8", "replace")
    tok = re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', page)
    today = date.today()
    rows: List[Dict[str, str]] = []
    for p in range(20):
        form = {"StartDate": (today - timedelta(days=days)).strftime("%Y/%m/%d"), "EndDate": today.strftime("%Y/%m/%d"),
                "Keyword": "", "Type": 1, "Page": p, "Take": 40, "__RequestVerificationToken": tok.group(1) if tok else ""}
        got = parse_caa_list(get(f"{CAA}/zh-TW/Default/DataListQuery", op, urllib.parse.urlencode(form).encode())
                             .decode("utf-8", "replace"))
        rows += got
        if len(got) < 40:
            break
    if not rows:
        raise ValueError("CAA list returned no rows")
    return [{"key": f"caa:{r['id']}", "title": r["title"], "url": f"{CAA}/Default/DataDetail1/{r['id']}"}
            for r in rows if re.search(r"禁止|限制|區域", r["title"]) and DRONE.search(r["title"])]


def _detail(rec: Dict[str, Any]) -> None:
    page = get(rec["url"]).decode("utf-8", "replace")
    rec.update(parse_caa_detail(page) if rec["key"].startswith("caa:") else {"body": "", **parse_miaoli_detail(page)})


def _ext(body: bytes, name: str) -> str:
    if body[:4] == b"%PDF":
        return "pdf"
    if body[:2] == b"PK":
        return "ods" if b"opendocument.spreadsheet" in body[:200] else (name.rsplit(".", 1)[-1].lower() if "." in name else "zip")
    return (name.rsplit(".", 1)[-1].lower() if "." in name else "bin")[:5]


def _fetch_record(root: Path, rec: Dict[str, Any]) -> bool:
    ok = True
    if "attachments" not in rec:
        try:
            _detail(rec)
        except Exception as exc:
            rec["error"] = f"{type(exc).__name__}: {exc}"[:160]
            return False
        rec.pop("error", None)
    table = not rec["key"].startswith("caa:") and not is_event(rec["title"])
    # A scan of the notice adds nothing once the county supplied the coordinate table itself.
    has_table = table and any(_HAS_TABLE.search(a["name"]) for a in rec["attachments"])
    for a in rec["attachments"]:
        if "申請" in a["name"] or "緊急" in a["name"] or (has_table and re.search(r"公告\.pdf$", a["name"]) and not _HAS_TABLE.search(a["name"])):
            continue
        if a.get("sha256") and list((root / "files").glob(a["sha256"] + ".*")):
            continue
        try:
            body = get(a["url"], timeout=120)
            sha = hashlib.sha256(body).hexdigest()
            ext = _ext(body, a["name"])
            if ext == "pdf" and b"%%EOF" not in body[-2048:]:
                raise ValueError("truncated PDF")
            (root / "files" / f"{sha}.{ext}").write_bytes(body)
            a.update(sha256=sha, ext=ext, size=len(body))
            a.pop("error", None)
        except Exception as exc:
            a["error"] = f"{type(exc).__name__}: {exc}"[:160]
            ok = False
    return ok


def watch_titles(page: str) -> List[str]:
    """Drone-related link titles of a county page, used only to notice announcements the two main lists lack."""
    out = []
    for a in re.findall(r"(?is)<a\b[^>]*>.*?</a>", page):
        t = re.search(r'title="([^"]*)"', a)
        for s in ((html.unescape(t.group(1)) if t else ""), text_of(a)):
            s = " ".join(s.split())
            if DRONE.search(s) and re.search(r"禁止|限制|公告|區域", s):
                out.append(s[:160])
                break
    return sorted(set(out))


def collect(repo_root: Path, cfg: Dict[str, Any], now_utc: int) -> Dict[str, Any]:
    root = repo_root / RAW_DIR
    (root / "files").mkdir(parents=True, exist_ok=True)
    idx_path = root / "index.json"
    idx = json.loads(idx_path.read_text("utf-8")) if idx_path.exists() else {"records": {}, "sources": {}}
    records, sources = idx["records"], idx["sources"]

    def run(src: Dict[str, Any]) -> tuple:
        try:
            if src["kind"] == "miaoli":
                return src, _list_miaoli(str(src["n"]), str(src["sms"]), src.get("limit", 100)), None
            if src["kind"] == "caa":
                return src, _list_caa(src.get("days", 400)), None
            if src["kind"] == "page":
                return src, _read_page(src), None
            return src, watch_titles(get(src["url"], timeout=40).decode("utf-8", "replace")), None
        except Exception as exc:
            return src, None, f"{type(exc).__name__}: {exc}"[:200]

    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(run, cfg["sources"]))
    for src, got, err in results:
        st = sources.setdefault(src["id"], {})
        st.update(name=src["name"], url=src.get("url", ""), kind=src["kind"], last_checked_utc=now_utc, error=err)
        if err:
            print(f"[TW-ANN] {src['id']} failed, keeping previous data: {err}")
            continue
        st["last_success_utc"] = now_utc
        if src["kind"] == "watch":
            # The first visit is the baseline; later unseen titles ask for a human look.
            known = set(st.get("titles") or got)
            st["new_titles"] = sorted((set(st.get("new_titles", [])) | (set(got) - known)) & set(got))
            st["titles"] = got
        else:
            st["count"] = len(got)
            for i, r in enumerate(got):
                old = records.get(r["key"], {})
                keep = old if old.get("title") == r["title"] else {"first_seen_utc": old.get("first_seen_utc", now_utc)}
                if src["kind"] == "page":  # same link, same file: keep what was downloaded
                    done = {a["url"]: a for a in old.get("attachments", [])}
                    r["attachments"] = [done.get(a["url"], a) for a in r["attachments"]]
                # Every list is newest first, so the position is the age.
                records[r["key"]] = {**keep, **r, "source": src["id"], "order": i}

    def save() -> None:
        tmp = idx_path.with_suffix(".tmp")
        for _ in range(20):
            try:
                text = json.dumps(idx, ensure_ascii=False, indent=1)
                break
            except RuntimeError:  # a download thread added a field meanwhile
                time.sleep(0.05)
        else:
            return
        tmp.write_text(text, "utf-8")
        tmp.replace(idx_path)

    save()
    wanted = wanted_records(records)
    seen: Dict[str, int] = {}
    rank = {}
    for k in wanted:
        c = f"{records[k]['source']}:{record_county(records[k])}:{is_event(records[k]['title'])}"
        rank[k] = seen[c] = seen.get(c, -1) + 1
    # The current table of every county first, older ones last; the two hosts do not wait for each other.
    queues: Dict[str, List[str]] = {}
    for k in sorted(wanted, key=lambda k: (rank[k] > 0, is_event(records[k]["title"]), rank[k])):
        queues.setdefault(k.split(":")[0], []).append(k)
    deadline = time.time() + cfg.get("max_seconds", 1500)

    def work(k: str) -> None:
        if time.time() < deadline:
            _fetch_record(root, records[k])

    pools = [ThreadPoolExecutor(3) for _ in queues]
    futures = [p.submit(work, k) for p, ks in zip(pools, queues.values()) for k in ks]
    for n, f in enumerate(as_completed(futures)):
        f.result()
        if n % 5 == 4:
            save()
    for p in pools:
        p.shutdown()
    save()
    return idx


_BOILER = re.compile(
    r"遙控無人機|飛航活動|飛行活動|活動|禁止或限制|禁止|限制|之?區域|、?時間、?|及?其他管理事項|轉知|檢送|有關|公告|新增及?|修正|更新|"
    r"[一-龥]{2}[縣市]政府(交通局|交通處)?|本[府市縣]|並?自\d+年\d+月\d+日起生效|[0-9一乙]+份|[之及並於、，。「」『』()（）\[\]【】\s]")


def is_event(title: str) -> bool:
    """One-off notices name an event; the standing county tables are nothing but the legal boilerplate."""
    return len(_BOILER.sub("", title)) >= 3


COUNTIES = ["臺北市", "新北市", "基隆市", "桃園市", "新竹市", "新竹縣", "苗栗縣", "臺中市", "彰化縣", "南投縣", "雲林縣",
            "嘉義市", "嘉義縣", "臺南市", "高雄市", "屏東縣", "宜蘭縣", "花蓮縣", "臺東縣", "澎湖縣", "金門縣", "連江縣"]


def county_of(title: str) -> Optional[str]:
    t = title.replace("台", "臺")
    hits = [(t.find(c), c) for c in COUNTIES if c in t]
    return min(hits)[1] if hits else None


def record_county(rec: Dict[str, Any]) -> Optional[str]:
    return county_of(rec["title"]) or county_of(rec.get("body", "")[:200]) or (
        "苗栗縣" if "n=6554" in rec["url"] else None)


_HAS_TABLE = re.compile(r"座標|[禁限]+航區|限制使用範圍|飛航活動區域")


def wanted_records(records: Dict[str, Any], tables: int = 4) -> List[str]:
    """Per list: the standing tables of every county, newest first, and the newest event notices.

    Only the newest table of a county counts; the older ones can complete outlines that its PDF cut off.

    The CAA list has every event with its full text, so the forwarded copies only serve as a cross-check.
    """
    out: List[str] = []
    per: Dict[str, int] = {}
    events = {"caa": 60, "miaoli": 12}
    for k in sorted(records, key=lambda k: records[k].get("order", 10**6)):
        r = records[k]
        src = k.split(":")[0]
        event = src == "caa" or is_event(r["title"])
        c = record_county(r)
        bucket = f"{r.get('source')}:{'event' if event else c}"
        if (event or c) and per.get(bucket, 0) < (events.get(src, 0) if event else tables):
            per[bucket] = per.get(bucket, 0) + 1
            out.append(k)
    return out
