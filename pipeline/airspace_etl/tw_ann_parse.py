"""Read coordinates, dates and restriction wording out of Taiwan announcement attachments (ODS, XLSX, text PDF).

Nothing is guessed: a point list that does not form one clear area, a date that cannot be read or a scanned page
is reported as an issue and goes to review instead of onto the map.
"""

from __future__ import annotations

import io
import logging
import math
import re
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from shapely.geometry import MultiPolygon, Polygon
from shapely.ops import unary_union
from shapely.validation import make_valid

PARSER_VERSION = 1
TPE = timezone(timedelta(hours=8))
Point = Tuple[float, float]
# Taipei FIR territory including Dongsha, Kinmen and Matsu.
LON_RANGE, LAT_RANGE = (116.5, 123.2), (20.5, 26.6)

logging.getLogger("pdfminer").setLevel(logging.ERROR)

# ---------------------------------------------------------------- coordinates

_NUM = r"\d+(?:\.\d+)?"
_DMS = re.compile(
    r"(?<![\d.])(\d{2,3})\s*[°度º∘\-]\s*(\d{1,2})\s*['’‘′分\-]\s*(\d{1,2}(?:\.\d+)?)\s*(?:\"|”|″|''|’’|′′|秒)?\s*([NSEW北東])?")
_PACKED = re.compile(r"(?<![\d.])(1[12]\d|2\d)([0-5]\d)((?:[0-5]\d(?:\.\d+)?)|60(?:\.0+)?)(?![\d.])")
_DECIMAL = re.compile(r"(?<![\d.])(1[12]\d\.\d{3,}|2\d\.\d{3,})(?![\d.])")


def _dms(d: str, m: str, s: str) -> Optional[float]:
    if int(m) >= 60 or float(s) > 60:
        return None
    return int(d) + int(m) / 60 + float(s) / 3600


_ANY = re.compile(f"(?P<dms>{_DMS.pattern})|(?P<packed>{_PACKED.pattern})|(?P<dec>{_DECIMAL.pattern})")


def _values(text: str) -> List[Tuple[int, float]]:
    out: List[Tuple[int, float]] = []
    for m in _ANY.finditer(text):
        t = m.group(0)
        if m.group("dec"):
            v: Optional[float] = float(t)
        else:
            k = (_DMS if m.group("dms") else _PACKED).match(t)
            v = _dms(*k.group(1, 2, 3)) if k else None  # 60 seconds is how some offices round up a minute
        if v is not None:
            out.append((m.start(), v))
    return out


def points(text: str) -> Tuple[List[Point], List[str]]:
    """Coordinate pairs in reading order; lon/lat order is recognised by value."""
    if _DMS.search(text):  # 25°13'01.73北(N25.21715): the same value again in decimals
        text = re.sub(r"[(（]\s*[NESW]\s*\d+\.\d+\s*[)）]", " ", text)
    lon = [v for _, v in _values(text)]
    out: List[Point] = []
    issues: List[str] = []
    i = 0
    while i < len(lon):
        a, b = lon[i], lon[i + 1] if i + 1 < len(lon) else None
        if b is None:
            issues.append(f"落單座標 {a:.6f}")
            break
        x, y = (a, b) if a > 90 else (b, a)
        if LON_RANGE[0] <= x <= LON_RANGE[1] and LAT_RANGE[0] <= y <= LAT_RANGE[1]:
            out.append((x, y))
            i += 2
        else:
            issues.append(f"座標超出臺灣範圍或無法配對 {a:.6f},{b:.6f}")
            i += 1
    return out, issues


def _metres(a: Point, b: Point) -> float:
    return math.hypot((a[0] - b[0]) * 111320 * math.cos(math.radians(a[1])), (a[1] - b[1]) * 110574)


def circle(c: Point, radius_m: float, n: int = 72) -> Polygon:
    """Polygon whose edges never cut inside the published radius."""
    r = radius_m / math.cos(math.pi / n)
    kx = 111320 * math.cos(math.radians(c[1]))
    return Polygon([(c[0] + r * math.cos(2 * math.pi * k / n) / kx, c[1] + r * math.sin(2 * math.pi * k / n) / 110574)
                    for k in range(n)])


def _ring_area(ring: List[Point]) -> float:
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(ring, ring[1:] + ring[:1]))) / 2


def _polygon(ring: List[Point]) -> Tuple[Optional[Any], Optional[str]]:
    pts = [p for i, p in enumerate(ring) if i == 0 or p != ring[i - 1]]
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts = pts[:-1]
    if len(set(pts)) < 3:
        return None, f"只有 {len(set(pts))} 個不同點，無法構成範圍"
    poly = Polygon(pts)
    if poly.is_valid and poly.area > 0:
        return poly, None
    if len(pts) == 4:
        # Four points in convex position bound exactly one simple quadrilateral, whatever order they were typed in.
        hull = Polygon(pts).convex_hull
        if len(hull.exterior.coords) == 5:
            return hull, None
    fixed = [g for g in getattr(make_valid(poly), "geoms", [make_valid(poly)]) if g.geom_type in ("Polygon", "MultiPolygon")]
    if fixed:
        area = unary_union(fixed)
        signed = _ring_area(pts)
        if signed > 0 and abs(area.area - signed) / signed < 0.02:  # tiny overlaps in hand-digitised outlines
            return area, None
    return None, "點位順序使範圍自我交叉"


CUT = "座標在原檔被截斷（首尾未閉合）"


def area_from_points(pts: List[Point], must_close: bool = False) -> Tuple[Optional[MultiPolygon], List[str]]:
    """Rings end where their first point repeats; a single open ring is closed as 「順序連接…所含之區域」 implies.

    `must_close`: spreadsheets printed to PDF cut long cells off at the page edge. Their rings always repeat the
    first point, so an open one is missing vertices and must not be drawn.
    """
    rings: List[List[Point]] = []
    cur: List[Point] = []
    for p in pts:
        cur.append(p)
        if len(cur) >= 4 and _metres(p, cur[0]) < 0.5:
            rings.append(cur)
            cur = []
    issues: List[str] = []
    cur = [p for i, p in enumerate(cur) if i == 0 or p != cur[i - 1]]
    if cur and rings and all(any(_metres(p, q) < 0.5 for q in rings[-1]) for p in cur):
        cur = []  # closing point typed twice
    if cur:
        if len(rings) and len(cur) < 3:
            issues.append(f"結尾多出 {len(cur)} 個未成範圍的點")
        else:
            rings.append(cur)
            if must_close:
                issues.append(CUT)
    polys = []
    for r in rings:
        g, why = _polygon(r)
        if g is None:
            issues.append(why or "無法構成範圍")
        else:
            polys.append(g)
    if not polys:
        return None, issues or ["沒有座標"]
    u = unary_union(polys)
    return (MultiPolygon([u]) if u.geom_type == "Polygon" else MultiPolygon([g for g in u.geoms if g.geom_type == "Polygon"])), issues


# ---------------------------------------------------------------- dates

_Y = r"(?:中華民國|民國)?\s*(?:(\d{2,4})\s*[年/.\-])?\s*"
_STAMP = re.compile(
    _Y + r"(\d{1,2})\s*[月/.\-]\s*(\d{1,2})\s*日?\s*(?:[（(][^）)]{1,6}[）)])?\s*"
    r"(?:(上午|下午|晚上|晚間|凌晨|中午)?\s*(\d{1,2})\s*(?:[時點:：]\s*(?:(\d{1,2})\s*分?)?)|(?=\D|$))")


def _year(y: str) -> int:
    n = int(y)
    return n + 1911 if n < 1000 else n


def _clock(ap: Optional[str], h: Optional[str], mi: Optional[str]) -> Optional[Tuple[int, int]]:
    if h is None:
        return None
    hh = int(h)
    if ap in ("下午", "晚上", "晚間") and hh < 12:
        hh += 12
    if hh > 24 or int(mi or 0) > 59:
        return None
    return hh, int(mi or 0)


def _epoch(y: int, mo: int, d: int, hh: int, mi: int) -> Optional[int]:
    try:
        return int((datetime(y, mo, d, tzinfo=TPE) + timedelta(hours=hh, minutes=mi)).timestamp())
    except ValueError:
        return None


_SPAN = re.compile(r"自?\s*(?P<a>(?:中華民國|民國)?\s*\d{2,4}\s*[年/.\-]\s*\d{1,2}\s*[月/.\-]\s*\d{1,2}\s*日?[^自至、，,。；;]{0,16}?)\s*起?\s*[至~～迄\-—－到]+\s*"
                   r"(?P<b>(?:同年|同日|翌日|隔日|次日)?\s*(?:(?:中華民國|民國)?\s*\d{2,4}\s*[年/.\-]\s*)?(?:\d{1,2}\s*[月/.\-]\s*\d{1,2}\s*日?)?"
                   r"(?:\s*[（(][^）)]{1,6}[）)])?\s*(?:上午|下午|晚上|晚間|凌晨|中午)?\s*(?:\d{1,2}\s*[時點:：]\s*(?:\d{1,2}\s*分?)?)?)")


def windows(text: str) -> List[Tuple[int, int]]:
    """Closed date ranges with explicit start and end, as UTC epochs (Asia/Taipei wall time in the text)."""
    t = re.sub(r"\s+", "", text)
    out: List[Tuple[int, int]] = []
    for m in _SPAN.finditer(t):
        a = _STAMP.match(m.group("a"))
        if not a or a.group(1) is None:
            continue
        ay, amo, ad = _year(a.group(1)), int(a.group(2)), int(a.group(3))
        ac = _clock(a.group(4), a.group(5), a.group(6))
        raw = m.group("b")
        b = _STAMP.match(re.sub(r"^(同年)", "", raw))
        if b:
            by = _year(b.group(1)) if b.group(1) else ay
            if not b.group(1) and not raw.startswith("同年") and int(b.group(2)) < amo:
                by += 1  # 「12月31日18時至1月1日2時」
            bmo, bd, bc = int(b.group(2)), int(b.group(3)), _clock(b.group(4), b.group(5), b.group(6))
        else:
            c = re.match(r"(同日|翌日|隔日|次日)?(上午|下午|晚上|晚間|凌晨|中午)?(\d{1,2})[時點:：](?:(\d{1,2})分?)?", raw)
            if not c:
                continue
            by, bmo, bd, bc = ay, amo, ad, _clock(c.group(2), c.group(3), c.group(4))
            if bc and c.group(1) in ("翌日", "隔日", "次日"):
                bc = (bc[0] + 24, bc[1])
        s = _epoch(ay, amo, ad, *(ac or (0, 0)))
        e = _epoch(by, bmo, bd, *(bc or (24, 0)))  # a bare end date covers that whole day
        if s is not None and e is not None and s < e <= s + 400 * 86400 and (s, e) not in out:
            out.append((s, e))
    return out


_DAYS = re.compile(r"(?:禁止(?:飛行)?時間|管制時間|禁飛時間)[為自:：]*((?:中華民國|民國)?\d{2,4}年\d{1,2}月\d{1,2}日(?:[、及與和,，]\d{1,2}月\d{1,2}日)*)"
                   r"(?:自?(\d{1,2})[時點:：](?:(\d{1,2})分?)?起?至(\d{1,2})[時點:：](?:(\d{1,2})分?)?止?)?(?![至~～\-\d])")


def _fill_years(t: str) -> str:
    """Repeat the year of the last full date in later dates without one: 「115年12月31日…及1月1日…」."""
    out, at, year, month = [], 0, None, 0
    for m in re.finditer(r"(?:(?<!\d)(\d{2,4})年)?(?<!\d)(\d{1,2})月(\d{1,2})日", t):
        mo = int(m.group(2))
        if m.group(1):
            year = _year(m.group(1))
        elif year and t[max(0, m.start() - 2):m.start()] != "同年":
            year += mo < month
            out += [t[at:m.start()], f"{year}年"]
            at = m.start()
        month = mo
    return "".join(out) + t[at:]


_DAILY = re.compile(r"(每日|每天|逐日|每週|每周|每星期)([一二三四五六日至、及,，和~～週周星期]*)(?:的|之)?(?:上述|管制|禁止|禁飛|時間|時段|[為自:：於])*"
                    r"(上午|下午|晚上|晚間|凌晨|中午)?(\d{1,2})[時點:：](?:(\d{1,2})分?)?起?[至到~～\-－]+"
                    r"(翌日|隔日|次日|同日)?(上午|下午|晚上|晚間|凌晨|中午)?(\d{1,2})[時點:：](?:(\d{1,2})分?)?")
_WEEK = "一二三四五六日"
_DAY_CODES = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")


def daily_hours(text: str) -> List[Dict[str, Any]]:
    """Recurring hours of a ban as CANONICAL_SCHEMA `schedules`; [] means the ban holds all day long.

    Only an unmistakable wording narrows a ban: several different patterns, hours of an exception or unreadable days
    leave it in force around the clock.
    """
    t = re.sub(r"\s+", "", text)
    m = re.search(r"主旨[:：](.*?)(?=依據[:：]|公告事項|$)", t)
    for part in ([m.group(1)] if m else []) + [t]:
        got: List[Dict[str, Any]] = []
        found = list(re.finditer(r"每日|每天|逐日|每週|每周|每星期", part))
        if not found:
            continue
        for f in found:
            d = _DAILY.match(part, f.start())
            if not d or re.search(r"開放|除|例外|營業|得於|申請|受理", part[max(0, f.start() - 12):f.start()]):
                return []
            a, b = _clock(d.group(3), d.group(4), d.group(5)), _clock(d.group(7), d.group(8), d.group(9))
            if not a or not b or a == (24, 0) or (b <= a and d.group(6) not in ("翌日", "隔日", "次日")):
                return []
            if b > a and d.group(6) in ("翌日", "隔日", "次日"):
                return []  # longer than a day
            days = re.sub(r"[週周]|星期", "", d.group(2)).strip("至、及,，和~～")
            codes: List[str] = []
            if "週" in d.group(1) or "周" in d.group(1) or "星期" in d.group(1):
                r = re.fullmatch(r"([一二三四五六日])[至~～]([一二三四五六日])", days)
                if r and _WEEK.index(r.group(1)) < _WEEK.index(r.group(2)):
                    codes = list(_DAY_CODES[_WEEK.index(r.group(1)):_WEEK.index(r.group(2)) + 1])
                elif re.fullmatch(r"[一二三四五六日](?:[、及,，和]?[一二三四五六日])*", days):
                    codes = [_DAY_CODES[_WEEK.index(c)] for c in days if c in _WEEK]
                else:
                    return []
            elif days:
                return []
            one = {"days": codes, "start_local": "%02d:%02d" % a, "end_local": "%02d:%02d" % b}
            if one not in got:
                got.append(one)
        if len(got) != 1 or (not got[0]["days"] and got[0]["start_local"] == "00:00" and got[0]["end_local"] == "24:00"):
            return []
        return got
    return []


def unread_dates(text: str, wins: List[Tuple[int, Optional[int]]]) -> List[str]:
    """Dates of the subject line that no period covers: part of the ban was not understood."""
    m = re.search(r"主旨[:：](.*?)(?=依據[:：]|公告事項|$)", re.sub(r"\s+", "", text))
    out = []
    for d in re.finditer(r"(\d{2,4})年(\d{1,2})月(\d{1,2})日(?!.{0,12}(?:字第|號))", _fill_years(m.group(1)) if m else ""):
        a = _epoch(_year(d.group(1)), int(d.group(2)), int(d.group(3)), 0, 0)
        if a is not None and not any(s < a + 86400 and (e is None or a <= e) for s, e in wins):
            out.append(f"{int(d.group(2))}月{int(d.group(3))}日")
    return out


def notice_windows(text: str) -> List[Tuple[int, Optional[int]]]:
    """Ban periods of one notice. The subject line (主旨) decides; the rest is only read when it names no period.

    Besides ranges this reads single days and day lists, and 「自…起生效」 of a daily ban without an end date.
    """
    t = re.sub(r"\s+", "", text)
    m = re.search(r"主旨[:：](.*?)(?=依據[:：]|公告事項|$)", t)
    for part in ([m.group(1)] if m else []) + [t]:
        d = _DAYS.search(part)
        # A list of days shares its hours; read as ranges only its last day would be left.
        got: List[Tuple[int, Optional[int]]] = [] if d and d.group(1).count("日") > 1 else list(windows(_fill_years(part)))
        if got:
            return got
        if d and not re.match(r"自", part[d.start(1) - 1:d.start(1)]):
            year, last = _year(re.search(r"(\d{2,4})年", d.group(1)).group(1)), 0
            for mo, day in re.findall(r"(\d{1,2})月(\d{1,2})日", d.group(1)):
                year, last = year + (int(mo) < last), int(mo)
                a = _epoch(year, int(mo), int(day), int(d.group(2) or 0), int(d.group(3) or 0))
                b = _epoch(year, int(mo), int(day), int(d.group(4) or 24), int(d.group(5) or 0))
                if a is not None and b is not None and a < b:
                    got.append((a, b))
            if got:
                return got
        e = re.search(r"每日.*?自(\d{2,4})年(\d{1,2})月(\d{1,2})日起生效", part)
        if e:
            a = _epoch(_year(e.group(1)), int(e.group(2)), int(e.group(3)), 0, 0)
            if a is not None:
                return [(a, None)]
    return []


def issue_no(text: str) -> Optional[str]:
    m = re.search(r"([一-龥]{2,10}字第\s*[0-9A-Z]+\s*號)", re.sub(r"[ \t｜]+", "", text))
    return re.sub(r"\s+", "", m.group(1)) if m else None


def issue_date(text: str) -> Optional[str]:
    m = re.search(r"發文日期[:：]\s*(?:中華民國)?\s*(\d{2,3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    return f"{_year(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else None


# ---------------------------------------------------------------- restriction wording


def effect_of(cond: str) -> str:
    """Canonical effect of the 「時間及其他管理事項」 wording; the wording itself is always kept alongside."""
    t = re.sub(r"\s+", "", cond)
    if re.search(r"有條件開放|開放從事|開放時間|內開放|限制高度|高度限制|高度(不得)?[低高超逾]|演習期間|重大事件[後期]", t):
        return "conditional"
    if "禁止" in t or "不得從事" in t or "禁飛" in t:
        return "prohibited"
    return "authorization"


# ---------------------------------------------------------------- spreadsheets

_T = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
_X = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
Sheet = Tuple[str, List[List[str]]]


def read_ods(path: Path) -> List[Sheet]:
    root = ET.fromstring(zipfile.ZipFile(path).read("content.xml"))
    out = []
    for t in root.iter(_T + "table"):
        rows = []
        for tr in t.iter(_T + "table-row"):
            cells: List[str] = []
            for td in tr:
                if td.tag not in (_T + "table-cell", _T + "covered-table-cell"):
                    continue
                n = int(td.get(_T + "number-columns-repeated", "1"))
                cells += ["\n".join("".join(p.itertext()) for p in td.iter(_X + "p"))] * (n if n < 50 else 1)
            while cells and not cells[-1]:
                cells.pop()
            if cells:
                rows.append(cells)
        out.append((t.get(_T + "name") or "", rows))
    return out


def read_xlsx(path: Path) -> List[Sheet]:
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    z = zipfile.ZipFile(path)
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(ns + "si"):
            for ph in si.findall(ns + "rPh"):
                si.remove(ph)
            shared.append("".join(t.text or "" for t in si.iter(ns + "t")))
    names = [s.get("name") or "" for s in ET.fromstring(z.read("xl/workbook.xml")).iter(ns + "sheet")]
    files = sorted((n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
                   key=lambda n: int(re.findall(r"\d+", n)[0]))
    out = []
    for i, f in enumerate(files):
        rows = []
        for r in ET.fromstring(z.read(f)).iter(ns + "row"):
            cells: List[str] = []
            for c in r.iter(ns + "c"):
                col = 0
                for ch in re.match(r"[A-Z]+", c.get("r", "A1")).group(0):
                    col = col * 26 + ord(ch) - 64
                cells += [""] * (col - 1 - len(cells))
                v = c.find(ns + "v")
                raw = v.text or "" if v is not None else "".join(t.text or "" for t in c.iter(ns + "t"))
                cells.append(shared[int(raw)] if c.get("t") == "s" and raw else raw)
            if any(cells):
                rows.append(cells)
        out.append((names[i] if i < len(names) else f, rows))
    return out


# ---------------------------------------------------------------- standing tables

ANCHOR = re.compile(r"順序連接下列各點\s*所含之區\s*域\s*[:：]?|依?順序連接[^\n]{0,20}[:：]")
NO_COORDS = re.compile(r"點位過多[^\n]*|相關座標資料[^\n]*|請參照民用航空局[^\n]*")
_COORD_LINE = re.compile(r"^\s*1[12]\d[0-5]\d[0-5]\d")


def split_region(cell: str) -> Tuple[str, str]:
    """(zone name, remaining text that holds the coordinates) of one 「區域範圍」 cell."""
    m = ANCHOR.search(cell) or NO_COORDS.search(cell)
    if m:
        head, rest = cell[: m.start()], cell[m.end():]
    else:
        lines = cell.split("\n")
        k = next((i for i, ln in enumerate(lines) if _values(ln)), len(lines))
        head, rest = "\n".join(lines[:k]), "\n".join(lines[k:])
    return " ".join(head.split()), rest


def _table_rows(rows: List[List[str]]) -> Iterator[Tuple[str, str, str]]:
    """(item, region, condition) for 項次／區域範圍／時間及其他管理事項 tables, joining rows split over pages."""
    cols: Optional[Tuple[int, int, int]] = None
    cur: Optional[List[str]] = None
    for r in rows:
        flat = [re.sub(r"\s+", "", c or "") for c in r]
        if any(c.startswith("區域範圍") for c in flat) and any(re.search("管理事項|其他事項", c) for c in flat):
            region = next(i for i, c in enumerate(flat) if c.startswith("區域範圍"))
            cols = (max(region - 1, 0), region, next(i for i, c in enumerate(flat) if re.search("管理事項|其他事項", c) and i != region))
            continue
        if cols is None or len([c for c in flat if c]) == 0:
            continue
        get = lambda i: (r[i] or "").strip() if i < len(r) else ""
        item, region, cond = (get(i) for i in cols)
        if region.startswith(("本府依公益", "附件：")) or item.startswith(("本府依公益", "附件：")):
            continue
        starts = bool(re.fullmatch(r"\d{1,4}", item)) or (not _values(region.split("\n")[0]) and bool(region) and bool(ANCHOR.search(region) or NO_COORDS.search(region)))
        if starts or cur is None:
            if cur:
                yield cur[0], cur[1], cur[2]
            cur = [item, region, cond]
        else:
            cur[1] += "\n" + region
            cur[2] += "\n" + cond
    if cur:
        yield cur[0], cur[1], cur[2]


def _pdf_stream(pdf: Any) -> List[Tuple[str, str, str]]:
    """Borderless PDF tables: split columns by x position, rows at each zone name."""
    out: List[List[str]] = []
    rows: List[Tuple[str, str]] = []  # of all pages: a name may stand at the foot of the page before its coordinates
    for page in pdf.pages:
        lines: Dict[int, List[dict]] = {}
        for w in page.extract_words(keep_blank_chars=False):
            lines.setdefault(round(w["top"] / 3), []).append(w)
        coord = [w for ws in lines.values() for w in ws if _PACKED.match(w["text"]) or ANCHOR.search(w["text"])]
        if not coord:
            continue
        left, right = min(w["x0"] for w in coord) - 3, max(w["x1"] for w in coord) + 6
        for k in sorted(lines):
            ws = sorted(lines[k], key=lambda w: w["x0"])
            if len(ws) == 1 and re.fullmatch(r"\d{1,3}", ws[0]["text"]) and k > 0.9 * page.height / 3:
                continue  # page number
            reg = [w["text"] for w in ws if left <= w["x0"] < right]
            if "區域範圍" in "".join(reg):
                continue  # repeated table head
            row = (" ".join(reg), "".join(w["text"] for w in ws if w["x0"] >= right))
            if any(row):  # a line with only the item number says nothing
                rows.append(row)
    for i, (reg, cond) in enumerate(rows):
        if ANCHOR.search(reg) or NO_COORDS.search(reg):
            # The name is the run of non-coordinate lines just above.
            name: List[str] = []
            j = i - 1
            while j >= 0 and rows[j][0] and not _values(rows[j][0]):
                name.insert(0, rows[j][0])
                j -= 1
            conds = [rows[q][1] for q in range(j + 1, i + 1)]
            out.append(["", "\n".join(name) + "\n" + reg, "".join(conds)])
        elif out:
            if _values(reg):
                out[-1][1] += "\n" + reg
                out[-1][2] += cond
            elif cond and not reg:
                out[-1][2] += cond
    return [(a, b, c) for a, b, c in out]


_UNIT_M = {"nm": 1852.0, "km": 1000.0, "公里": 1000.0, "m": 1.0, "公尺": 1.0, "米": 1.0}


def circle_of(text: str) -> Optional[Tuple[Point, float]]:
    """(centre, radius in metres) of 「一點＋半徑300m內」 or "Circle, radius 5KM, centre 224046N 1202430E"."""
    t = unicodedata.normalize("NFKC", text)
    m = re.search(r"(?is)circle\W+radius\s*(\d+(?:\.\d+)?)\s*(NM|KM|M)\b\W*cent(?:re|er)\s*(\d{2})(\d{2})(\d{2}(?:\.\d+)?)\s*N\W*(\d{3})(\d{2})(\d{2}(?:\.\d+)?)\s*E", t)
    if m:
        lat, lon = _dms(*m.group(3, 4, 5)), _dms(*m.group(6, 7, 8))
        return ((lon, lat), float(m.group(1)) * _UNIT_M[m.group(2).lower()]) if lat and lon else None
    radii = re.findall(r"(?i)半徑\s*(\d+(?:\.\d+)?)\s*(公里|公尺|米|km|m)\s*[內。;]?", t)
    pts, issues = points(re.sub(r"(?i)半徑[^\n]*", "", t))
    if len(radii) == 1 and len(set(pts)) == 1 and not issues:
        return pts[0], float(radii[0][0]) * _UNIT_M[radii[0][1].lower()]
    return None


def _garbled(name: str, rest: str) -> bool:
    """Overprinted or cut lines would silently lose a vertex: every digit in the cell must belong to a coordinate."""
    return bool(_values(rest) and re.search(r"\d", _ANY.sub("", rest))) or len(re.findall(r"\d", name)) > 12


def _pdf_rows(page: Any) -> Iterator[List[str]]:
    for table in page.find_tables():
        for row, texts in zip(table.rows, table.extract()):
            out = []
            for box, text in zip(row.cells, texts):
                text = text or ""
                if box and _garbled(*split_region(text)):
                    # Lines printed on top of each other are mixed up by position; the drawing order still has them apart.
                    x0, top, x1, bottom = box
                    lines: List[str] = []
                    y = x = None
                    for c in page.chars:
                        if x0 <= (c["x0"] + c["x1"]) / 2 <= x1 and top <= (c["top"] + c["bottom"]) / 2 <= bottom:
                            if y is None or abs(c["top"] - y) > 1 or c["x0"] < x - 5:
                                lines.append("")
                                y = c["top"]
                            x = c["x0"]
                            lines[-1] += c["text"]
                    # The cut-off text of the cell above runs into the first line of this one.
                    while len(lines) > 1 and _values(lines[0]) and not re.search(r"[一-龥]", lines[0]):
                        lines.pop(0)
                    drawn = "\n".join(lines)
                    text = text if _garbled(*split_region(drawn)) else drawn
                out.append(text)
            yield out


def _column_rows(rows: List[List[str]]) -> List[Dict[str, Any]]:
    """Tables in the CAA upload format: one column each for name, shape, coordinates, radius, rule and remarks."""
    if not rows:
        return []
    head = [re.sub(r"\s+", "", h) for h in rows[0]]
    col = {k: next((i for i, h in enumerate(head) if h.startswith(k)), None) for k in ("名稱", "座標類型", "座標(", "半徑", "條件", "說明", "項次")}
    if None in (col["名稱"], col["座標類型"], col["座標("]):
        return []
    out = []
    for r in rows[1:]:
        get = lambda k: unicodedata.normalize("NFKC", r[col[k]]).strip() if col[k] is not None and col[k] < len(r) else ""
        if not get("名稱"):
            continue
        pts, issues = points(get("座標("))
        geom = None
        if "圓" in get("座標類型"):
            m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(公尺|公里|m|km)?", get("半徑"))
            if len(pts) == 1 and m:
                geom = MultiPolygon([circle(pts[0], float(m.group(1)) * (1000 if m.group(2) in ("公里", "km") else 1))])
            else:
                issues.append("圓形範圍缺圓心或半徑")
        elif pts:
            geom, why = area_from_points(pts, must_close=True)
            issues += why
        else:
            issues = ["公告未附座標"]
        cond = {"禁止": "禁止遙控無人機飛航活動。"}.get(get("條件"), get("條件")) + "\n" + get("說明")
        out.append({"item": get("項次"), "name": get("名稱"), "condition": cond.strip(), "geometry": geom, "issues": issues,
                    "points": len(pts), "vertices": pts})
    return out


def standing_rows(path: Path) -> Tuple[List[Dict[str, Any]], str]:
    """Rows of a county table: {item, name, condition, geometry?, issues}. Second value tells how it was read."""
    ext = path.suffix.lstrip(".").lower()
    raw: List[Tuple[str, str, str]] = []
    extra: Dict[str, List[Point]] = {}
    how = ext
    if ext in ("ods", "xlsx"):
        sheets = read_ods(path) if ext == "ods" else read_xlsx(path)
        columns = [r for _, rows in sheets for r in _column_rows(rows)]
        if columns:
            return columns, ext
        best: List[Tuple[str, str, str]] = []
        for _, rows in sheets:
            got = list(_table_rows(rows))
            if sum(bool(_values(r[1])) for r in got) > sum(bool(_values(r[1])) for r in best):
                best = got
            # Separate sheet with one column of points per road or railway.
            head = rows[0] if rows else []
            if got or not any(head):
                continue
            for c, name in enumerate(head):
                if name and not _values(name):
                    pts, _bad = points("\n".join(r[c] for r in rows[1:] if c < len(r)))
                    if len(pts) >= 4:
                        extra[name.strip()] = pts
        raw = best
    elif ext == "pdf":
        import pdfplumber

        with pdfplumber.open(path) as pdf:
            rows = [r for pg in pdf.pages for r in _pdf_rows(pg)]
            raw = list(_table_rows(rows))
            if not raw:
                raw, how = _pdf_stream(pdf), "pdf-text"
    out = []
    for item, region, cond in raw:
        # Some PDFs use look-alike code points (U+2FBC for 高).
        name, rest = split_region(unicodedata.normalize("NFKC", region))
        cond = re.sub("[\u2e80-\u2fdf]", lambda m: unicodedata.normalize("NFKC", m.group()), cond)
        if not name and not _values(rest):
            continue
        disc = circle_of(rest) or circle_of(region)
        if disc:
            name = re.split(r"(?i)\s*circle\b", name)[0]
            out.append({"item": item.strip(), "name": name, "condition": cond.strip(), "geometry": MultiPolygon([circle(*disc)]),
                        "issues": [], "points": 1, "vertices": []})
            continue
        pts, issues = points(rest)
        if _garbled(name, rest):
            issues.append("座標文字有無法辨識的部分")
        if not pts:
            key = name.replace("總局", "局").replace(" ", "")
            pts = next((v for k, v in extra.items() if k.replace("總局", "局").replace(" ", "") == key), [])
            issues = [] if pts else issues
        geom, why = area_from_points(pts, must_close=True) if pts else (None, ["公告未附座標"])
        out.append({"item": item.strip(), "name": name, "condition": cond.strip(), "geometry": geom,
                    "issues": issues + why, "points": len(pts),
                    "vertices": pts})
    return out, how


def completes(cut: List[Point], ring: List[Point]) -> bool:
    """True when the points left in a cut-off cell are exactly the start of a complete older outline."""
    return 4 <= len(cut) < len(ring) and all(_metres(a, b) < 0.5 for a, b in zip(cut, ring))


def pdf_text(path: Path, max_pages: int = 6) -> str:
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        return "\n".join((p.extract_text() or "") for p in pdf.pages[:max_pages])


# ---------------------------------------------------------------- event attachments


def _radius(text: str) -> Optional[float]:
    m = re.search(r"(?:半徑|方圓)\s*(?:約|為)?[:：]?\s*(\d+(?:\.\d+)?)\s*(公里|公尺|米|[mM](?![a-z])|[kK][mM])?", text)
    if not m:
        return None
    r = float(m.group(1)) * (1000 if (m.group(2) or "").lower() in ("公里", "km") else 1)
    return r if 20 <= r <= 20000 else None


def _one_area(text: str, radius: Optional[float]) -> Tuple[Optional[MultiPolygon], List[str]]:
    pts, issues = points(text)
    uniq = list(dict.fromkeys(pts))
    if len(uniq) == 1:
        if radius:
            return MultiPolygon([circle(uniq[0], radius)]), issues
        return None, issues + ["只有一個點且沒有半徑"]
    g, why = area_from_points(pts)
    return g, issues + why


def event_area(path: Path) -> Tuple[Optional[MultiPolygon], List[str], str]:
    """(area, issues, text) of one event attachment. Table rows are kept apart so that two areas never merge."""
    import pdfplumber

    if path.suffix != ".pdf":
        return None, [f"不支援的附件格式 {path.suffix}"], ""
    with pdfplumber.open(path) as pdf:
        text = "\n".join((p.extract_text() or "") for p in pdf.pages[:8])
        rows = [[c or "" for c in r] for p in pdf.pages[:8] for t in p.extract_tables() for r in t]
    if len(re.sub(r"\s", "", text)) < 20:
        return None, ["掃描影像，沒有文字層"], ""
    areas, issues = [], []
    cells = [(c, r) for r in rows for c in r if len(points(c)[0]) >= 1]
    if cells and sum(len(points(c)[0]) for c, _ in cells) >= len(points(text)[0]):
        for c, r in cells:
            radii = [float(x) for x in r if re.fullmatch(r"\s*\d{2,5}(?:\.\d+)?\s*", x) and 20 <= float(x) <= 20000]
            g, why = _one_area(c, _radius(c + " ".join(r)) or (radii[0] if len(radii) == 1 else None))
            issues += why
            if g is not None:
                areas.append(g)
    elif points(text)[0]:
        g, why = _one_area(text, _radius(text))
        issues += why
        if g is not None:
            areas.append(g)
    else:
        return None, ["附件沒有座標"], text
    if not areas:
        return None, issues, text
    u = unary_union(areas)
    return (MultiPolygon([u]) if u.geom_type == "Polygon" else u), issues, text
