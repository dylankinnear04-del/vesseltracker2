"""
Ship discovery: find ships we were not following by what they do in deep-sea mining areas.

Every week, GFW's events (loitering, AIS gaps) are pulled for ALL ships inside the mining watch areas
(seabed-resource regions + national seabed-mining zones), last 12 months. Fishing boats, fishing gear,
passenger ships and stops near ports are dropped; each remaining ship gets a score from its type and what it
did there, and ships above the bar are added to the library as Discovered (spec:
docs/superpowers/specs/2026-12-03-ship-discovery-design.md).

    python discover.py          # sweep, update library/discovered.csv and library/vessels.csv

Needs GFW_TOKEN (or gfw_token.txt). GFW data: CC BY-NC 4.0.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
LIBRARY = HERE / "library"
REFERENCE = HERE / "reference_data"
DISCOVERED_FILE = LIBRARY / "discovered.csv"
EVENTS_URL = "https://gateway.api.globalfishingwatch.org/v3/events"
USER_AGENT = "SurveyDetector/1.0 (non-commercial research)"
DATASETS = {"public-global-loitering-events:latest": "loitering", "public-global-gaps-events:latest": "gap"}

# Boxes over busy coastal shipping (tens of thousands of anchorage events, hours of paging, mostly noise) are skipped,
# or swept in tighter boxes (SWEEP_BOXES). The whole Okinawa Trough box (East China Sea) gave 44,000 events, 5 h and
# 300+ fishing / oil-and-gas ships above the bar (sweep of 2026-12-03).
SKIP_AREAS: set = set()
# Regions swept in tighter boxes instead of their whole box. Okinawa Trough: three boxes along the trough axis over its
# hydrothermal fields (Yonaguni Knoll IV, Hatoma, Irabu, Izena / JADE, Iheya, Minami-Ensei), off the East China Sea shelf
# anchorages and Okinawa's ports. Test sweep 2026-12-10: 656 events in a minute, 8 ships above the bar (KE XUE, HAKUREI,
# NEW OCEAN RESEARCHER 1 / 2, SHEN HAI YI HAO ...).
SWEEP_BOXES = {"Okinawa Trough": {"Okinawa Trough (south: Yonaguni / Hatoma)": (122.3, 24.5, 124.3, 25.3),
                                  "Okinawa Trough (central: Irabu / Tarama)": (124.3, 24.9, 126.1, 26.2),
                                  "Okinawa Trough (north: Izena / Iheya / Minami-Ensei)": (126.4, 26.9, 128.0, 28.7)}}
# shallow-shelf mining (tin, diamonds, iron sands, phosphate: 0-450 m): real mining, but not deep-sea. Candidates seen
# only in these areas are kept apart on the site ("Near-shore mining")
SHELF_CATEGORIES = {"Marine placers", "Phosphorite"}
MINING_CATEGORIES = {"Polymetallic nodules", "Cobalt-rich crusts", "Seafloor massive sulphides",
                     "Rare-earth-rich mud", "Phosphorite", "Marine placers"}
TYPE_WEIGHT = {"seismic_vessel": 1.0, "other_non_fishing": 0.7, "": 0.4, "unknown": 0.4, "insufficient_data": 0.4,
               "carrier": 0.25, "bunker": 0.25, "cargo": 0.25, "tanker": 0.25, "fishing": 0.25}
# GFW identity classes that mark a ship as not survey/mining work (checked for ships above the bar; worst one wins)
LOW_TYPES = ("fishing", "carrier", "tanker", "bunker", "cargo")
FISHING_GEAR = re.compile(r"(?<!non_)fishing|longline|trawl|seine|jigger|gillnet|pole_and_line|pots|fixed_gear|troller|dredge|squid")
GEAR_NAME = re.compile(r"%|\bNET\b|BUOY|IMULA|WANGBIAO|NETFISH|^\d+$", re.I)    # fishing-net buoys: "IMULA ... NET 12", "WANGBIAO-9543 100%"
OTHER_WEIGHT = 0.5
DROP_TYPES = {"fishing", "gear", "passenger", "inactive"}
PORT_KM = 50.0          # loitering starting this close to a port is harbour waiting, not work at sea
MIN_SCORE = 0.35
MIN_HOURS = 24.0
MIN_STOPS = 2
CAP = 150               # most discovered ships kept in the library
ID_BUDGET_S = 1800      # most time spent on GFW identity checks per run; the rest wait a week
NEW_DAYS = 30           # the site shows NEW this long after discovery
COLUMNS = ["mmsi", "vessel_id", "name", "flag", "gfw_type", "first_seen", "last_seen", "score", "hours", "stops",
           "areas", "status", "why"]


# ---------- areas ---------------------------------------------------------------------------------------------------

def box_polygons(min_lon: float, min_lat: float, max_lon: float, max_lat: float) -> list:
    """GeoJSON Polygons for a lon/lat box; a box crossing 180 (min_lon > max_lon) becomes two."""
    def poly(a, b):
        return {"type": "Polygon", "coordinates": [[[a, min_lat], [b, min_lat], [b, max_lat], [a, max_lat], [a, min_lat]]]}
    if min_lon > max_lon:
        return [poly(min_lon, 180.0), poly(-180.0, max_lon)]
    return [poly(max(-180.0, min_lon), min(180.0, max_lon))]


def areas() -> list:
    """[{name, geometry}]: the seabed-mineral regions (boxes) and the national seabed-mining zones."""
    out = []
    res = pd.read_csv(REFERENCE / "seabed_resources.csv")
    for _, r in res[res["category"].isin(MINING_CATEGORIES) & ~res["name"].isin(SKIP_AREAS)].iterrows():
        boxes = SWEEP_BOXES.get(str(r["name"])) or {str(r["name"]): (float(r["min_lon"]), float(r["min_lat"]),
                                                                    float(r["max_lon"]), float(r["max_lat"]))}
        for name, box in boxes.items():
            for g in box_polygons(*box):
                out.append({"name": name, "geometry": g})
    nat = json.loads((REFERENCE / "national_seabed_areas.geojson").read_text())
    for f in nat.get("features", []):
        if f.get("geometry", {}).get("type") in ("Polygon", "MultiPolygon"):
            out.append({"name": str(f["properties"].get("name", "national area")), "geometry": f["geometry"]})
    return out


# ---------- events --------------------------------------------------------------------------------------------------

def _num(x):
    try:
        v = float(x)
        return None if math.isnan(v) else v
    except (TypeError, ValueError):
        return None


def parse_events(page: dict, area: str) -> list:
    """The page's events worth keeping: ships that are not fishing / gear / passenger / inactive, and loitering
    not starting within PORT_KM of a port (unknown distance: kept)."""
    rows = []
    for e in (page or {}).get("entries", []) or []:
        v = e.get("vessel") if isinstance(e, dict) else None
        if not isinstance(v, dict):
            continue
        gfw_type = str(v.get("type") or "").lower()
        if gfw_type in DROP_TYPES or GEAR_NAME.search(str(v.get("name") or "").strip()):
            continue
        kind = "gap" if "gap" in str(e.get("type") or "") else "loitering"
        port_km = _num((e.get("distances") or {}).get("startDistanceFromPortKm"))
        if kind == "loitering" and port_km is not None and port_km < PORT_KM:
            continue
        t0, t1 = pd.to_datetime(e.get("start"), errors="coerce", utc=True), pd.to_datetime(e.get("end"), errors="coerce", utc=True)
        if pd.isna(t0) or pd.isna(t1):
            continue
        pos = e.get("position") or {}
        mmsi = str(v.get("ssvid") or "").strip()
        rows.append({"mmsi": mmsi if mmsi.isdigit() and len(mmsi) == 9 and mmsi[0] in "234567" else "",   # MID 2xx-7xx
                     "vessel_id": str(v.get("id") or ""),
                     "name": str(v.get("name") or "").strip(), "flag": str(v.get("flag") or ""), "gfw_type": gfw_type,
                     "kind": kind, "start": t0, "end": t1, "hours": round((t1 - t0).total_seconds() / 3600, 2),
                     "lat": _num(pos.get("lat")), "lon": _num(pos.get("lon")), "area": area})
    return rows


def _why(stops: int, hours: float, areas: list, t0, t1) -> str:
    where = " and ".join(areas[:2]) + (f" and {len(areas) - 2} more" if len(areas) > 2 else "")
    span = f"{t0:%b} – {t1:%b %Y}" if t0.year == t1.year else f"{t0:%b %Y} – {t1:%b %Y}"
    return f"{stops} stop{'' if stops == 1 else 's'} ({hours:,.0f} h) in {where}, {span}"


def _named(name: str) -> bool:
    """A usable ship name: not empty and not garbled by AIS bit errors (more than 4 symbols)."""
    name = name.strip()
    return bool(name) and len(re.findall(r"[^A-Za-z0-9 ]", name)) <= 4


def score_ships(events: pd.DataFrame) -> pd.DataFrame:
    """One row per ship (by MMSI, or GFW vessel id without one): hours and stops of loitering in the areas,
    areas visited (loitering and gaps), score = type weight x activity, passes the bar, and why."""
    cols = ["mmsi", "vessel_id", "name", "flag", "gfw_type", "hours", "stops", "areas", "score", "passes", "why"]
    if events is None or not len(events):
        return pd.DataFrame(columns=cols)
    ev = events.copy()
    ev["key"] = ev["mmsi"].where(ev["mmsi"] != "", "vid:" + ev["vessel_id"])
    out = []
    for _, g in ev.groupby("key"):
        lo = g[g["kind"] == "loitering"].drop_duplicates(["start", "end"])
        hours, stops = float(lo["hours"].sum()), int(len(lo))
        area_list = sorted(set(g["area"]))
        named = g[g["name"] != ""]
        last = (named if len(named) else g).sort_values("start").iloc[-1]
        gfw_type = str(last["gfw_type"])
        weight = TYPE_WEIGHT.get(gfw_type, OTHER_WEIGHT)
        activity = 0.5 * min(1, hours / 240) + 0.3 * min(1, stops / 10) + 0.2 * min(1, len(area_list) / 3)
        score = round(weight * activity, 3)
        mmsi = str(last["mmsi"])
        passes = bool(mmsi and _named(str(last["name"])) and score >= MIN_SCORE and hours >= MIN_HOURS and stops >= MIN_STOPS)
        why = _why(stops, hours, area_list, g["start"].min(), g["end"].max())
        out.append({"mmsi": mmsi, "vessel_id": str(last["vessel_id"]), "name": str(last["name"]), "flag": str(last["flag"]),
                    "gfw_type": gfw_type, "hours": round(hours, 1), "stops": stops, "areas": ";".join(area_list),
                    "score": score, "passes": passes, "why": why if mmsi else "no MMSI; " + why})
    return pd.DataFrame(out, columns=cols).sort_values("score", ascending=False).reset_index(drop=True)


def identity_types(search: dict) -> set:
    """Every GFW class (ship types and gear types, lower case) in a /vessels/search response."""
    out = set()
    for e in (search or {}).get("entries", []) or []:
        for c in e.get("combinedSourcesInfo", []) or []:
            for key in ("shiptypes", "geartypes"):
                out |= {str(t.get("name") or "").lower() for t in c.get(key, []) or [] if t.get("name")}
    return out


def _low_type(types: set) -> str:
    """The worst identity class for scoring ('' when none): fishing gear counts as fishing."""
    if any(FISHING_GEAR.search(t) for t in types):
        return "fishing"
    return next((t for t in LOW_TYPES if t in types), "")


def refine(scores: pd.DataFrame, lookup, skip: set = frozenset(), budget_s: float | None = None) -> pd.DataFrame:
    """Ships above the bar, re-checked against GFW's identity record (lookup(mmsi) -> set of classes): a ship that
    GFW's registry or classifier also calls a tanker, carrier, cargo, bunker or fishing ship is scored with that
    weight. Ships in `skip` (already followed) are not looked up. A ship whose lookup fails, or that the time budget
    does not reach, is held back ("not checked yet") and comes up again in next week's sweep."""
    out = scores.copy()
    t0 = time.monotonic()
    for i, r in out[out["passes"]].iterrows():
        if r["mmsi"] in skip:
            continue
        low = None
        if budget_s is None or time.monotonic() - t0 < budget_s:
            try:
                low = _low_type(lookup(r["mmsi"]))
            except Exception as exc:
                print(f"  identity {r['mmsi']}: {type(exc).__name__}: {exc}", flush=True)
        if low is None:
            out.loc[i, ["passes", "why"]] = [False, "not checked yet (GFW identity); " + r["why"]]
            continue
        old = TYPE_WEIGHT.get(r["gfw_type"], OTHER_WEIGHT)
        if not low or TYPE_WEIGHT[low] >= old:
            continue
        score = round(r["score"] / old * TYPE_WEIGHT[low], 3)
        out.loc[i, ["gfw_type", "score", "passes"]] = [low, score, score >= MIN_SCORE]
    return out.sort_values("score", ascending=False).reset_index(drop=True)


def _identity(tok: str, mmsi: str) -> set:
    """GFW identity classes for one MMSI: one try, short timeout (the weekly job has a time limit)."""
    import urllib.parse
    url = "https://gateway.api.globalfishingwatch.org/v3/vessels/search?" + urllib.parse.urlencode(
        [("query", mmsi), ("datasets[0]", "public-global-vessel-identity:latest")])
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=45) as r:
        return identity_types(json.loads(r.read()))


# ---------- sweep ---------------------------------------------------------------------------------------------------

def _post(tok: str):
    def post(url: str, body: dict) -> dict:
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
            "Authorization": f"Bearer {tok}", "Content-Type": "application/json", "User-Agent": USER_AGENT})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt < 3:          # another request of this account is running
                    time.sleep(30)
                    continue
                if exc.code >= 500 and attempt < 3:
                    time.sleep(10 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, ConnectionError, TimeoutError):   # dropped connection, slow read
                if attempt < 3:
                    time.sleep(10 * (attempt + 1))
                    continue
                raise
        raise RuntimeError("unreachable")
    return post


def sweep(tok: str, start: dt.date, end: dt.date, post=None) -> tuple[pd.DataFrame, list]:
    """Loitering and gap events of every ship in every watch area (paged); (events, names of failed areas).
    One area failing does not stop the others."""
    post = post or _post(tok)
    rows, failed = [], []
    for a in areas():
        try:
            for ds in DATASETS:
                offset = 0
                while True:
                    body = {"datasets": [ds], "startDate": start.isoformat(), "endDate": end.isoformat(),
                            "geometry": a["geometry"]}
                    page = post(f"{EVENTS_URL}?limit=1000&offset={offset}", body)
                    rows += parse_events(page, a["name"])
                    if not page.get("nextOffset"):
                        break
                    offset = page["nextOffset"]
        except Exception as exc:                               # one area failing should not stop the rest
            print(f"  {a['name']}: {type(exc).__name__}: {exc}", flush=True)
            if a["name"] not in failed:
                failed.append(a["name"])
    df = pd.DataFrame(rows)
    if len(df) and failed:
        df = df[~df["area"].isin(failed)]                      # a half-swept area counts as failed
    return df.reset_index(drop=True), failed


# ---------- library -------------------------------------------------------------------------------------------------

def discovered(library: Path = LIBRARY) -> pd.DataFrame:
    """library/discovered.csv (every candidate ever seen), or an empty frame with its columns."""
    f = library / DISCOVERED_FILE.name
    if not f.exists() or not f.stat().st_size:
        return pd.DataFrame(columns=COLUMNS)
    return pd.read_csv(f, dtype=str).fillna("").reindex(columns=COLUMNS, fill_value="")


def shelf_areas() -> frozenset:
    """Names of the shallow-shelf mining areas (SHELF_CATEGORIES in seabed_resources.csv)."""
    res = pd.read_csv(REFERENCE / "seabed_resources.csv")
    return frozenset(res.loc[res["category"].isin(SHELF_CATEGORIES), "name"].astype(str))


def is_nearshore(areas_text: str, shelf: frozenset | None = None) -> bool:
    """True when every area a ship was seen in (';'-separated) is a shallow-shelf site."""
    names = [a for a in str(areas_text or "").split(";") if a]
    shelf = shelf_areas() if shelf is None else shelf
    return bool(names) and all(a in shelf for a in names)


def nearshore_mmsis(library: Path = LIBRARY) -> frozenset:
    """Added ships seen only in shallow-shelf mining areas."""
    d = discovered(library)
    d = d[(d["status"] == "added") & (d["mmsi"] != "")]
    shelf = shelf_areas()
    return frozenset(d.loc[d["areas"].map(lambda a: is_nearshore(a, shelf)), "mmsi"])


REVIEW_DECISIONS = {"promote": "promote", "promote to watchlist": "promote", "not relevant": "reject",
                    "reject": "reject", "keep watching": "keep", "keep": "keep"}


def apply_reviews(reviews: pd.DataFrame, library: Path, watchlist: Path, today: dt.date) -> dict:
    """Apply the site's exported candidate reviews (mmsi, decision): promote -> added to the watchlist CSV;
    not relevant -> status 'rejected' in discovered.csv (off the candidate list, never re-added); keep watching ->
    no change. Only ships the sweep added count; applying the same file twice changes nothing."""
    d = discovered(library)
    idx = {m: i for i, m in enumerate(d["mmsi"]) if m}
    w = pd.read_csv(watchlist, dtype=str).fillna("") if watchlist.exists() else pd.DataFrame(columns=["name", "MMSI", "flag"])
    mcol = next((c for c in w.columns if c.strip().lower() == "mmsi"), "MMSI")
    ncol = next((c for c in w.columns if c.strip().lower() == "name"), "name")
    fcol = next((c for c in w.columns if c.strip().lower() == "flag"), "flag")
    on_list = set(w[mcol].str.strip()) if mcol in w else set()
    n = {"promoted": 0, "rejected": 0, "kept": 0, "unknown": 0}
    for _, r in reviews.fillna("").iterrows():
        mmsi = str(r.get("mmsi", "")).strip().removesuffix(".0")
        what = REVIEW_DECISIONS.get(str(r.get("decision", "")).strip().lower())
        i = idx.get(mmsi)
        if what is None or i is None or d.at[i, "status"] not in ("added", "rejected"):
            n["unknown"] += 1
            continue
        if what == "promote":
            if mmsi not in on_list:
                from gfw_fetch import flag_name
                gtype = d.at[i, "gfw_type"]
                label = "Seismic vessel" if gtype == "seismic_vessel" else "Other"
                extra = {"flag translated": flag_name(d.at[i, "flag"], mmsi), "gfw vessel type": label,
                         "gfw gear type": label, "vesselid": d.at[i, "vessel_id"],
                         "dataset": "public-global-vessel-identity:latest" if d.at[i, "vessel_id"] else ""}
                row = {c: extra.get(c.strip().lower(), "") for c in w.columns}
                row.update({ncol: (d.at[i, "name"] or r.get("name", "")).title(), mcol: mmsi, fcol: d.at[i, "flag"]})
                w.loc[len(w)] = row
                on_list.add(mmsi)
                n["promoted"] += 1
            if d.at[i, "status"] == "rejected":
                d.at[i, "status"] = "added"
        elif what == "reject":
            if d.at[i, "status"] != "rejected":
                d.at[i, "status"] = "rejected"
                n["rejected"] += 1
        else:
            n["kept"] += 1
    w.to_csv(watchlist, index=False)
    d.to_csv(library / DISCOVERED_FILE.name, index=False)
    return n


def added_mmsis(library: Path = LIBRARY) -> list:
    """MMSIs the sweep added to the library, best score first."""
    d = discovered(library)
    d = d[(d["status"] == "added") & (d["mmsi"] != "")]
    return list(d.assign(_s=pd.to_numeric(d["score"], errors="coerce")).sort_values("_s", ascending=False)["mmsi"])


def as_watchlist(library: Path = LIBRARY) -> pd.DataFrame:
    """Discovered ships in gfw_fetch.read_watchlist's shape (name, mmsi, flag3, type, gfw_type), so the weekly
    track pull includes them when GFW's track service is back."""
    d = discovered(library)
    d = d[(d["status"] == "added") & (d["mmsi"] != "")]
    return pd.DataFrame({"name": d["name"].str.title(), "mmsi": d["mmsi"], "flag3": d["flag"].str.upper(),
                         "type": d["gfw_type"], "gfw_type": d["gfw_type"]}).reset_index(drop=True)


def _ship_type(gfw_type: str) -> str:
    return "Seismic vessel (GFW)" if gfw_type == "seismic_vessel" else \
        ("Other (GFW)" if gfw_type in ("other_non_fishing", "", "unknown") else f"{gfw_type.replace('_', ' ').capitalize()} (GFW)")


def update_library(scores: pd.DataFrame, library: Path, today: dt.date) -> dict:
    """Record this sweep in discovered.csv and add the best new ships (up to CAP discovered in all) to vessels.csv.
    Statuses: added (in the library because of the sweep), known (already in the library), passed. Rows are
    never removed, and a ship once added or known stays so."""
    from gfw_fetch import flag_name
    day = today.isoformat()
    old = discovered(library)
    key = lambda r: r["mmsi"] or "vid:" + r["vessel_id"]           # noqa: E731
    rec = {key(r): dict(r) for _, r in old.iterrows()}
    cat_path = library / "vessels.csv"
    cat = pd.read_csv(cat_path, dtype=str).fillna("")
    in_lib = set(cat["mmsi"])
    room = CAP - sum(1 for r in rec.values() if r["status"] == "added")
    n = {"candidates": int(len(scores)), "added": 0, "new": 0, "known": 0, "passed": 0}
    for _, s in scores.sort_values("score", ascending=False).iterrows():
        k = key(s)
        r = rec.get(k)
        if r is None:
            r = {c: "" for c in COLUMNS}
            n["new"] += 1
        r.update({"mmsi": s["mmsi"], "vessel_id": s["vessel_id"], "name": s["name"] or r["name"],
                  "flag": s["flag"] or r["flag"], "gfw_type": s["gfw_type"], "last_seen": day,
                  "score": f"{float(s['score']):.3f}", "hours": f"{float(s['hours']):.1f}", "stops": str(int(s["stops"])),
                  "areas": s["areas"], "why": s["why"]})
        if r["status"] in ("added", "known", "rejected"):
            pass                                                   # stays, whatever this week's score (rejected: an analyst's call)
        elif s["mmsi"] and s["mmsi"] in in_lib:
            if s["passes"]:
                r.update(status="known", first_seen=day)
            else:
                r["status"] = "passed"
        elif s["passes"] and room > 0:
            r.update(status="added", first_seen=day)
            room -= 1
            n["added"] += 1
            name = (s["name"] or s["mmsi"]).title()
            if name.lower() in set(cat["name"].str.lower()):
                name = f"{name} ({s['flag']})"
            cat.loc[len(cat)] = {**{c: "" for c in cat.columns}, "name": name,
                                 "flag": flag_name(s["flag"], s["mmsi"]), "mmsi": s["mmsi"],
                                 "ship_type": _ship_type(s["gfw_type"]),
                                 "notes": f"Discovered {day} by the area sweep: {s['why']}.",
                                 "source": "Identity and events: Global Fishing Watch (area sweep)",
                                 "track_file": f"gfw_{s['mmsi']}.csv"}
            in_lib.add(s["mmsi"])
        else:
            r["status"] = "passed"
        rec[k] = r
    n["known"] = sum(1 for r in rec.values() if r["status"] == "known")
    n["passed"] = int(sum(1 for _, s in scores.iterrows() if rec[key(s)]["status"] == "passed"))
    out = pd.DataFrame(list(rec.values()), columns=COLUMNS)
    out["_s"] = pd.to_numeric(out["score"], errors="coerce")
    out.sort_values("_s", ascending=False).drop(columns="_s").to_csv(library / DISCOVERED_FILE.name, index=False)
    cat.to_csv(cat_path, index=False)
    return n


def write_status(counts: dict, library: Path = LIBRARY) -> None:
    """The sweep's counts in gfw_status.json under "discovery". Deliberately no "ok" field: the website reads
    ok=false entries there as a GFW track outage."""
    f = library / "gfw_status.json"
    try:
        status = json.loads(f.read_text())
    except (FileNotFoundError, ValueError):
        status = {}
    status["discovery"] = counts
    f.write_text(json.dumps(status, indent=1, sort_keys=True) + "\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--months", type=int, default=12, help="how far back (default 12)")
    ap.add_argument("--apply-reviews", metavar="CSV",
                    help="apply the site's exported candidate reviews (promote / keep watching / not relevant) and stop")
    args = ap.parse_args(argv)
    if args.apply_reviews:
        src = Path(args.apply_reviews).expanduser()
        if not src.exists():
            print(f"No reviews file at {src}.\nOn the site, open a ship in Candidate vessels, mark it (Promote to watchlist, "
                  "Keep watching or Not relevant), then click 'Export candidate reviews' and run this again with the "
                  "file your browser saved (usually ~/Downloads/candidate_reviews.csv).")
            return 1
        watch = HERE / "library" / "watchlist_deep_sea_mining.csv"
        n = apply_reviews(pd.read_csv(src, dtype=str), LIBRARY, watch, dt.date.today())
        print(f"{n['promoted']} promoted to the watchlist, {n['rejected']} marked not relevant, {n['kept']} kept, "
              f"{n['unknown']} not candidates (skipped).")
        return 0
    import gfw_fetch
    tok = gfw_fetch.token()
    today = dt.date.today()
    end = today - dt.timedelta(days=4)                             # GFW's lag
    start = end - dt.timedelta(days=round(args.months * 30.44))
    n_areas = len(areas())
    print(f"Sweeping {n_areas} areas, {start} to {end}", flush=True)
    events, failed = sweep(tok, start, end)
    scores = score_ships(events)
    old = discovered(LIBRARY)
    followed = set(old.loc[old["status"].isin(["added", "known", "rejected"]), "mmsi"]) if len(old) else set()
    scores = refine(scores, lambda m: _identity(tok, m), skip=followed, budget_s=ID_BUDGET_S)
    before = set(added_mmsis(LIBRARY))
    n = update_library(scores, LIBRARY, today)
    new = [m for m in added_mmsis(LIBRARY) if m not in before]
    if new:      # a full year of registry details and events for the new ships (the weekly step pulls 2 months)
        gfw_fetch.enrich(tok, end - dt.timedelta(days=365), end, only=new)
    counts = {"date": today.isoformat(), "areas": n_areas, "failed": failed, "events": int(len(events)), **n}
    write_status(counts)
    print(f"{n_areas} areas ({len(failed)} failed), {len(events)} events, {n['candidates']} candidate ships: "
          f"{n['added']} added, {n['known']} already followed, {n['passed']} passed over.")
    return 1 if failed and len(failed) == n_areas else 0


if __name__ == "__main__":
    sys.exit(main())
