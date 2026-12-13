"""webapp.seatrace_export: our results in SeaTrace's data format (checked against SeaTrace's own data)."""
import json

import numpy as np
import pandas as pd
import pytest

from tests import seatrace_ref as ref
from webapp import data, seatrace_export as sx

needs_original = pytest.mark.skipif(not ref.available(), reason="SeaTrace.html not in ~/Downloads")
T0 = pd.Timestamp("2026-05-01T00:00Z")


@pytest.fixture(scope="module")
def blob():
    res = data.public_results("all", "6m")
    return sx.build_blob(res, data.library(), data.isa_zones())


@pytest.fixture(scope="module")
def reference():
    return json.loads(ref.blob())


def _keys(records, field=None):
    recs = [r for r in records if field is None or r.get(field) is not None]
    return set().union(*[set(r) for r in recs]) if recs else set()


@needs_original
def test_top_level_keys(blob, reference):
    assert set(reference) <= set(blob) and set(blob) - set(reference) <= {"extras"}


@needs_original
@pytest.mark.parametrize("key", ["vessels", "ports", "zones", "ree", "hotspots", "screened", "eezLines"])
def test_record_fields(blob, reference, key):
    if key == "zones" and not blob[key]:
        pytest.skip("ISA service unreachable during this run (zones are read live)")
    assert blob[key], key
    assert _keys(reference[key]) <= _keys(blob[key]), (key, _keys(reference[key]) - _keys(blob[key]))


@needs_original
def test_vessel_nested_fields(blob, reference):
    for field in ("calls", "gaps"):
        want = _keys([x for v in reference["vessels"] for x in v[field]])
        got = _keys([x for v in blob["vessels"] for x in v[field]])
        assert want <= got, (field, want - got)
    want = _keys([v["gfw"] for v in reference["vessels"] if v.get("gfw")])
    assert want <= _keys([v["gfw"] for v in blob["vessels"] if v.get("gfw")])
    want = _keys([e for v in reference["vessels"] if v.get("gfw") for e in v["gfw"]["events"]])
    assert want <= _keys([e for v in blob["vessels"] if v.get("gfw") for e in v["gfw"]["events"]])


@needs_original
def test_event_fields(blob, reference):
    for part in ("L", "S"):
        want = _keys([e for e in reference["events"] if part in e])
        got = _keys([e for e in blob["events"] if part in e])
        assert want - {"areaId", "status"} <= got, (part, want - got)
        assert _keys([e[part] for e in reference["events"] if part in e]) <= _keys([e[part] for e in blob["events"] if part in e])
    assert _keys([l for e in reference["events"] if "L" in e for l in e["L"]["lines"]]) <= \
        _keys([l for e in blob["events"] if "L" in e for l in e["L"]["lines"]])


@needs_original
def test_gfwval_fields(blob, reference):
    assert set(reference["gfwVal"]) <= set(blob["gfwVal"])


@needs_original
def test_vessel_ids_match_seatrace(blob, reference):
    theirs = {str(v["mmsi"]): v["id"] for v in reference["vessels"]}
    ours = {str(v["mmsi"]): v["id"] for v in blob["vessels"]}
    common = set(theirs) & set(ours)
    assert len(common) > 30 and all(theirs[m] == ours[m] for m in common)


def test_vessel_id_rule():
    assert sx.vessel_id("Hai Da Hao") == "haidahao" and sx.vessel_id("R.V Dong Fang Hong 2") == "rvdongfanghong2"


def test_track_roundtrip():
    tr = pd.DataFrame({"time": [T0 + pd.Timedelta(minutes=30 * k) for k in (0, 1, 2, 5, 9)],
                       "lat": [10.0, 10.013, 10.02, -5.5, -5.51], "lon": [150.0, 150.004, 150.009, 179.99, -179.98],
                       "speed_kn": [8.1, 8.0, 0.2, 12.3, 0.0]})
    back = sx.decode_track(sx.encode_track(tr, T0), T0)
    assert np.allclose(back["lat"], tr["lat"], atol=0.006) and np.allclose(back["lon"], tr["lon"], atol=0.006)
    assert (abs(back["time"] - tr["time"]) <= pd.Timedelta(minutes=30)).all()


def test_blob_size_under_6mb(blob):
    assert len(sx.to_json(blob).encode()) < 6_000_000


def test_script_tag_safe():
    text = sx.to_json({"vessels": [{"name": "</script><b>x"}]})
    assert "</script" not in text and json.loads(text)["vessels"][0]["name"] == "</script><b>x"


def test_event_ids_are_stable_ids(blob):
    res = data.public_results("all", "6m")
    assert {e["id"] for e in blob["events"]} == set(res["intel"]["detections"]["id"])


def test_events_reference_known_vessels_and_ports(blob):
    ids = {v["id"] for v in blob["vessels"]}
    assert all(e["vessel"] in ids for e in blob["events"])
    n = len(blob["ports"])
    assert all(0 <= c["port"] < n for v in blob["vessels"] for c in v["calls"])
    assert all(p["id"] == i for i, p in enumerate(blob["ports"]))


def test_isa_not_written(blob, tmp_path):
    import subprocess
    if not blob["zones"]:
        pytest.skip("ISA service unreachable")
    cid = blob["zones"][0]["id"]
    hits = subprocess.run(["git", "grep", "-l", f'"id": "{cid}"', "--", "."], capture_output=True, text=True,
                          cwd=data.HERE).stdout.strip()
    assert hits == ""


def test_extras_reference_case(blob):
    ref_ = blob["extras"]["reference"]
    assert "chikyu" in ref_
    c = ref_["chikyu"]
    assert [e["label"] for e in c["events"]][0].startswith("Departed Shimizu")
    site = c["gfw"]["site"]
    # GFW's loitering record for the Jan-Feb 2026 test: 17 Jan to 8 Feb, about 5,500 m deep
    assert pd.Timestamp(site["t0"], unit="ms", tz="UTC").date().isoformat() == "2026-01-17"
    assert pd.Timestamp(site["t1"], unit="ms", tz="UTC").date().isoformat() == "2026-02-08"
    assert -6200 < site["depth"] < -5000 and len(site["bbox"]) == 4 and c["sources"]


def test_extras_watch(blob):
    w = blob["extras"]["watch"]
    assert w and w[0]["vessel"] == "chikyu" and {"id", "title", "window", "basis", "expect"} <= set(w[0])


def test_extras_regression(blob):
    rg = blob["extras"]["regression"]
    rows, s = rg["rows"], rg["survey"]
    assert rows and all(len(r) == 5 for r in rows) and rg["note"]
    assert s["tp"] + s["fn"] == sum(1 for r in rows if r[1] == "Survey")
    assert s["tp"] + s["fp"] + s["fn"] + s["tn"] == len(rows)


def test_json_has_no_nan_or_infinity():
    text = sx.to_json({"a": float("nan"), "b": [1.0, float("inf")], "c": {"d": np.float64("nan")}, "e": pd.NA, "f": pd.NaT})
    assert "NaN" not in text and "Infinity" not in text
    assert json.loads(text) == {"a": None, "b": [1.0, None], "c": {"d": None}, "e": None, "f": None}


def test_real_blob_is_strict_json(blob):
    text = sx.to_json(blob)
    json.loads(text, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))


# ---------------------------------------------------------------- Survey Detector extras (Task 5)
def test_extras_ports_and_routes(blob):
    ports, routes = blob["extras"]["ports"], blob["extras"]["routes"]
    surveys = [e["id"] for e in blob["events"] if e["model"] == "LAWNMOWER_SURVEY"]
    assert surveys and any(eid in ports for eid in surveys)
    some = next(ports[e] for e in surveys if e in ports)
    item = (some["home"] or some["near"])[0]
    assert {"name", "country", "km", "h", "cat"} <= set(item)
    rid = next(e for e in surveys if e in routes)
    assert all(len(r["c"]) >= 2 and len(r["c"][0]) == 2 for r in routes[rid])


def test_extras_target_for_every_event(blob):
    t = blob["extras"]["target"]
    assert set(t) == {e["id"] for e in blob["events"]} and all(v["likely"] for v in t.values())


def test_extras_regions_watch_view(blob):
    x = blob["extras"]
    assert x["regions"] and len(x["regions"][0]["box"]) == 4
    vents = {v["name"]: v for v in x["vents"]}
    assert len(vents) >= 30 and vents["Kairei"]["region"] == "Central Indian Ridge" and vents["Kairei"]["depth"] == 2450
    assert isinstance(x["pred"], list) and isinstance(x["watchNoData"], list)
    assert all({"name", "country"} <= set(w) for w in x["watchNoData"])
    assert x["view"]["groups"] and x["view"]["windows"]
    assert set(x["analysisVessel"]) == {v["id"] for v in blob["vessels"]}


def test_json_has_no_raw_less_than():
    text = sx.to_json({"name": "<!--<script>x</script>"})
    assert "<" not in text and json.loads(text)["name"] == "<!--<script>x</script>"


def test_header_says_when_isa_missing():
    banner, _ = sx.header_text({"T0": "2026-05-01T00:00:00+00:00", "AS_OF": 100.0, "zones": []})
    assert "ISA contract areas unavailable" in banner
    banner, _ = sx.header_text({"T0": "2026-05-01T00:00:00+00:00", "AS_OF": 100.0, "zones": [{"id": "X"}]})
    assert "ISA contract areas (live)" in banner


def test_gfwval_counts_and_pull_date(blob):
    g = blob["gfwVal"]
    assert g["pulled"] and len(g["missed"]) == g["gfwMissed"]


def test_regression_read_from_file_without_running_the_detector(monkeypatch):
    def no_run(*a, **k):
        raise AssertionError("the page must not run the detector on the benchmarks")
    monkeypatch.setattr(data, "analyse", no_run)
    monkeypatch.setattr(data, "_run_analysis", no_run)
    sx._REGRESSION_CACHE.clear()
    rg = sx.regression()
    assert rg["rows"] and rg["note"]


def test_regression_file_is_current():
    """benchmarks/regression_results.json matches the detector and benchmarks as they are now
    (rebuild with: python scripts/build_regression.py)."""
    stored = json.loads(sx.REGRESSION_FILE.read_text())
    assert stored["stamp"] == sx.regression_stamp()
    fresh = sx.compute_regression()
    assert fresh["rows"] == stored["rows"] and fresh["survey"] == stored["survey"]


# ---------------------------------------------------------------- supply chain (supply_chain.py)
def test_extras_supply(blob):
    s = blob["extras"]["supply"]
    assert set(s["ships"]) == {v["id"] for v in blob["vessels"]}
    assert set(s["areas"]) == {e["id"] for e in blob["events"]}
    assert s["entities"] and s["listDate"]
    json.loads(sx.to_json(s), parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    cosl = [c for c in s["ships"].values() if c["parent"] == "China National Offshore Oil Corporation"]
    assert cosl and all(any(h["level"] == "confirmed" for h in c["hits"]) for c in cosl)


def test_supply_without_list_file(monkeypatch, tmp_path):
    import supply_chain
    monkeypatch.setattr(supply_chain, "LIST_FILE", tmp_path / "missing.csv.gz")
    blob = {"vessels": [{"id": "x", "name": "Ship", "mmsi": 123, "imo": None, "country": "China"}],
            "events": [{"id": "E", "vessel": "x", "zone": None, "nearZone": None, "nearZoneKm": None, "center": [0.0, 0.0]}]}
    s = sx.supply_extras(blob, data.library())
    assert s["listDate"] is None and all(c["hits"] == [] for c in s["ships"].values())


def test_supply_list_date_is_the_download_date(monkeypatch, tmp_path):
    import supply_chain
    meta = tmp_path / "screening_list.json"
    meta.write_text('{"fetched": "2026-11-12", "rows": 18264}')
    monkeypatch.setattr(supply_chain, "LIST_META", meta)
    blob = {"vessels": [], "events": []}
    assert sx.supply_extras(blob, data.library())["listDate"] == "2026-11-12"


def test_every_event_has_seafloor(blob):
    assert blob["events"] and all("seafloor" in e for e in blob["events"])
    json.loads(sx.to_json(blob))          # strict JSON (no NaN)


def test_every_event_has_cable(blob):
    assert all("cable" in e for e in blob["events"])
    for e in blob["events"]:
        if e["cable"]:
            assert e["cable"]["km"] <= 5 and e["cable"]["name"]


def test_cable_layer_size(blob):
    cl = blob["extras"]["cables"]
    assert len(cl) > 300 and len(json.dumps(cl)) <= 600_000
    c = cl[0]
    assert {"id", "name", "owners", "rfs", "planned", "landings", "c"} <= set(c)


def test_cable_watch_per_vessel(blob):
    cw = blob["extras"]["cableWatch"]
    assert set(cw) == {v["id"] for v in blob["vessels"]}
    for eps in cw.values():
        for e in eps:
            assert e["kind"] in {"slow", "stopped", "dark"} and e["cables"] and {"t0", "t1", "center", "cableShip"} <= set(e)
            assert e["hours"] >= (6 if e["kind"] == "dark" else 2)
    assert blob["extras"]["cableNorm"] > 0


def test_ship_ports(blob):
    sp = blob["extras"]["shipPorts"]
    for v in blob["vessels"]:
        assert sum(c["calls"] for c in sp.get(v["id"], [])) == len(v["calls"])
        for c in sp.get(v["id"], []):
            assert c["country"] is not None and isinstance(c["home"], bool) and c["ports"]


def test_cable_affinity_per_vessel(blob):
    ca = blob["extras"]["cableAffinity"]
    assert set(ca) == {v["id"] for v in blob["vessels"]}
    for a in ca.values():
        assert {"ratio", "share_slow", "share_fast", "slow_on_h", "flag"} <= set(a)
        if a["flag"]:
            assert a["ratio"] >= 1.5 and a["slow_on_h"] >= 24
    assert sum(a["flag"] for a in ca.values()) < len(ca) / 4          # a warning, not every ship


def test_ship_ports_without_port_file(blob, monkeypatch):
    import port_intel
    monkeypatch.setattr(port_intel, "load_ports", lambda: pd.DataFrame())
    sp = sx.ship_ports(blob)
    assert set(sp) == {v["id"] for v in blob["vessels"]}
    assert all(q["ree"] == "" for gs in sp.values() for g in gs for q in g["ports"])


def test_event_cable_survey_line_across_the_antimeridian(monkeypatch):
    seen = []
    import cables
    monkeypatch.setattr(cables, "_near_many", lambda lat, lon, km: seen.extend(lon) or [[] for _ in lat])
    ev = {"center": [40.0, 179.9], "L": {"lines": [{"a": [40.0, 179.5], "b": [40.0, -179.5]}]}}
    assert sx.event_cable(ev) is None
    assert seen and all(abs(x) >= 179.4 for x in seen)        # sampled across ±180, not round the globe


def test_banner_names_stand_in_sources_when_gfw_tracks_end_early():
    b = {"T0": "2026-06-01T00:00:00+00:00", "AS_OF": 24 * 182.0, "zones": [],
         "meta": {"positions_feed": {"gfw": 10, "gfw_event": 5, "aisstream": 2}, "gfw_until": "2026-10-29T23:30:00"}}
    banner, _ = sx.header_text(b)
    assert "tracks 1 Jun – 29 Oct, then GFW events + aisstream.io to 30 Nov 2026" in banner and "updated daily" in banner
    b["meta"] = {"positions_feed": {"gfw": 10, "gfw_event": 0, "aisstream": 0}, "gfw_until": "2026-11-30T00:00:00"}
    assert "real AIS: Global Fishing Watch, 1 Jun – 30 Nov 2026" in sx.header_text(b)[0]


def test_meta_counts_positions_by_source(blob):
    f = blob["meta"]["positions_feed"]
    assert set(f) == {"gfw", "aisstream", "gfw_event"} and sum(f.values()) == blob["meta"]["positions_raw"]


# ---------------------------------------------------------------- ship discovery (discover.py)
def test_extras_discovery_shape(blob):
    d = blob["extras"]["discovery"]
    assert {"swept", "candidates", "added", "known", "passed", "sweepDate", "newDays", "passedTop"} <= set(d)
    assert d["newDays"] == 30 and isinstance(d["passedTop"], list)
    assert set(blob["extras"]["discovered"]) <= {v["id"] for v in blob["vessels"]}


def _disc(tmp_path, rows):
    import discover
    cols = discover.COLUMNS
    pd.DataFrame([{**{c: "" for c in cols}, **r} for r in rows], columns=cols).to_csv(tmp_path / "discovered.csv", index=False)
    (tmp_path / "gfw_status.json").write_text('{"discovery": {"date": "2026-12-07", "areas": 30, "candidates": 3, '
                                              '"added": 1, "new": 1, "known": 1, "passed": 1}}')
    return tmp_path


def test_discovery_extras_marks_discovered_and_active_but_not_watchlist(tmp_path, monkeypatch):
    lib = _disc(tmp_path, [
        {"mmsi": "412000001", "status": "added", "first_seen": "2026-12-07", "why": "12 stops", "score": "0.8", "areas": "CCZ;X"},
        {"mmsi": "211627240", "status": "known", "first_seen": "2026-12-07", "why": "5 stops", "score": "0.5", "areas": "CCZ"},
        {"mmsi": "563000003", "status": "known", "first_seen": "2026-12-07", "why": "w", "score": "0.5", "areas": "CCZ"},
        {"mmsi": "518998507", "status": "added", "first_seen": "2026-12-04", "why": "w", "score": "0.9", "areas": "COOK"},
        {"mmsi": "355000004", "status": "passed", "name": "TANKER", "flag": "PAN", "gfw_type": "bunker", "why": "p", "score": "0.2"}])
    monkeypatch.setattr(data, "LIBRARY", lib)
    monkeypatch.setattr(sx, "_watchlist", lambda: {"563000003", "518998507"})
    blob = {"vessels": [{"id": "a", "mmsi": "412000001"}, {"id": "b", "mmsi": "211627240"}, {"id": "c", "mmsi": "563000003"},
                        {"id": "d", "mmsi": "518998507"}]}   # d: added by the sweep, later put on the watchlist
    x = sx.discovery_extras(blob)
    assert x["discovered"]["a"]["status"] == "discovered" and x["discovered"]["a"]["areas"] == ["CCZ", "X"]
    assert x["discovered"]["b"]["status"] == "active" and "c" not in x["discovered"] and "d" not in x["discovered"]
    assert x["discovered"]["a"]["shelf"] is False and x["discovered"]["a"]["mmsi"] == "412000001"
    assert x["discovery"]["swept"] == 30 and x["discovery"]["sweepDate"] == "2026-12-07"
    assert x["discovery"]["passedTop"][0]["name"] == "Tanker"


def test_discovery_extras_marks_nearshore_and_leaves_out_rejected(tmp_path, monkeypatch):
    lib = _disc(tmp_path, [
        {"mmsi": "525000002", "status": "added", "first_seen": "2026-12-07", "why": "w", "score": "0.8", "areas": "Bangka-Belitung tin"},
        {"mmsi": "525000003", "status": "rejected", "first_seen": "2026-12-07", "why": "w", "score": "0.7", "areas": "CCZ"}])
    monkeypatch.setattr(data, "LIBRARY", lib)
    monkeypatch.setattr(sx, "_watchlist", lambda: set())
    x = sx.discovery_extras({"vessels": [{"id": "a", "mmsi": "525000002"}, {"id": "b", "mmsi": "525000003"}]})
    assert x["discovered"]["a"]["shelf"] is True and "b" not in x["discovered"]


def test_discovery_extras_without_a_sweep(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "LIBRARY", tmp_path)
    x = sx.discovery_extras({"vessels": []})
    assert x["discovered"] == {} and x["discovery"]["sweepDate"] is None and x["discovery"]["added"] == 0


def test_watch_flag_is_the_watchlist_not_the_mining_group(blob):
    import discover
    added = set(discover.added_mmsis(data.LIBRARY))
    on_list = set(data.watchlist_mmsi(data.WATCHLIST.stat().st_mtime if data.WATCHLIST.exists() else 0.0))
    for v in blob["vessels"]:
        m = str(v["mmsi"])
        if m in added and m not in on_list:
            assert not v["watch"], v["name"]
        if m in on_list:
            assert v["watch"], v["name"]


def test_closest_misses_leave_out_gear_and_unnamed_ships(tmp_path, monkeypatch):
    lib = _disc(tmp_path, [
        {"mmsi": "100000002", "status": "passed", "name": "D10", "why": "fishing gear (net buoy or no valid MMSI); 51 stops", "score": "0.65"},
        {"mmsi": "660549991", "status": "passed", "name": "", "why": "16 stops", "score": "0.61"},
        {"mmsi": "", "status": "passed", "name": "NO MMSI SHIP", "why": "no MMSI; 9 stops", "score": "0.6"},
        {"mmsi": "530928981", "status": "passed", "name": "SCN)F/IE*L`W0@$A62A3", "why": "no usable name; 8 stops", "score": "0.55"},
        {"mmsi": "355000004", "status": "passed", "name": "RUI WEI", "flag": "STP", "gfw_type": "tanker", "why": "18 stops", "score": "0.2"}])
    monkeypatch.setattr(data, "LIBRARY", lib)
    monkeypatch.setattr(sx, "_watchlist", lambda: set())
    top = sx.discovery_extras({"vessels": []})["discovery"]["passedTop"]
    assert [t["name"] for t in top] == ["Rui Wei"]


def test_every_library_country_has_its_own_flag_code():
    """A country without a code shows as XX, and the fleet list lumps all XX ships under one country."""
    import pandas as pd
    from webapp import seatrace_export as se
    lib = pd.read_csv(se.data.HERE / "library" / "vessels.csv", dtype=str).fillna("")
    missing = sorted({f for f in lib["flag"] if f and f not in se.ISO2})
    assert not missing, missing
    assert len(set(se.ISO2.values())) == len(se.ISO2)       # one code per country
