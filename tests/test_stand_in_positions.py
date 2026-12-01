"""Stand-in positions (aisstream, GFW events: ais_live.py) are not continuous coverage: no 'dark' gaps next to them,
and a station made of one repeated GFW event position is not scored as a tight, confirmed station."""
import pandas as pd

import cables
import intel
import survey_pattern_detector as spd
import track_events


def _tr(times, feeds, lat=0.0, lon=0.0):
    return pd.DataFrame({"time": pd.to_datetime(times), "lat": lat, "lon": lon, "speed_kn": 0.2, "feed": feeds})


def test_standardize_keeps_the_source_column_as_feed():
    raw = pd.DataFrame({"Timestamp": ["2026-11-20 10:00:00", "2026-11-20 11:00:00"], "Latitude": [1, 1], "Longitude": [2, 2],
                        "MMSI": ["412018330"] * 2, "Source": [None, "gfw_event"]})
    std, _ = spd.standardize(raw, "gfw_412018330")
    assert list(std["feed"]) == ["", "gfw_event"]
    assert list(spd.standardize(raw.drop(columns="Source"), "x")[0]["feed"]) == ["", ""]


def test_no_ais_gap_next_to_a_stand_in():
    real = _tr(["2026-11-01 00:00", "2026-11-02 00:00"], ["", ""])
    assert len(track_events.ais_gaps(real)) == 1
    mixed = _tr(["2026-11-01 00:00", "2026-11-02 00:00", "2026-11-04 00:00"], ["", "gfw_event", "aisstream"])
    assert len(track_events.ais_gaps(mixed)) == 0


def test_no_dark_cable_episode_next_to_a_stand_in(monkeypatch):
    on_cable = [{"id": "c", "name": "Cable", "km": 1.0}]
    monkeypatch.setattr(cables, "_near_many", lambda lat, lon, km: [on_cable for _ in lat])
    times = ["2026-11-01 00:00", "2026-11-01 10:00"]
    assert [e["kind"] for e in cables.watch(_tr(times, ["", ""], 10, 10), [])] == ["dark"]
    assert [e["kind"] for e in cables.watch(_tr(times, ["", "gfw_event"], 10, 10), [])] == []


def test_station_from_one_event_position_is_not_scored_as_tight_and_confirmed():
    st = pd.Series({"start": pd.Timestamp("2026-11-20"), "end": pd.Timestamp("2026-11-23"), "hours": 72.0, "r95_km": 0.0,
                    "median_kn": 0.2, "net_km": 0.0})
    gfw = {"hours": 72.0, "overlap": 1.0}
    real, _ = intel.station_confidence(st, "research", gfw)
    ev, parts = intel.station_confidence(pd.concat([st, pd.Series({"from_events": True})]), "research", gfw)
    assert ev < real
    assert dict((lab, v) for lab, v, _ in parts)["Tight radius"] == 0.5
    track = _tr(pd.date_range("2026-11-20", "2026-11-23", freq="h"), "gfw_event")
    assert intel.from_events(pd.DataFrame([st]), track) == [True]
    assert intel.from_events(pd.DataFrame([st]), track.assign(feed="")) == [False]
