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


# ---------- Task 2: sweep and library update ------------------------------------------------------------------------

def small_library(tmp_path):
    lib = tmp_path / "library"
    (lib / "tracks").mkdir(parents=True)
    pd.DataFrame([{"name": "Sonne", "flag": "Germany", "mmsi": "211627240", "imo": "", "callsign": "", "built": "",
                   "ship_type": "Research vessel", "operator": "", "notes": "", "source": "",
                   "track_file": "gfw_211627240.csv"}]).to_csv(lib / "vessels.csv", index=False)
    return lib


def scores(*rows):
    return pd.DataFrame([{"mmsi": m, "vessel_id": "vid" + m, "name": "SHIP " + m, "flag": "CHN", "gfw_type": "seismic_vessel",
                          "hours": 300.0, "stops": 12, "areas": "CCZ", "score": s, "passes": p,
                          "why": "12 stops (300 h) in CCZ, May – Nov 2026"} for m, p, s in rows])


def test_sweep_pages_and_collects_every_area(monkeypatch):
    calls = []

    def post(url, body):
        calls.append((url, body["datasets"][0]))
        return {"entries": [ev("seismic_vessel", 300)], "nextOffset": 1000 if "offset=0" in url else None}
    monkeypatch.setattr(discover, "areas", lambda: [{"name": "A", "geometry": BOX}, {"name": "B", "geometry": BOX}])
    df, failed = discover.sweep("T", D(2025, 12, 1), D(2026, 11, 29), post=post)
    assert len(calls) == 8 and failed == [] and set(df["area"]) == {"A", "B"}


def test_one_failing_area_does_not_stop_the_sweep(monkeypatch):
    def post(url, body):
        if body["geometry"] is BAD:
            raise urllib.error.HTTPError(url, 503, "down", {}, None)
        return {"entries": [ev("seismic_vessel", 300)]}
    monkeypatch.setattr(discover, "areas", lambda: [{"name": "A", "geometry": BAD}, {"name": "B", "geometry": BOX}])
    df, failed = discover.sweep("T", D(2025, 12, 1), D(2026, 11, 29), post=post)
    assert failed == ["A"] and set(df["area"]) == {"B"}


def test_new_ship_is_added_with_a_library_row(tmp_path):
    lib = small_library(tmp_path)
    n = discover.update_library(scores(("412000001", True, 0.8)), lib, D(2026, 12, 7))
    cat = pd.read_csv(lib / "vessels.csv", dtype=str).fillna("")
    row = cat[cat["mmsi"] == "412000001"].iloc[0]
    assert n["added"] == 1 and n["new"] == 1 and row["track_file"] == "gfw_412000001.csv"
    assert row["notes"].startswith("Discovered 2026-12-07 by the area sweep:")
    d = pd.read_csv(lib / "discovered.csv", dtype=str).set_index("mmsi")
    assert d.loc["412000001", "status"] == "added" and d.loc["412000001", "first_seen"] == "2026-12-07"


def test_known_ship_is_marked_known_not_duplicated(tmp_path):
    lib = small_library(tmp_path)
    discover.update_library(scores(("211627240", True, 0.9)), lib, D(2026, 12, 7))
    cat = pd.read_csv(lib / "vessels.csv", dtype=str).fillna("")
    assert (cat["mmsi"] == "211627240").sum() == 1
    assert cat.loc[cat["mmsi"] == "211627240", "track_file"].iloc[0] == "gfw_211627240.csv"
    assert pd.read_csv(lib / "discovered.csv", dtype=str).set_index("mmsi").loc["211627240", "status"] == "known"


def test_cap_keeps_best_and_never_removes(tmp_path, monkeypatch):
    monkeypatch.setattr(discover, "CAP", 2)
    lib = small_library(tmp_path)
    discover.update_library(scores(("412000001", True, 0.5), ("412000002", True, 0.6)), lib, D(2026, 12, 7))
    n = discover.update_library(scores(("412000003", True, 0.9)), lib, D(2026, 12, 14))
    d = pd.read_csv(lib / "discovered.csv", dtype=str).set_index("mmsi")
    assert n["added"] == 0 and d.loc["412000003", "status"] == "passed" and d.loc["412000001", "status"] == "added"


def test_passed_ship_that_later_passes_is_added_and_keeps_first_seen_of_adding(tmp_path):
    lib = small_library(tmp_path)
    discover.update_library(scores(("412000001", False, 0.2)), lib, D(2026, 12, 7))
    discover.update_library(scores(("412000001", True, 0.6)), lib, D(2026, 12, 14))
    d = pd.read_csv(lib / "discovered.csv", dtype=str).set_index("mmsi")
    assert d.loc["412000001", "status"] == "added" and d.loc["412000001", "first_seen"] == "2026-12-14"


def test_second_sweep_keeps_first_seen_and_updates_last_seen(tmp_path):
    lib = small_library(tmp_path)
    discover.update_library(scores(("412000001", True, 0.6)), lib, D(2026, 12, 7))
    n = discover.update_library(scores(("412000001", True, 0.7)), lib, D(2026, 12, 14))
    d = pd.read_csv(lib / "discovered.csv", dtype=str).set_index("mmsi")
    assert n["new"] == 0 and d.loc["412000001", "first_seen"] == "2026-12-07" and d.loc["412000001", "last_seen"] == "2026-12-14"
    assert (pd.read_csv(lib / "vessels.csv", dtype=str)["mmsi"] == "412000001").sum() == 1


# ---------- Task 3: groups, aisstream order, track pull -------------------------------------------------------------

def _lib_with_discovered(tmp_path):
    lib = small_library(tmp_path)                          # Sonne 211627240, not on the watchlist below
    discover.update_library(scores(("412000001", True, 0.9)), lib, D(2026, 12, 7))
    pd.DataFrame({"name": ["Watch Ship"], "MMSI": ["563000003"], "flag": ["SGP"]}).to_csv(lib / "watch.csv", index=False)
    return lib


def test_discovered_ships_are_candidates_kept_apart_from_known_mining_ships(tmp_path, monkeypatch):
    from webapp import data
    lib = _lib_with_discovered(tmp_path)
    cat = pd.read_csv(lib / "vessels.csv", dtype=str)
    cat.loc[len(cat)] = {**{c: "" for c in cat.columns}, "name": "Watch Ship", "mmsi": "563000003"}
    cat.to_csv(lib / "vessels.csv", index=False)
    monkeypatch.setattr(data, "LIBRARY", lib)
    monkeypatch.setattr(data, "WATCHLIST", lib / "watch.csv")
    got = data.library().set_index("mmsi")
    assert got.loc["412000001", "candidate"] and not got.loc["412000001", "mining"]
    assert got.loc["563000003", "mining"] and not got.loc["563000003", "candidate"]
    assert not got.loc["211627240", "mining"] and not got.loc["211627240", "candidate"]
    assert not got.loc["412000001", "watchlist"]        # never shown as on the watchlist
    assert str(lib / "discovered.csv") in {f for f, _ in data.library_files()}
    lib_df = data.library().assign(has_data=True)
    assert set(data.select_ships(lib_df, "candidates")["mmsi"]) == {"412000001"}
    assert set(data.select_ships(lib_df, "mining")["mmsi"]) == {"563000003"}
    assert data.GROUPS["candidates"] == "Candidate vessels" and list(data.GROUPS)[:2] == ["mining", "candidates"]


def test_followed_mmsis_puts_watchlist_then_discovered_first(tmp_path, monkeypatch):
    import ais_live
    lib = _lib_with_discovered(tmp_path)
    cat = pd.read_csv(lib / "vessels.csv", dtype=str)
    cat.loc[len(cat)] = {"name": "Watch Ship", "mmsi": "563000003"}
    cat.to_csv(lib / "vessels.csv", index=False)
    monkeypatch.setattr(ais_live, "WATCHLIST", lib / "watch.csv")
    assert ais_live.followed_mmsis(lib)[:2] == ["563000003", "412000001"]


def test_discovered_ships_join_the_watchlist_track_pull(tmp_path):
    lib = _lib_with_discovered(tmp_path)
    w = discover.as_watchlist(lib)
    assert list(w["mmsi"]) == ["412000001"] and w["gfw_type"].iloc[0] == "seismic_vessel" and w["flag3"].iloc[0] == "CHN"


# ---------- Task 6: tuning after the first real sweep ---------------------------------------------------------------

def test_parse_drops_fishing_buoys_by_name():
    page = {"entries": [ev("", 300, mmsi="412000003"), ev("", 300, mmsi="412000004"), ev("", 300, mmsi="412000005"),
                        ev("other_non_fishing", 300, mmsi="412000006")]}
    for e, name in zip(page["entries"], ["IMULA 0564NBO NET 12", "WANGBIAO-9543  100%", "210700207", "TANGAROA"]):
        e["vessel"]["name"] = name
    assert [r["name"] for r in discover.parse_events(page, "X")] == ["TANGAROA"]


def test_identity_types_reads_classes_and_gears():
    search = {"entries": [{"combinedSourcesInfo": [{"shiptypes": [{"name": "OTHER_NON_FISHING"}],
                                                    "geartypes": [{"name": "TANKER"}, {"name": "DRIFTING_LONGLINES"}]}]}]}
    assert discover.identity_types(search) == {"other_non_fishing", "tanker", "drifting_longlines"}
    assert discover.identity_types({}) == set()


def test_refine_scores_down_tankers_carriers_and_fishing_but_not_research():
    df = pd.concat([events_for(m, "other_non_fishing", stops=12, hours_each=30, areas=["A", "B", "C"])
                    for m in ("412000001", "412000002", "412000003", "412000004")])
    s = discover.score_ships(df)
    assert s["passes"].all()
    types = {"412000001": {"other_non_fishing"}, "412000002": {"other_non_fishing", "tanker"},
             "412000003": {"carrier"}, "412000004": {"fishing", "drifting_longlines"}}
    r = discover.refine(s, lambda m: types[m]).set_index("mmsi")
    assert r.loc["412000001", "passes"] and r.loc["412000001", "gfw_type"] == "other_non_fishing"
    assert not r.loc["412000002", "passes"] and r.loc["412000002", "gfw_type"] == "tanker"
    assert not r.loc["412000003", "passes"] and not r.loc["412000004", "passes"]
    assert r.loc["412000004", "gfw_type"] == "fishing"


def test_refine_holds_back_a_ship_whose_lookup_fails_until_next_week():
    s = discover.score_ships(events_for("412000001", "other_non_fishing", stops=12, hours_each=30, areas=["A", "B", "C"]))
    def boom(m):
        raise TimeoutError("slow")
    r = discover.refine(s, boom).iloc[0]
    assert not r["passes"] and r["why"].startswith("not checked yet")


def test_refine_skips_ships_already_followed_and_stops_at_the_budget():
    df = pd.concat([events_for(m, "other_non_fishing", stops=12, hours_each=30, areas=["A", "B", "C"])
                    for m in ("412000001", "412000002", "412000003")])
    seen = []
    def lookup(m):
        seen.append(m)
        return {"tanker"}
    r = discover.refine(discover.score_ships(df), lookup, skip={"412000001"}, budget_s=0).set_index("mmsi")
    assert seen == [] and r.loc["412000001", "passes"]            # already followed: kept, not looked up
    assert not r.loc["412000002", "passes"] and r.loc["412000002", "why"].startswith("not checked yet")


def test_ship_without_a_name_never_passes():
    df = events_for("412000001", "other_non_fishing", stops=12, hours_each=30, areas=["A", "B", "C"])
    df["name"] = ""
    assert not discover.score_ships(df).iloc[0]["passes"]


def test_parse_drops_more_buoy_brands():
    for name in ("IMULA 1558MTR-B-9", "NETFISH77-01      9V"):
        page = {"entries": [ev("", 300, mmsi="412000003")]}
        page["entries"][0]["vessel"]["name"] = name
        assert discover.parse_events(page, "X") == []


def test_post_retries_a_dropped_connection_and_a_read_timeout(monkeypatch):
    calls = []

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"entries": []}'

    def fake_urlopen(req, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionResetError(54, "Connection reset by peer")
        if len(calls) == 2:
            raise TimeoutError("The read operation timed out")
        return Resp()
    monkeypatch.setattr(discover.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(discover.time, "sleep", lambda s: None)
    assert discover._post("t")("http://x", {}) == {"entries": []} and len(calls) == 3


def test_okinawa_trough_is_swept_in_tight_boxes_along_the_trough_not_the_shelf():
    a = {x["name"]: x["geometry"] for x in discover.areas()}
    assert "Okinawa Trough" not in a and "Prime Crust Zone (west)" in a        # the whole 122-130E box is not swept
    oki = {n: g for n, g in a.items() if n.startswith("Okinawa Trough (")}
    assert len(oki) == 3
    for g in oki.values():
        lons = [x for x, _ in g["coordinates"][0]]
        lats = [y for _, y in g["coordinates"][0]]
        assert min(lons) >= 122 and max(lons) <= 128.5 and max(lats) - min(lats) <= 2.0 and max(lons) - min(lons) <= 2.1


def test_mmsi_without_a_country_code_counts_as_no_mmsi():
    page = {"entries": [ev("other_non_fishing", 300, mmsi=m) for m in ("100000002", "900000009", "770000001")]}
    assert [r["mmsi"] for r in discover.parse_events(page, "X")] == ["", "", "770000001"]


def test_garbled_name_counts_as_no_name():
    for name, ok in (("SCN)F/IE*L`W0@$A62A3", False), ("HZ#W=F_@A@.97L0?Z***", False),
                     ("ANGELES ALVARINO@@:", True), ("C/S RENE DESCARTES", True)):
        df = events_for("412000001", "other_non_fishing", stops=12, hours_each=30, areas=["A", "B", "C"])
        df["name"] = name
        assert discover.score_ships(df).iloc[0]["passes"] == ok, name


def test_why_says_one_stop_not_one_stops():
    r = discover.score_ships(events_for("412000001", "seismic_vessel", stops=1, hours_each=30, areas=["A"])).iloc[0]
    assert r["why"].startswith("1 stop (")


def test_sunday_workflow_commits_everything_discover_writes():
    from pathlib import Path
    text = (Path(discover.HERE) / ".github" / "workflows" / "discover_weekly.yml").read_text()
    sweep = text[text.index("  sweep:"):text.index("  console:")]
    for path in ("library/discovered.csv", "library/vessels.csv", "library/gfw_status.json", "library/tracks",
                 "library/gfw_vessel_info.csv", "library/gfw_events.csv"):
        assert path in sweep, path
    assert "python discover.py" in sweep and "GFW_TOKEN" in sweep


def test_flag_codes_become_port_list_country_names():
    import gfw_fetch
    assert gfw_fetch.flag_name("IDN") == "Indonesia"
    assert gfw_fetch.flag_name("nam") == "Namibia"
    assert gfw_fetch.flag_name("MAR") == "Morocco"
    assert gfw_fetch.flag_name("VCT") == "Saint Vincent and the Grenadines (Windward Islands)"
    assert gfw_fetch.flag_name("", "636020927") == "Liberia"        # no flag code: the MMSI's country
    assert gfw_fetch.flag_name("CHN") == "China"
    assert gfw_fetch.flag_name("", "") == ""


def test_library_flags_are_port_list_country_names():
    """Home-country ports are found by comparing the flag with the port list's country names."""
    from pathlib import Path
    import port_intel
    lib = pd.read_csv(Path(__file__).resolve().parent.parent / "library" / "vessels.csv", dtype=str).fillna("")
    names = set(port_intel.port_countries())
    odd = sorted({f for f in lib["flag"] if f and f not in names})
    assert not odd, odd


# ---------- candidate review: near-shore mining apart, analyst decisions applied ------------------------------------

def test_nearshore_only_when_every_area_is_a_shallow_shelf_site():
    assert discover.is_nearshore("Bangka-Belitung tin")
    assert discover.is_nearshore("Namibia / South Africa diamonds;Namibian shelf phosphate")
    assert not discover.is_nearshore("Bangka-Belitung tin;Clarion-Clipperton Zone")   # also worked in the deep sea
    assert not discover.is_nearshore("Clarion-Clipperton Zone") and not discover.is_nearshore("")


def _lib_with_candidates(tmp_path):
    lib = small_library(tmp_path)
    s = scores(("412000001", True, 0.9), ("525000002", True, 0.8), ("525000003", True, 0.7))
    s.loc[1, "areas"] = "Bangka-Belitung tin"
    discover.update_library(s, lib, D(2026, 12, 7))
    pd.DataFrame({"name": ["Watch Ship"], "MMSI": ["563000003"], "flag": ["SGP"]}).to_csv(lib / "watch.csv", index=False)
    return lib


def test_nearshore_candidates_get_their_own_group(tmp_path, monkeypatch):
    from webapp import data
    lib = _lib_with_candidates(tmp_path)
    monkeypatch.setattr(data, "LIBRARY", lib)
    monkeypatch.setattr(data, "WATCHLIST", lib / "watch.csv")
    got = data.library().assign(has_data=True)
    assert set(data.select_ships(got, "candidates")["mmsi"]) == {"412000001", "525000003"}
    assert set(data.select_ships(got, "nearshore")["mmsi"]) == {"525000002"}
    assert list(data.GROUPS)[:3] == ["mining", "candidates", "nearshore"] and data.GROUPS["nearshore"] == "Near-shore mining"


def test_apply_reviews_promotes_rejects_and_keeps(tmp_path):
    lib = _lib_with_candidates(tmp_path)
    reviews = pd.DataFrame({"mmsi": ["412000001", "525000003", "525000002", "999999999"],
                            "name": ["A", "B", "C", "D"],
                            "decision": ["promote", "not relevant", "keep watching", "promote"]})
    n = discover.apply_reviews(reviews, lib, lib / "watch.csv", D(2026, 12, 10))
    assert n == {"promoted": 1, "rejected": 1, "kept": 1, "unknown": 1}
    w = pd.read_csv(lib / "watch.csv", dtype=str)
    assert set(w["MMSI"]) == {"563000003", "412000001"} and list(w.columns) == ["name", "MMSI", "flag"]
    d = discover.discovered(lib).set_index("mmsi")
    assert d.loc["525000003", "status"] == "rejected" and d.loc["525000002", "status"] == "added"
    assert "525000003" not in discover.added_mmsis(lib)
    again = discover.apply_reviews(reviews, lib, lib / "watch.csv", D(2026, 12, 11))   # applying twice changes nothing
    assert again["promoted"] == 0 and len(pd.read_csv(lib / "watch.csv")) == 2


def test_a_rejected_ship_stays_rejected_when_the_sweep_sees_it_again(tmp_path):
    lib = _lib_with_candidates(tmp_path)
    discover.apply_reviews(pd.DataFrame({"mmsi": ["525000003"], "decision": ["not relevant"]}), lib, lib / "watch.csv",
                           D(2026, 12, 10))
    discover.update_library(scores(("525000003", True, 0.95)), lib, D(2026, 12, 13))
    assert discover.discovered(lib).set_index("mmsi").loc["525000003", "status"] == "rejected"


def test_apply_reviews_missing_file_explains_instead_of_crashing(tmp_path, capsys):
    rc = discover.main(["--apply-reviews", str(tmp_path / "candidate_reviews.csv")])
    out = capsys.readouterr().out
    assert rc == 1 and "No reviews file" in out and "Export candidate reviews" in out


def test_promoted_ship_fills_the_watchlist_columns_gfw_fetch_reads(tmp_path):
    import gfw_fetch
    lib = _lib_with_candidates(tmp_path)
    cols = ["name", "MMSI", "flag", "flag translated", "GFW vessel type", "GFW gear type", "vesselId", "dataset"]
    pd.DataFrame([["Watch Ship", "563000003", "SGP", "Singapore", "Other", "Other", "x", "d"]], columns=cols).to_csv(lib / "watch.csv", index=False)
    discover.apply_reviews(pd.DataFrame({"mmsi": ["412000001"], "decision": ["promote"]}), lib, lib / "watch.csv", D(2026, 12, 10))
    row = pd.read_csv(lib / "watch.csv", dtype=str).fillna("").set_index("MMSI").loc["412000001"]
    assert row["flag"] == "CHN" and row["flag translated"] == "China" and row["GFW vessel type"] == "Seismic vessel"
    assert row["vesselId"] == "vid412000001"
    assert gfw_fetch.read_watchlist(lib / "watch.csv").set_index("mmsi").loc["412000001", "gfw_type"] == "seismic_vessel"


def test_parsed_events_keep_the_gfw_vessel_id_and_score():
    """parse_events -> score_ships end to end (the scoring tests build their own frames)."""
    page = {"entries": [ev("seismic_vessel", 300, start=f"2026-0{m}-01T00:00:00.000Z", hours=30) for m in range(3, 8)]}
    rows = discover.parse_events(page, "CCZ")
    assert rows and all(r["vessel_id"] == "vid412000001" for r in rows)
    sc = discover.score_ships(pd.DataFrame(rows))
    assert len(sc) == 1 and sc.iloc[0]["vessel_id"] == "vid412000001"
