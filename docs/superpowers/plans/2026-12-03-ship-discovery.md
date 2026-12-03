# Ship Discovery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A weekly sweep of GFW events in 45 mining areas that finds ships we were not following, adds the
strongest automatically to the library, and shows them on the site as NEW.

**Architecture:** New module `discover.py` (areas, GFW events query by geometry, scoring, library update)
runs in the weekly workflow before `gfw_fetch.py --enrich`, which then pulls the new ships' events so
`ais_live.fill_from_events` gives them positions. The export adds `extras.discovered` / `extras.discovery`;
the console shows badges, a filter, a ship-card line, a briefing point, a Validation section and a
Method & data row.

**Tech Stack:** Python 3.12, pandas, urllib (as `gfw_fetch.py`), pytest; vanilla JS in `views/seatrace/`.

**Spec:** `docs/superpowers/specs/2026-12-03-ship-discovery-design.md`

## Global Constraints

- GFW events API: `POST https://gateway.api.globalfishingwatch.org/v3/events?limit=1000&offset=N`, JSON body
  `{"datasets": [...], "startDate", "endDate", "geometry"}`, headers `Authorization: Bearer <token>`,
  `Content-Type: application/json`, `User-Agent: SurveyDetector/1.0 (non-commercial research)` (without it:
  403 code 1010). 429 = busy: wait and retry. Token from `gfw_fetch.token()`; never print it.
- Datasets: `public-global-loitering-events:latest`, `public-global-gaps-events:latest`.
- Window: 12 months back to today minus 4 days.
- Dropped vessel types: `fishing`, `gear`, `passenger`, `inactive`. Loitering starting within 50 km of a port
  is dropped. Ships without a 9-digit MMSI: `passed`, why "no MMSI".
- type_weight: `seismic_vessel` 1.0; `other_non_fishing` 0.7; missing/unknown 0.6; `carrier`, `bunker`,
  `cargo`, `tanker` 0.25; anything else 0.5.
- activity = 0.5·min(1, hours/240) + 0.3·min(1, stops/10) + 0.2·min(1, areas/3); score = type_weight·activity.
- Added when score ≥ 0.35 and hours ≥ 24 and stops ≥ 2. Cap 150 discovered (`added`) ships; ships already
  added stay; rows are never removed.
- NEW badge for 30 days after `first_seen`.
- `views/seatrace/console.html` stays byte-identical; blob top-level keys unchanged (additions under `extras`).
- Tests never write to the real `library/` (follow `tests/conftest.py`).
- Weekly workflow `timeout-minutes: 150`.
- GFW data CC BY-NC 4.0, credited as now.

## Review Focus

1. A ship that is in `vessels.csv` already (watchlist or not) must never get a second row or lose its
   `track_file` → test `test_known_ship_is_marked_known_not_duplicated` (Task 2).
2. A box crossing the antimeridian (min_lon > max_lon, or lon outside ±180) must become valid GeoJSON, not a
   world-wrapping polygon → test `test_area_across_180_is_split` (Task 1).
3. A GFW event with missing vessel, missing `ssvid`, or missing port distance must not crash the sweep →
   test `test_parse_tolerates_missing_fields` (Task 1).
4. One area failing (HTTP 5xx after retries) must not lose the others' results → test
   `test_one_failing_area_does_not_stop_the_sweep` (Task 2).
5. A Dismiss in the browser where `localStorage` throws must not break the ship card → checked in the
   Task 5 browser check (wrap every storage call in try/catch).

---

### Task 1: Areas, event parsing and scoring (`discover.py`, no network)

**Files:**
- Create: `discover.py`
- Test: `tests/test_discover.py`

**Interfaces:**
- Produces:
  - `areas() -> list[dict]`: `{"name": str, "geometry": dict}` from `reference_data/seabed_resources.csv` (box
    `min_lon,min_lat,max_lon,max_lat` → Polygon; crossing 180 → two Polygons named `<name>` both) and
    `reference_data/national_seabed_areas.geojson` (feature `name`, its geometry).
  - `parse_events(page: dict, area: str) -> list[dict]`: one dict per kept event: `mmsi, vessel_id, name, flag,
    gfw_type, kind ("loitering"|"gap"), start, end, hours, lat, lon, area`.
  - `score_ships(events: pd.DataFrame) -> pd.DataFrame`: one row per `mmsi` (or vessel_id when no MMSI) with
    `mmsi, vessel_id, name, flag, gfw_type, hours, stops, areas (";"-joined, sorted), score, passes (bool),
    why (str)`, sorted by score descending.
  - Constants: `TYPE_WEIGHT`, `DROP_TYPES`, `PORT_KM = 50`, `MIN_SCORE = 0.35`, `MIN_HOURS = 24`,
    `MIN_STOPS = 2`, `CAP = 150`, `NEW_DAYS = 30`.

- [ ] **Step 1: Write the failing tests**

```python
def test_areas_cover_resource_regions_and_national_zones():
    a = discover.areas()
    names = {x["name"] for x in a}
    assert "Clarion-Clipperton Zone" in names and any("Cook Islands" in n for n in names)
    assert all(x["geometry"]["type"] in ("Polygon", "MultiPolygon") for x in a)

def test_area_across_180_is_split():
    polys = discover.box_polygons(170, -20, -170, -10)          # min_lon > max_lon: crosses 180
    assert len(polys) == 2 and all(-180 <= x <= 180 for p in polys for x, _ in p["coordinates"][0])

def test_parse_keeps_work_at_sea_and_drops_fishing_and_harbour():
    page = {"entries": [ev("seismic_vessel", port_km=300), ev("fishing", port_km=300), ev("other_non_fishing", port_km=10)]}
    rows = discover.parse_events(page, "CCZ")
    assert [r["gfw_type"] for r in rows] == ["seismic_vessel"] and rows[0]["area"] == "CCZ"

def test_parse_tolerates_missing_fields():
    assert discover.parse_events({"entries": [{"type": "loitering"}, {"vessel": None}]}, "X") == []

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
```

`ev(gfw_type, port_km)` builds one GFW event entry in the API's shape (`vessel: {ssvid, id, name, flag, type}`,
`start`, `end`, `position: {lat, lon}`, `distances: {startDistanceFromPortKm}`, `type: "loitering"`);
`events_for(...)` builds `parse_events`-shaped rows. Both are test helpers in the test file.

- [ ] **Step 2: Run them to see them fail**

Run: `python -m pytest tests/test_discover.py -q` — Expected: FAIL (`No module named 'discover'`).

- [ ] **Step 3: Implement `discover.py` (areas, `box_polygons(min_lon, min_lat, max_lon, max_lat) -> list[dict]`, `parse_events`, `score_ships`)**

`gap` events: `kind = "gap"`, port rule not applied, hours not counted. `why` format:
`"<stops> stops (<hours> h) in <area1> and <area2>, <Mon> – <Mon YYYY>"` (more than two areas: first two
plus "and N more"); no MMSI: `"no MMSI"`.

- [ ] **Step 4: Run the tests** — `python -m pytest tests/test_discover.py -q` — Expected: all pass.

- [ ] **Step 5: Commit** — `git add discover.py tests/test_discover.py && git commit -m "discover: areas, event parsing, ship scoring"`

### Task 2: Sweep and library update (`discover.py`, network behind an injectable `post`)

**Files:**
- Modify: `discover.py`
- Test: `tests/test_discover.py`

**Interfaces:**
- Consumes: Task 1's `areas`, `parse_events`, `score_ships`, constants.
- Produces:
  - `sweep(tok: str, start: dt.date, end: dt.date, post=None) -> tuple[pd.DataFrame, list[str]]`: all kept
    events over all areas and both datasets (paging by `nextOffset`), and the names of areas that failed.
    `post(url: str, body: dict) -> dict` defaults to a urllib POST with the Global Constraints headers, 3 tries,
    waiting 30 s on 429.
  - `update_library(scores: pd.DataFrame, library: Path, today: dt.date) -> dict` writes
    `library/discovered.csv` (columns `mmsi, vessel_id, name, flag, gfw_type, first_seen, last_seen, score,
    hours, stops, areas, status, why`) and appends `vessels.csv` rows for newly added ships; returns
    `{"candidates", "added", "new", "known", "passed"}`.
  - `DISCOVERED_FILE = LIBRARY / "discovered.csv"`; `main(argv=None) -> int`.

- [ ] **Step 1: Write the failing tests**

```python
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
        if body["geometry"] is BAD: raise urllib.error.HTTPError(url, 503, "down", {}, None)
        return {"entries": [ev("seismic_vessel", 300)]}
    monkeypatch.setattr(discover, "areas", lambda: [{"name": "A", "geometry": BAD}, {"name": "B", "geometry": BOX}])
    df, failed = discover.sweep("T", D(2025, 12, 1), D(2026, 11, 29), post=post)
    assert failed == ["A"] and set(df["area"]) == {"B"}

def test_new_ship_is_added_with_a_library_row(tmp_path):
    lib = small_library(tmp_path)                             # vessels.csv with one watchlist ship
    n = discover.update_library(scores(("412000001", True, 0.8)), lib, D(2026, 12, 7))
    cat = pd.read_csv(lib / "vessels.csv", dtype=str).fillna("")
    row = cat[cat["mmsi"] == "412000001"].iloc[0]
    assert n["added"] == 1 and n["new"] == 1 and row["track_file"] == "gfw_412000001.csv"
    assert row["notes"].startswith("Discovered 2026-12-07 by the area sweep:")
    d = pd.read_csv(lib / "discovered.csv", dtype=str).set_index("mmsi")
    assert d.loc["412000001", "status"] == "added" and d.loc["412000001", "first_seen"] == "2026-12-07"

def test_known_ship_is_marked_known_not_duplicated(tmp_path):
    lib = small_library(tmp_path)                             # contains 211627240 with track_file gfw_211627240.csv
    discover.update_library(scores(("211627240", True, 0.9)), lib, D(2026, 12, 7))
    cat = pd.read_csv(lib / "vessels.csv", dtype=str).fillna("")
    assert (cat["mmsi"] == "211627240").sum() == 1 and cat.loc[cat["mmsi"] == "211627240", "track_file"].iloc[0] == "gfw_211627240.csv"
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
```

`BOX`/`BAD` are two distinct small Polygon dicts; `small_library`, `scores(*(mmsi, passes, score))` are test
helpers building a tmp library and a `score_ships`-shaped frame.

- [ ] **Step 2: Run them to see them fail** — Expected: FAIL (`sweep` / `update_library` missing).

- [ ] **Step 3: Implement `sweep`, `update_library`, `main`**

`first_seen` = date the ship first got status `added` or `known` (passed-only ships keep it blank).
`main`: token via `gfw_fetch.token()`; window per Global Constraints; prints `areas swept, failed,
candidates, added, new, passed`; writes `library/gfw_status.json` key `discovery` via `gfw_fetch.write_status`
pattern (a dict with those counts and the date); returns 0 even when some areas failed, 1 only when all failed.
`vessels.csv` row: `ship_type` from GFW type (`seismic_vessel` → "Seismic vessel (GFW)", else
"Other (GFW)" / "Cargo (GFW)" style as `gfw_fetch.kind_of` does), source
"Identity and events: Global Fishing Watch (area sweep)".

- [ ] **Step 4: Run the tests** — `python -m pytest tests/test_discover.py -q` — Expected: all pass.

- [ ] **Step 5: Commit** — `git commit -am "discover: sweep and library update"` (add the test file).

### Task 3: Pipeline, groups and limits

**Files:**
- Modify: `.github/workflows/gfw_weekly.yml` (new step before the registry/events step; `timeout-minutes: 150`;
  commit adds `library/discovered.csv`)
- Modify: `webapp/data.py` (`library()` marks `mining` = watchlist or discovered `added`; `library_files()`
  includes `library/discovered.csv`; `_STAMP_CODE` adds `"discover.py"`)
- Modify: `ais_live.py` (`followed_mmsis`: watchlist first, then discovered `added` by score, then the rest)
- Modify: `gfw_fetch.py` (the watchlist track pull also includes discovered `added` MMSIs, for when GFW tracks return)
- Test: `tests/test_discover.py`, `tests/test_ais_live.py`

**Interfaces:**
- Consumes: `discover.DISCOVERED_FILE`, its columns.
- Produces: `discover.discovered(library: Path = LIBRARY) -> pd.DataFrame` (the file, or an empty frame with
  the columns), used by data.py, ais_live.py, gfw_fetch.py and the export.

- [ ] **Step 1: Write the failing tests**

```python
def test_discovered_ships_join_the_mining_group(tmp_path, monkeypatch):   # webapp.data with a tmp LIBRARY
    ...  # library with ship 412000001 not on the watchlist, discovered.csv status added
    assert data.library().set_index("mmsi").loc["412000001", "mining"]

def test_followed_mmsis_puts_watchlist_then_discovered_first(tmp_path):
    ...  # 3 ships: plain, discovered (score .9), watchlist
    assert ais_live.followed_mmsis(lib)[:2] == [WATCH, DISC]
```

- [ ] **Step 2: Run them to see them fail.**
- [ ] **Step 3: Implement the four changes listed under Files.** Workflow step:

```yaml
      - name: Discover new ships (area sweep)
        id: discover
        continue-on-error: true
        env:
          GFW_TOKEN: ${{ secrets.GFW_TOKEN }}
        run: python discover.py
```

and add `steps.discover.outcome == 'failure'` to the "Report a failed pull" condition and message.

- [ ] **Step 4: Run the full suite** — `python -m pytest tests -q` — Expected: all pass (rebuild
  `benchmarks/regression_results.json` with `python scripts/build_regression.py` if only its stamp changed).
- [ ] **Step 5: Commit** — `git commit -am "discover: weekly step, mining group, aisstream order, track pull"`

### Task 4: Export (`extras.discovered`, `extras.discovery`)

**Files:**
- Modify: `webapp/seatrace_export.py` (new `discovery_extras(blob: dict, lib: pd.DataFrame) -> dict`, called from
  `add_extras` when `vid is not None`)
- Test: `tests/test_seatrace_export.py`

**Interfaces:**
- Produces in the blob:
  - `extras.discovered[vesselId] = {"status": "discovered"|"active", "firstSeen": "YYYY-MM-DD", "why": str,
    "score": float, "areas": [str]}` for ships in `discovered.csv` with status `added` (→ "discovered") or
    `known` and not on the watchlist (→ "active").
  - `extras.discovery = {"swept": int, "candidates": int, "added": int, "known": int, "passed": int,
    "sweepDate": str|None, "newDays": 30, "passedTop": [{"name", "flag", "gfwType", "score", "why"}] (≤ 25, best first)}`.

- [ ] **Step 1: Write the failing tests**

```python
def test_extras_discovery_shape(blob):
    d = blob["extras"]["discovery"]
    assert {"swept", "candidates", "added", "known", "passed", "sweepDate", "newDays", "passedTop"} <= set(d)
    assert set(blob["extras"]["discovered"]) <= {v["id"] for v in blob["vessels"]}

def test_watchlist_ship_is_never_marked_active(tmp_path, monkeypatch):
    ...  # discovered.csv marks a watchlist MMSI known → not in extras.discovered
```

- [ ] **Step 2: Run them to see them fail.** - [ ] **Step 3: Implement.** - [ ] **Step 4: Run** `python -m pytest tests/test_seatrace_export.py -q` — pass.
- [ ] **Step 5: Commit** — `git commit -am "export: discovered ships and sweep summary"`

### Task 5: Console (badges, filter, ship card, briefing, Validation, Method & data)

**Files:**
- Modify: `views/seatrace/ui.js` (fleet row tag, `FCH` gets `['new', 'New ships']` with `S.f.new`, briefing point,
  Validation section "Discovery sweep", Method & data row and Limits sentence)
- Modify: `views/seatrace/addons.js` (`overviewSection()` "Discovered" line with reason, score and Dismiss;
  `.newtag` CSS)
- Test: browser check (below); `tests/js/build_smoke.py` must still pass.

**Interfaces:**
- Consumes: Task 4's `extras.discovered`, `extras.discovery` (read as `E.DISCOVERED`/`E.DISCOVERY` the way
  other extras are read).
- Dismiss key: `localStorage["st-dismissed-new"]` = JSON array of vessel ids; every access in try/catch.

Copy (fixed):
- Fleet tag, discovered ≤ 30 days: `NEW`, title "Discovered <d Mon> · <why>"; older: `Discovered <d Mon>`;
  active: `Active in mining areas since <d Mon>`.
- Briefing point: "<n> ships discovered this week (<total> in all): <top three names>." (omitted when total is 0).
- Validation heading: "Discovery sweep: ships found by what they do". Body states areas swept, candidates, added,
  already followed, passed over, the rule (Global Constraints numbers), and a table of `passedTop`.
- Method & data row: Layer "Discovered ships", Source "Global Fishing Watch v3 events API, area search
  (loitering, AIS gaps) over 45 mining areas, weekly, by `discover.py`", Notes: the rule and the cap.
  Limits sentence: "Discovered ships are found automatically from where they stopped: a lead to check, not
  evidence of mining. While GFW's track service is paused they show stations only."

- [ ] **Step 1: Implement the UI changes.**
- [ ] **Step 2: Browser check** — start the `survey-app-v2` preview, Mining ships / Last year: New ships chip lists
  the discovered ships; a ship card shows the Discovered line; Dismiss removes the badge and survives reload;
  with `localStorage` blocked (`Object.defineProperty(window, 'localStorage', {get(){throw 1}})` before load via
  a smoke page) the card still renders; Validation and Method & data show the new section and row; no console
  errors.
- [ ] **Step 3: `node --check` both files; `python -m pytest tests -q` passes.**
- [ ] **Step 4: Commit** — `git commit -am "console: new ships badge, filter, card, briefing, validation, method"`

### Task 6: First real sweep, tuning, docs, release

**Files:**
- Modify: `discover.py` constants (if tuning changes them), `docs/superpowers/specs/2026-12-03-ship-discovery-design.md`
  ("Builder's calls" → final numbers), `README.md` (section "Ship discovery")
- Data: `library/discovered.csv`, `library/vessels.csv`, `library/gfw_events.csv`, `library/tracks/`

- [ ] **Step 1:** `python discover.py` locally; print the score distribution, the added list and the 20 best
  passed-over ships. Check that bunker/cargo/fishing-support ships mostly fall below the bar and that
  DA YANG YI HAO and ANUANUA MOANA are added; adjust constants if not, re-run, record the final numbers and
  counts in the spec.
- [ ] **Step 2:** `python gfw_fetch.py --enrich --months 12` (pulls registry and events for the new ships and fills
  their stand-in positions); `python -m pytest tests -q`.
- [ ] **Step 3:** README section; commit; `git pull --rebase && git push` (GitHub's "Build console data"
  workflow rebuilds `prebuilt/`); wait for it to succeed.
- [ ] **Step 4:** Live check at https://vesseltracker-v2.streamlit.app: New ships chip, a discovered ship's card,
  Validation section, Method & data row, no errors. If the banner or extras look stale, reboot the app at
  share.streamlit.io, after asking the user.
