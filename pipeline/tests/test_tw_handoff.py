import pytest
from shapely.geometry import MultiPolygon, box

from airspace_etl import tw_handoff as H


def _doc(checked):
    mp = MultiPolygon([box(121, 25, 121.1, 25.1)])
    return {"format": H.FORMAT, "generated_utc": checked, "checked_utc": checked,
            "zones": [{"zone_id": c, "category": c, "volumes": [{"multipolygon": mp}]} for c in H.REQUIRED],
            "completeness": [("TW", "x")], "waivers": [], "files": {n: "{}" for n in H.FILES}}


def test_round_trip(tmp_path):
    H.write(tmp_path / "a.gz", _doc(1000))
    got = H.load(tmp_path / "a.gz", 1000 + 3600)
    assert got["zones"][0]["volumes"][0]["multipolygon"].equals(_doc(1000)["zones"][0]["volumes"][0]["multipolygon"])
    assert got["completeness"] == [("TW", "x")]


def test_old_or_incomplete_is_refused(tmp_path):
    H.write(tmp_path / "a.gz", _doc(1000))
    with pytest.raises(ValueError):
        H.load(tmp_path / "a.gz", 1000 + H.MAX_AGE + 1)
    doc = _doc(1000)
    doc["zones"] = doc["zones"][:1]
    H.write(tmp_path / "b.gz", doc)
    with pytest.raises(ValueError):
        H.load(tmp_path / "b.gz", 1000)
