"""Offline checks of the Taiwan announcement parser, versioning and the publish guard."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from shapely.geometry import MultiPolygon, Polygon, mapping, shape

from airspace_etl import tw_ann_build as B, tw_ann_collect as C, tw_ann_parse as P
from airspace_etl import extra_adapters as E
from airspace_etl.carry_over import carry_over, load_published, shrunk
from airspace_etl.pack_builder import write_sqlite_pack

TPE = timezone(timedelta(hours=8))


def at(*a):
    return int(datetime(*a, tzinfo=TPE).timestamp())


SQUARE = "1212500, 251000; 1212600, 251000; 1212600, 251100; 1212500, 251100; 1212500, 251000;"


def test_points_are_degrees_minutes_seconds():
    pts, issues = P.points("1212630.5, 251045.25;")
    assert not issues
    assert pts[0] == pytest.approx((121 + 26 / 60 + 30.5 / 3600, 25 + 10 / 60 + 45.25 / 3600))


def test_cut_off_outline_is_not_drawn_as_if_complete():
    pts, _ = P.points(SQUARE)
    geom, issues = P.area_from_points(pts, must_close=True)
    assert geom is not None and not issues
    _, issues = P.area_from_points(pts[:-1], must_close=True)
    assert P.CUT in issues


def test_older_outline_completes_only_an_exact_start():
    ring = P.points(SQUARE)[0]
    assert P.completes(ring[:4], ring)
    moved = [(x + 0.001, y) for x, y in ring[:4]]
    assert not P.completes(moved, ring)
    assert not P.completes(ring[:3], ring)


def test_new_year_notice_crosses_the_year_in_taipei_time():
    w = P.notice_windows("主旨：公告「2027桃園跨年晚會」自115年12月31日15時起至116年1月1日12時止，禁止遙控無人機飛航活動。依據：民用航空法。")
    assert w == [(at(2026, 12, 31, 15), at(2027, 1, 1, 12))]


def test_notice_without_a_date_gets_no_period():
    assert P.notice_windows("主旨：公告活動期間禁止遙控無人機飛航活動。依據：民用航空法。") == []


def _event(key, **kw):
    sq = shape(mapping(Polygon([(121.4, 25.1), (121.5, 25.1), (121.5, 25.2), (121.4, 25.2)])))
    return {"key": key, "title": "公告「淡水跨河煙火」禁止遙控無人機", "county": "新北市", "announcement_no": None,
            "published_at": "2026-10-30", "windows": [(at(2026, 12, 31), at(2027, 1, 1))], "geometry": sq, "issues": [],
            "sources": [{"name": key, "url": "https://example.org/" + key}], "attachments": [], "checked_copies": 1,
            "revision": False, "revoked": False, **kw}


def test_same_notice_from_two_sources_is_one():
    out = B._merge([_event("caa:1"), _event("miaoli:2")])
    assert len(out) == 1 and len(out[0]["sources"]) == 2 and not out[0]["issues"]


def test_contradicting_sources_go_to_review():
    other = _event("miaoli:2", windows=[(at(2026, 12, 30), at(2027, 1, 1))])
    out = B._merge([_event("caa:1"), other])
    assert len(out) == 1 and out[0]["issues"]
    assert B.event_status(out[0], at(2026, 12, 31, 12)) == "pending_review"


def test_status_follows_the_clock_and_end_is_exclusive():
    e = _event("caa:1")
    assert [B.event_status(e, t) for t in (at(2026, 12, 30), at(2026, 12, 31), at(2027, 1, 1) - 1, at(2027, 1, 1))] == [
        "scheduled", "active", "active", "expired"]
    assert B.event_status({**e, "revoked": True}, at(2026, 12, 31)) == "revoked"


def test_failing_source_keeps_earlier_records(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "_list_caa", lambda days: [
        {"key": "caa:1", "title": "公告「淡水煙火」", "url": "u", "published": "2026-10-30", "body": "", "attachments": []}])
    cfg = {"sources": [{"id": "caa_news", "name": "CAA", "kind": "caa", "url": "u"}]}
    C.collect(tmp_path, cfg, 1000)

    def boom(days):
        raise TimeoutError("down")

    monkeypatch.setattr(C, "_list_caa", boom)
    idx = C.collect(tmp_path, cfg, 2000)
    assert "caa:1" in idx["records"]
    s = idx["sources"]["caa_news"]
    assert s["last_success_utc"] == 1000 and s["last_checked_utc"] == 2000 and "down" in s["error"]


def test_shrunken_or_missing_packs_are_noticed():
    pub = {"prohibited_airspace": 100, "national_park": 10, "temporary_restriction": 5}
    assert shrunk(pub, {"prohibited_airspace": 95, "national_park": 10}) == []
    assert shrunk(pub, None) == ["missing"]
    assert shrunk(pub, {"prohibited_airspace": 2000}) == ["national_park: 10 -> 0"]


def test_lost_country_keeps_its_published_pack(tmp_path):
    poly = MultiPolygon([Polygon([(10, 50), (10.1, 50), (10.1, 50.1), (10, 50.1)],
                                 [[(10.02, 50.02), (10.04, 50.02), (10.04, 50.04)]])])
    z = E._zone("x:1", "XX", "prohibited_airspace", "prohibited", 100, name="A", source_id="s", source_url=None, license_="l",
                attribution="a", tz="UTC", volumes=[E._volume("x:1", 0, poly)], effect_raw=None, mapping_id=None, text=None,
                legal_basis=None, authority=None, eff_date=None, retrieved=1)
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir(), new.mkdir()
    sha = write_sqlite_pack(old / "x.sqlite", "xx_v1", "XX", "1", [z], completeness_rows=[], waiver_rows=[])
    entry = {"pack_id": "xx_v1", "path": "x.sqlite", "sha256": sha, "zones": 1}
    (old / "manifest.json").write_text(json.dumps({"packs": [entry]}))
    built, zones = [], {}
    notes = carry_over(old, load_published(old), new, built, zones)
    assert notes == ["xx_v1 (missing)"] and built == [entry]
    assert (new / "x.sqlite").read_bytes() == (old / "x.sqlite").read_bytes()
    back = zones["xx_v1"][0]["volumes"][0]["multipolygon"]
    assert back.symmetric_difference(z["volumes"][0]["multipolygon"]).area < 1e-9
    (old / "x.sqlite").write_bytes(b"tampered")
    with pytest.raises(ValueError):
        load_published(old)


def test_circles_need_exactly_one_centre_and_a_radius():
    (x, y), r = P.circle_of("1201732.23, 223742.61 半徑300m內")
    assert (round(x, 4), round(y, 4), r) == (120.2923, 22.6285, 300)
    (x, y), r = P.circle_of("Circle, radius 5KM,\ncentre 224046N 1202430E")
    assert (round(x, 4), round(y, 4), r) == (120.4083, 22.6794, 5000)
    assert P.circle_of("半徑 內") is None
    assert P.circle_of("1201732.23, 223742.61; 1201735, 223745; 半徑50m內") is None


def test_drill_periods_are_not_a_standing_ban():
    assert P.effect_of("經主管機關公告之演習期間或重大事件後，禁止從事遙控無人機活動。") == "conditional"
    assert P.effect_of("本區禁止遙控無人機飛航活動。") == "prohibited"


def test_new_table_waits_for_its_effective_date():
    assert B.effective_from("並自115年12月22日起生效") == at(2026, 12, 22)
    assert B.effective_from("沒有日期") is None


def test_hours_win_over_whole_days_of_the_same_dates():
    days, hours = [(at(2026, 12, 31), at(2027, 1, 2))], [(at(2026, 12, 31), at(2027, 1, 1, 5))]
    assert B._agree(days, hours) == hours == B._agree(hours, days)
    assert B._agree(hours, [(at(2026, 12, 30, 1), at(2027, 1, 1, 5))]) is None


def test_degrees_with_repeated_decimals_are_read_once():
    """Tamsui fireworks notice of 2026-10-30."""
    text = ("◆25°13'01.73北(N25.21715), 121°24'24.67東(E121.40685) ◆25°10'46.41北(N25.17956), 121°29'02.77東(E121.48410)"
            "◆25°07'44.05北(N25.12890), 121°27'02.26東(E121.45063) ◆25°08'50.63北(N25.14740), 121°23'39.56東(E121.39432)"
            "◆25°09'29.22北(N25.15812), 121°24'19.11東(E121.40531) ◆25°10‘44.73北(N25.17909), 121°22'47.03東(E121.37973)")
    pts, issues = P.points(text)
    assert len(pts) == 6 and not issues
    geom, issues = P.area_from_points(pts)
    assert not issues and geom.area > 0


SUBJECT = "主旨：公告「測試活動」%s禁止遙控無人機飛航活動。依據：民用航空法。"


def test_daily_hours_within_a_period():
    t = SUBJECT % "自116年3月1日至116年3月5日止，每日8時至17時"
    assert P.notice_windows(t) == [(at(2027, 3, 1), at(2027, 3, 6))]
    assert P.daily_hours(t) == [{"days": [], "start_local": "08:00", "end_local": "17:00"}]
    night = P.daily_hours(SUBJECT % "自116年3月1日至3月5日每週五、六晚上6時至翌日2時")
    assert night == [{"days": ["FRI", "SAT"], "start_local": "18:00", "end_local": "02:00"}]
    assert P.daily_hours(SUBJECT % "每週一至週五8時至17時")[0]["days"] == ["MON", "TUE", "WED", "THU", "FRI"]


@pytest.mark.parametrize("words", [
    "每日", "每日0時起至24時止，", "每日17時至8時", "每日8時至12時及每日13時至17時", "每週不定時", "開放時間每日8時至17時，其餘時間",
    "每月第一週8時至17時",
])
def test_unclear_hours_leave_the_ban_in_force_all_day(words):
    assert P.daily_hours(SUBJECT % words) == []


def test_a_missing_year_is_the_one_before_it_or_the_next():
    over = P.notice_windows(SUBJECT % "自115年12月31日18時起至1月1日2時止")
    assert over == [(at(2026, 12, 31, 18), at(2027, 1, 1, 2))]
    two = P.notice_windows(SUBJECT % "自115年12月31日18時至22時及1月1日5時至9時")
    assert two == [(at(2026, 12, 31, 18), at(2026, 12, 31, 22)), (at(2027, 1, 1, 5), at(2027, 1, 1, 9))]


def test_dates_that_were_not_understood_are_reported():
    t = SUBJECT % "自115年12月31日18時至22時及116年1月3日下午"
    assert P.unread_dates(t, P.notice_windows(t)) == ["1月3日"]
    ok = SUBJECT % "自115年12月31日15時起至116年1月1日12時止，"
    assert P.unread_dates(ok, P.notice_windows(ok)) == []


def test_event_zone_carries_its_daily_hours():
    hours = [{"days": [], "start_local": "08:00", "end_local": "17:00"}]
    z = B._event_zones([_event("caa:1", hours=hours)], at(2026, 12, 30))[0]
    assert json.loads(z["schedules_json"]) == hours and z["permanent"] == 0 and z["tz"] == "Asia/Taipei"
    # Only one of two copies names the hours: the ban stays in force all day.
    assert not B._merge([_event("caa:1", hours=hours), _event("miaoli:2", hours=[])])[0]["hours"]
