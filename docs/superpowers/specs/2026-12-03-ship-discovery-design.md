# Ship discovery: finding new ships in mining areas

Date: 2026-12-03. Status: approved; built. Final numbers from the first real sweep are in "As built" at the end.

## Intent

Bring in data for as many ships as possible, including ships nobody had flagged, and show how many the
site can examine or uncover. A "new ship" is one seen working in deep-sea mining areas that is
**not on the deep-sea mining watchlist** and was **not previously thought to be of note**. The site
should find these ships automatically, analyse them like any other, and make them stand out.

Why it matters: the watchlist only covers ships someone already suspected. The test of the site is
whether it uncovers ships that were not suspected: converted cargo ships, research ships of new
players, ships of states not yet linked to seabed mining.

## Current state (what this builds on)

- The site analyses only the ships in `library/vessels.csv` (99 today): 37 on the mining watchlist
  (`library/watchlist_deep_sea_mining.csv`), most of the rest added by the weekly GFW seismic-vessel
  search. A ship outside the library is never seen.
- GFW paused per-ship tracks on 2026-11-03. Since 2026-12-01, GFW loitering and port-visit events
  become hourly stand-in positions (`ais_live.fill_from_events`), so stations are still detected
  for any ship whose events we pull; survey lines need real tracks.
- **Recon, 2026-12-03:** GFW's v3 events API accepts a GeoJSON `geometry` filter (POST
  `/v3/events`) and then returns events for **all** ships in that area. A rough Clarion-Clipperton
  box, May-Nov 2026: 5,784 loitering events, 118 non-fishing ships, only 5 already in our library.
  Uncovered examples: DA YANG YI HAO (CHN, 47 stops), ANUANUA MOANA (COK, 158), MARCUS G. LANGSETH
  (USA seismic, 48), TANGAROA (NZL, 52). Noise: bunker tankers, cargo, fishing-company support ships.

## Goals

1. A weekly **area sweep**: GFW events for all ships inside the mining watch areas, last 12 months.
2. **Score** each non-fishing ship by what it did there; ships above a bar are **added automatically**
   to the library as Discovered (chosen by the user over a review queue), and analysed from then on.
3. **Acknowledge** them on the site: NEW badge with discovery date and reason, a filter, a briefing
   line, a Validation section with the counts, and the passed-over list for checking.
4. Library ships that are not on the watchlist and show up in the sweep get the same treatment,
   worded "active in mining areas" rather than "discovered".

## Non-goals

- Survey-line detection for discovered ships while GFW tracks are paused (stations only, from
  events). When tracks return, discovered ships must be in the weekly track pull, so it then happens
  without further work.
- Discovering ships outside the watch areas.
- A server-side review queue or accounts. Dismissing is per browser, like analyst notes.

## Anti-goals (a failure even if it runs)

- The fleet list flooded by fishing boats, fishing gear, bunker tankers or ferries.
- A ship that is already analysed is removed or loses its data because of the sweep.
- The weekly job or the console build becoming too slow to finish (weekly job limit is 90 min; the
  console build currently takes about 10 min on GitHub).
- Presenting a discovered ship as proven mining activity. The site says what it did and where, and
  that it was found automatically.

## Approaches considered

- **A. Area sweep with GFW events (chosen).** Finds ships by what they do inside mining areas, so
  converted or unexpected ships are caught. Reaches far offshore. Limited to stops (no survey lines)
  until GFW tracks return.
- B. Ship-type sweep: add every research, seismic, survey, drilling and cable ship GFW knows of.
  Thousands of ships, mostly irrelevant, and misses ships without those labels.
- C. Near-shore listening with aisstream over chosen areas. Mining areas are mostly beyond shore
  receivers, so little would be found.

## Design

### Watch areas

`reference_data/seabed_resources.csv` (43 named regions, bounding boxes: nodule fields, crust zones,
sulphide ridges and basins, covering the ISA contract areas) plus the polygons in
`reference_data/national_seabed_areas.geojson` (Cook Islands EEZ, Minamitorishima EEZ). Each is one
query geometry. Boxes are used as they are; a box crossing 180 is split in two (the file already
splits the Prime Crust Zone at 180). ISA contract polygons are not stored on disk (ISA terms) and are
not needed: every contract area lies inside one of these regions.

### Sweep (`discover.py`, new)

- For each area: POST `/v3/events` with `datasets` = loitering events and AIS gap events,
  `startDate` = 12 months ago, `endDate` = today minus 4 days (GFW lag), `geometry` = the area,
  paging with `limit=1000`/`nextOffset`. Same token, User-Agent header and retry rules as
  `gfw_fetch.py` (403 code 1010 without the header; 429 = busy, wait).
- Keep per event: GFW vessel id, MMSI (`ssvid`), name, flag, GFW vessel type, start, end, position,
  distance from port, area name.
- **Drop** vessel types `fishing`, `gear`, `passenger`, `inactive`, and loitering that starts within
  50 km of a port (harbour waiting, not work at sea; GFW gives the distance).
- Gap events count only toward the "areas visited" and are listed as evidence; they do not add hours.
- Ships without a valid 9-digit MMSI are recorded as `passed` with the reason "no MMSI" (the library
  and every later step are keyed by MMSI).

### Candidate score (per ship, 0-1)

`score = type_weight x activity`, where

- type_weight: `seismic_vessel` 1.0; `other_non_fishing` 0.7; unknown or missing 0.6; `carrier`,
  `bunker`, `cargo`, `tanker` 0.25; anything else 0.5.
- activity = 0.5 x min(1, loitering hours in areas / 240) + 0.3 x min(1, separate stops / 10) +
  0.2 x min(1, areas visited / 3).
- **Added** when score >= 0.35 and at least 24 h of loitering in areas and at least 2 stops.
  (DA YANG YI HAO and ANUANUA MOANA pass; a bunker tanker needs very heavy activity to pass.)
  The weights and bar are constants at the top of `discover.py`, to be checked against the first
  real run (see Builder's calls).
- **Cap:** at most 150 discovered ships in the library, best scores first; ships already added stay.
  Keeps the console build and page size in bounds and leaves aisstream room.

### What gets stored

- `library/discovered.csv`, one row per candidate ship ever seen: `mmsi, vessel_id, name, flag,
  gfw_type, first_seen` (date of the sweep that first scored it above the bar), `last_seen, score,
  hours, stops, areas` (names, `;`-separated), `status` (`added`, `known` for a library ship
  already present, `passed` for below the bar or over the cap), `why` (one sentence, e.g. "47 stops
  (310 h) in Clarion-Clipperton Zone and Prime Crust Zone (west), May-Nov 2026").
- Added ships get a `vessels.csv` row: name, flag, MMSI, ship_type from the GFW type (e.g.
  "Seismic vessel (GFW)", "Other (GFW)"), notes "Discovered <date> by the area sweep: <why>",
  source "Identity and events: Global Fishing Watch (area sweep)", track_file `gfw_<MMSI>.csv`.
- Rows are never removed by the sweep. `passed` ships that later pass the bar become `added`.

### Weekly pipeline

In `.github/workflows/gfw_weekly.yml`, a new step "Discover new ships" (`python discover.py`,
continue-on-error, GFW_TOKEN) after the track pulls and **before** `gfw_fetch.py --enrich`, so the
enrich step pulls registry details and all events for the new ships and `fill_from_events` gives
them positions. The commit step adds `library/discovered.csv`. The console data is rebuilt as now.
The step reports `areas swept, candidates, added, passed` in the job log and in
`library/gfw_status.json` under `discovery`.

When GFW tracks return: the weekly track pull must include discovered ships (by MMSI), so they get
real tracks and survey detection.

Timing (run of 2026-11-30, 97 ships): registry and events 4 min, console build 14 min, whole job
19 min. With up to 150 more ships and the sweep (about 45 areas x 2 event types, a few pages each)
the estimate is 60-70 min, so the job's `timeout-minutes` goes from 90 to 150.

### Groups and limits

- Discovered ships join the **Mining ships** group (they were seen working in mining areas), and
  appear in **All ships**. `library()` marks `mining` = watchlist or discovered (`added`).
- aisstream's 200-ship limit: `ais_live.followed_mmsis` orders watchlist first, then discovered by
  score, then the rest, and takes the first 200.

### On the site

Export (`webapp/seatrace_export.py`): `extras.discovered` = per vessel id `{status: "discovered" |
"active", firstSeen, why, score, areas}`, and `extras.discovery` = `{swept, candidates, added,
known, passed, sweepDate, passedTop: [up to 25 best passed-over ships with score and why]}`. The
blob's top-level keys do not change.

Console (`views/seatrace/ui.js`, `addons.js`; `console.html` stays byte-identical):

```
FLEET  [New ships 14]  Has detections  Mining watchlist  Cable watch
  ★ DA YANG YI HAO   NEW  P2
      Discovered 7 Dec · 47 stops in Clarion-Clipperton · seismic · CHN
```

- **NEW** badge on ships discovered in the last 30 days; after that a quieter "Discovered <date>"
  tag. Library ships of status `active`: tag "Active in mining areas since <date>".
- **New ships** filter chip in the fleet list (all discovered and active ships, newest first).
- Ship card: a "Discovered" line in the Ship overview with the reason, the score, and a **Dismiss**
  button that hides the badge and removes the ship from the New ships list in this browser only
  (`localStorage`, wrapped in try/catch). The ship stays analysed.
- Briefing: one point, "N ships discovered this week, M in total", naming the top three.
- Validation: section "Discovery sweep": areas swept, candidates, added, already known, passed over,
  the passed-over top 25 with reasons, and the rule.
- Method & data: a row for the area sweep (source, rule, cap) and a Limits sentence (stops only
  while GFW tracks are paused; automatic, so a discovered ship is a lead, not a finding).

## Constraints

- GFW data is CC BY-NC 4.0; credit it as now. Events API needs the User-Agent header.
- `console.html` byte-identical; additions to the blob go under `extras`.
- Tests must not write to the real `library/` (conftest redirects; follow that pattern).
- Prebuilt data must stay current (`inputs_stamp`): `discover.py` joins `_STAMP_CODE` if the site
  reads it, and `library/discovered.csv` joins the library fingerprint.

## Builder's calls

- Exact type weights and the bar: run the sweep once for real, print the score distribution and the
  top/bottom of the added and passed lists, and adjust so that known noise (bunker, cargo,
  fishing-company support ships) mostly falls below the bar. Record the final numbers in this
  document.
- Paging, retries and how many requests to send at once, within GFW's limits.
- Which GFW ship names to use when the event and the registry disagree (prefer the registry, as the
  enrich step does).
- The precise wording of badges and reasons, following the site's existing tone.
- Whether discovered ships appear on the map before the first enrich step has given them positions
  (they should not show as "no data" ships in the fleet list).

## As built (after the first real sweep, 2026-12-03)

The first sweep (28 of 30 areas; the other two re-swept the next day) found 5,729 ships and put 345 above the
bar. About half were fishing-net buoys and the rest included many fishing-support, tanker and carrier ships GFW's
event feed types as `other_non_fishing`. Changes, all constants at the top of `discover.py`:

- **Buoy names dropped** (`GEAR_NAME`): names with `%`, `NET`, `BUOY`, `IMULA`, `WANGBIAO`, or only digits.
- **Unknown type weight 0.6 -> 0.4** (`""`, `unknown`, `insufficient_data`); `fishing` 0.25.
- **A ship without a name is never added.**
- **GFW identity check** for ships above the bar that we do not already follow: GFW's vessel search
  (registry and classifier ship and gear types). A ship it also calls a tanker, carrier, cargo, bunker or
  fishing ship (any fishing gear) is scored with that weight (0.25). One 45 s try per ship and at most 30 min per
  run (`ID_BUDGET_S`); a ship not checked waits as `passed` ("not checked yet") for next week.
- **Okinawa Trough is not swept** (`SKIP_AREAS`): the box covers East China Sea anchorages, 44,000 events and
  5+ hours of paging, with 300+ oil-and-gas and fishing ships above the bar. GFW's `vesselTypes` filter returns
  nothing for seismic or research ships, so it cannot be trimmed on GFW's side. 29 areas are swept.
- **Own weekly workflow** (`.github/workflows/discover_weekly.yml`, Sundays 05:00 UTC, 300 min) instead of a
  step in the Monday job: the sweep takes about 2 hours. It has its own queue, so it never holds up the daily
  live-AIS merge, then rebuilds the console data. The Monday job keeps its 90 min limit and pulls the discovered
  ships' tracks and events as library ships.
- Requests that drop or time out while reading are retried (4 tries).

Unchanged: score = type weight x activity, bar 0.35, at least 24 h and 2 stops, cap 150, NEW for 30 days.
