"""discover.py: the weekly area sweep that finds ships we were not following (spec 2026-12-03-ship-discovery)."""
import datetime as dt
import urllib.error

import pandas as pd
import pytest

import discover

D = dt.date
BOX = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}
BAD = {"type": "Polygon", "coordinates": [[[5, 5], [6, 5], [6, 6], [5, 6], [5, 5]]]}


def ev(gfw_type, port_km, mmsi="412000001", kind="loitering", hours=10, start="2026-06-01T00:00:00.000Z"):
    t0 = pd.Timestamp(start)
    return {"type": kind, "start": t0.isoformat(), "end": (t0 + pd.Timedelta(hours=hours)).isoformat(),
            "position": {"lat": 10.0, "lon": -140.0}, "distances": {"startDistanceFromPortKm": port_km},
            "vessel": {"ssvid": mmsi, "id": "vid" + mmsi, "name": "SHIP " + mmsi, "flag": "CHN", "type": gfw_type}}


def events_for(mmsi, gfw_type, stops, hours_each, areas, kind="loitering"):
    rows = []
    for i in range(stops):
        t0 = pd.Timestamp("2026-05-01", tz="UTC") + pd.Timedelta(days=7 * i)
        rows.append({"mmsi": mmsi, "vessel_id": "vid" + mmsi, "name": "SHIP " + mmsi, "flag": "CHN", "gfw_type": gfw_type,
                     "kind": kind, "start": t0, "end": t0 + pd.Timedelta(hours=hours_each), "hours": float(hours_each),
                     "lat": 10.0, "lon": -140.0, "area": areas[i % len(areas)]})
    return pd.DataFrame(rows)


# ---------- Task 1: areas, parsing, scoring -------------------------------------------------------------------------

def test_areas_cover_resource_regions_and_national_zones():
    a = discover.areas()
    names = {x["name"] for x in a}
    assert "Clarion-Clipperton Zone" in names and any("Cook Islands" in n for n in names)
    assert not any("pre-salt" in n for n in names)                    # oil and gas regions are not swept
    assert all(x["geometry"]["type"] in ("Polygon", "MultiPolygon") for x in a)


def test_area_across_180_is_split():
    polys = discover.box_polygons(170, -20, -170, -10)          # min_lon > max_lon: crosses 180
    assert len(polys) == 2 and all(-180 <= x <= 180 for p in polys for x, _ in p["coordinates"][0])
    assert len(discover.box_polygons(-160, 0, -115, 23)) == 1


def test_parse_keeps_work_at_sea_and_drops_fishing_and_harbour():
    page = {"entries": [ev("seismic_vessel", port_km=300), ev("fishing", port_km=300), ev("other_non_fishing", port_km=10)]}
    rows = discover.parse_events(page, "CCZ")
    assert [r["gfw_type"] for r in rows] == ["seismic_vessel"] and rows[0]["area"] == "CCZ"
    assert rows[0]["mmsi"] == "412000001" and rows[0]["hours"] == 10


def test_parse_tolerates_missing_fields():
    assert discover.parse_events({"entries": [{"type": "loitering"}, {"vessel": None}]}, "X") == []
    assert discover.parse_events({}, "X") == []


def test_score_seismic_ship_passes_and_tanker_does_not():
    df = events_for("412000001", "seismic_vessel", stops=12, hours_each=20, areas=["CCZ", "Prime Crust Zone (west)"])
    df = pd.concat([df, events_for("355000002", "bunker", stops=12, hours_each=20, areas=["CCZ"])])
    s = discover.score_ships(df).set_index("mmsi")
    assert s.loc["412000001", "passes"] and not s.loc["355000002", "passes"]
    assert "12 stops" in s.loc["412000001", "why"] and "CCZ" in s.loc["412000001", "why"]


def test_gaps_count_areas_not_hours():
    df = events_for("412000001", "seismic_vessel", stops=2, hours_each=12, areas=["A"], kind="loitering")
    df = pd.concat([df, events_for("412000001", "seismic_vessel", stops=1, hours_each=50, areas=["B"], kind="gap")])
    r = discover.score_ships(df).iloc[0]
    assert r["hours"] == 24 and r["stops"] == 2 and r["areas"] == "A;B"


def test_ship_without_mmsi_never_passes():
    r = discover.score_ships(events_for("", "seismic_vessel", stops=20, hours_each=30, areas=["A"])).iloc[0]
    assert not r["passes"] and r["why"].startswith("no MMSI")
