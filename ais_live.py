"""
Near-shore ship positions from aisstream.io, to keep the library updating while Global Fishing Watch's
track service is down (or lagging).

aisstream.io is a free live feed from shore-based AIS receivers (beta, no SLA, no history): it only sees ships
within roughly 40-70 km of a receiver, so ships far offshore stay silent until GFW is back. Needs a free key
(sign up at https://aisstream.io) in the AISSTREAM_API_KEY environment variable / repository secret.

    python ais_live.py --seconds 20400    # listen 5 h 40 min for the library's ships; a new file in ais_buffer/
    python ais_live.py --merge            # daily: move the buffer into library/tracks after GFW's last date,
                                          # and add GFW event positions (fill_from_events)

Rules: positions go into the ship's gfw_<MMSI>.csv track with Source "aisstream", one per ship per hour, and
only after the newest GFW position; when GFW data for those hours arrives, it replaces them (prefer_gfw).

GFW events: while GFW's per-ship track service is paused, its loitering and port-visit events (from the events
service, which still works, and covers ships far offshore) become hourly stand-in positions at the event's
location, Source "gfw_event". They too only go after the newest GFW position and give way to GFW tracks.
Stand-in positions are not continuous coverage, so gaps next to them are not counted as the ship going dark.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import random
import re
import sys
import time
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
LIBRARY = HERE / "library"
BUFFER_DIR = HERE / "ais_buffer"   # one file per recording session, so a long session never collides with the merge
STATUS_FILE = LIBRARY / "ais_status.json"      # written by the daily merge
RECORDER_FILE = LIBRARY / "ais_recorder.json"  # written by the recording sessions (their own file: no git conflicts)
EVENTS_FILE = LIBRARY / "gfw_events.csv"
WATCHLIST = LIBRARY / "watchlist_deep_sea_mining.csv"
URL = "wss://stream.aisstream.io/v0/stream"
SOURCE = "aisstream"
EVENT_SOURCE = "gfw_event"
STAND_IN = {SOURCE, EVENT_SOURCE}   # positions that stand in for GFW tracks until GFW covers those hours
EVENT_KINDS = {"loitering": "loitering", "port_visit": "port visit"}
MAX_SHIPS = 200                     # aisstream's limit per subscription
POSITION_TYPES = ["PositionReport", "StandardClassBPositionReport", "ExtendedClassBPositionReport",
                  "LongRangeAisBroadcastMessage"]
BUFFER_COLUMNS = ["mmsi", "time", "lat", "lon", "speed", "course", "name"]
QUICK_CLOSE_S = 5.0                 # a connection closed this soon with no data at all...
QUICK_CLOSES = 3                    # ...this many times in a row: the server is refusing us (e.g. a bad key)


def subscription(key: str, mmsis: list) -> dict:
    """The message aisstream needs within 3 s of connecting: the whole world, our ships, position messages."""
    return {"APIKey": key, "BoundingBoxes": [[[-90, -180], [90, 180]]],
            "FiltersShipMMSI": [str(m) for m in mmsis][:MAX_SHIPS], "FilterMessageTypes": POSITION_TYPES}


def _time(text) -> pd.Timestamp | None:
    """aisstream's time_utc, e.g. '2026-11-19 10:15:30.123456789 +0000 UTC' (nanoseconds dropped)."""
    m = re.match(r"(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d)", str(text or ""))
    return pd.Timestamp(m.group(1), tz="UTC") if m else None


def _num(*vals):
    for v in vals:
        try:
            if v is not None and v != "":
                return float(v)
        except (TypeError, ValueError):
            continue
    return None


def parse(msg: dict, wanted: set, received: pd.Timestamp | None = None) -> dict | None:
    """One position for a followed ship, or None (other ships, errors, 'not available' positions)."""
    kind = msg.get("MessageType")
    if kind not in POSITION_TYPES:
        return None
    meta, body = msg.get("MetaData") or {}, (msg.get("Message") or {}).get(kind) or {}
    mmsi = str(meta.get("MMSI") or body.get("UserID") or "")
    if mmsi not in wanted:
        return None
    lat = _num(meta.get("latitude"), meta.get("Latitude"), body.get("Latitude"))
    lon = _num(meta.get("longitude"), meta.get("Longitude"), body.get("Longitude"))
    if lat is None or lon is None or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        return None                         # 91 / 181 mean "not available"
    sog, cog = _num(body.get("Sog")), _num(body.get("Cog"))
    when = _time(meta.get("time_utc")) or received or pd.Timestamp.now(tz="UTC")
    return {"mmsi": mmsi, "time": when, "lat": round(lat, 6), "lon": round(lon, 6),
            "speed": sog if sog is not None and sog < 102.3 else float("nan"),       # 102.3: not available
            "course": cog if cog is not None and cog < 360 else float("nan"),
            "name": str(meta.get("ShipName") or "").strip()}


def hourly(rows: list) -> pd.DataFrame:
    """One position per ship per hour (the latest), like GFW's hourly tracks."""
    df = pd.DataFrame(rows, columns=BUFFER_COLUMNS)
    if not len(df):
        return df
    df["time"] = pd.to_datetime(df["time"], utc=True)
    df["hour"] = df["time"].dt.floor("h")
    out = df.sort_values("time").groupby(["mmsi", "hour"], as_index=False).last()
    return out[BUFFER_COLUMNS].sort_values(["mmsi", "time"]).reset_index(drop=True)


async def record(key: str, mmsis: list, seconds: float, connect=None, rows: list | None = None) -> list:
    """Listen for `seconds`, reconnecting with backoff; positions of the given ships, appended to `rows` (so
    the caller keeps what arrived even if this raises). Raises RuntimeError when aisstream reports an error or
    closes every connection at once with no data."""
    if connect is None:
        import websockets
        connect = lambda url: websockets.connect(url, compression="deflate", max_size=2 ** 22,  # noqa: E731
                                                 open_timeout=30)
    wanted, rows = {str(m) for m in mmsis}, (rows if rows is not None else [])
    deadline, wait, quick = time.monotonic() + seconds, 1.0, 0
    while time.monotonic() < deadline:
        opened, frames = time.monotonic(), 0
        try:
            async with connect(URL) as ws:
                await ws.send(json.dumps(subscription(key, mmsis)))
                async for raw in _until(ws, deadline):
                    frames += 1
                    try:
                        msg = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
                    except ValueError:
                        continue
                    if msg.get("error"):
                        raise RuntimeError(f"aisstream: {msg['error']}")
                    p = parse(msg, wanted, received=pd.Timestamp.now(tz="UTC"))
                    if p:
                        rows.append(p)
                        wait = 1.0
        except RuntimeError:                            # e.g. a bad key: the person has to act
            raise
        except Exception as exc:                        # dropped connection
            print(f"  connection: {exc}", flush=True)
        quick = quick + 1 if not frames and time.monotonic() - opened < QUICK_CLOSE_S else 0
        if quick >= QUICK_CLOSES:
            raise RuntimeError("aisstream closed every connection at once without sending data: "
                               "check the AISSTREAM_API_KEY secret")
        left = deadline - time.monotonic()
        if left <= 0:
            break
        await asyncio.sleep(min(wait, left))            # back off (with jitter), then resubscribe
        wait = min(60.0, wait * 2) * (1 + random.random() / 4)
    return rows


async def _until(ws, deadline: float):
    it = ws.__aiter__()
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return
        try:
            yield await asyncio.wait_for(it.__anext__(), timeout=left)
        except (StopAsyncIteration, asyncio.TimeoutError):
            return


# ---------- buffer (ais_buffer/, outside the library so recording does not invalidate the site's data) ----------

def buffer_files(path: Path = BUFFER_DIR) -> list:
    """The buffer's files: a folder of session files, or one file."""
    if path.is_dir():
        return sorted(path.glob("*.csv.gz"))
    return [path] if path.exists() else []


def read_buffer(path: Path = BUFFER_DIR) -> pd.DataFrame:
    files = buffer_files(path)
    if not files:
        return pd.DataFrame(columns=BUFFER_COLUMNS)
    df = pd.concat([pd.read_csv(f, dtype={"mmsi": str}) for f in files], ignore_index=True)
    df["time"] = pd.to_datetime(df["time"], utc=True)
    return df


def session_file(folder: Path | None = None, now: dt.datetime | None = None) -> Path:
    """This recording session's own buffer file."""
    now = now or dt.datetime.now(dt.timezone.utc)
    return (folder or BUFFER_DIR) / f"positions_{now:%Y%m%dT%H%M%S}.csv.gz"


def append_buffer(path: Path, rows: list) -> int:
    """Add positions to the buffer, one per ship per hour; returns the buffer's size."""
    new = hourly(rows)
    both = pd.concat([read_buffer(path), new], ignore_index=True) if len(new) else read_buffer(path)
    both = hourly(both.to_dict("records")) if len(both) else both
    path.parent.mkdir(parents=True, exist_ok=True)
    both.to_csv(path, index=False, compression={"method": "gzip", "mtime": 0})
    return len(both)


# ---------- daily merge into the library ------------------------------------------------------------------------

def newest_gfw(track: pd.DataFrame):
    """Time of the newest real GFW position (not a stand-in), or None."""
    if not len(track) or "Timestamp" not in track:
        return None
    src = track["Source"].fillna("").astype(str) if "Source" in track else pd.Series("", index=track.index)
    times = pd.to_datetime(track.loc[~src.isin(STAND_IN), "Timestamp"], errors="coerce")
    return times.max() if times.notna().any() else None


def prefer_gfw(track: pd.DataFrame) -> pd.DataFrame:
    """Drop stand-in positions (aisstream, GFW events) at or before the newest GFW position: GFW wins where it
    has data."""
    if "Source" not in track or not len(track):
        return track
    newest = newest_gfw(track)
    if newest is None:
        return track
    src = track["Source"].fillna("").astype(str)
    times = pd.to_datetime(track["Timestamp"], errors="coerce")
    return track[~(src.isin(STAND_IN) & (times <= newest))].reset_index(drop=True)


def followed_mmsis(library: Path = LIBRARY) -> list:
    """The library's MMSIs in priority order for aisstream's 200-ship limit: the mining watchlist, then ships the
    area sweep discovered (best score first), then the rest."""
    import discover
    cat = pd.read_csv(library / "vessels.csv", dtype=str).fillna("")
    ships = sorted({m for m in cat.get("mmsi", []) if re.fullmatch(r"\d{9}", m)})
    try:
        w = pd.read_csv(WATCHLIST, dtype=str)
        col = next((c for c in w.columns if c.strip().lower() == "mmsi"), None)
        watch = set(w[col].dropna().str.strip()) if col else set()
    except (FileNotFoundError, pd.errors.EmptyDataError):
        watch = set()
    found = [m for m in discover.added_mmsis(library) if m in ships]
    first = [m for m in ships if m in watch] + [m for m in found if m not in watch]
    return first + [m for m in ships if m not in set(first)]


def merge_into_library(buffer: Path = BUFFER_DIR, library: Path = LIBRARY) -> dict:
    """Move buffered positions into each ship's gfw_<MMSI>.csv after its newest GFW position, then clear the buffer
    (the files read; a session that lands meanwhile waits for the next merge).
    Ships whose track is a hand-made file (not gfw_*) are left alone."""
    files = buffer_files(buffer)
    buf = read_buffer(buffer)
    buf = hourly(buf.to_dict("records")) if len(buf) else buf    # sessions can overlap by an hour
    cat_path = library / "vessels.csv"
    cat = pd.read_csv(cat_path, dtype=str).fillna("")
    ships = positions = 0
    for mmsi, g in buf.groupby("mmsi"):
        hit = cat.index[cat["mmsi"] == mmsi]
        if not len(hit):
            continue
        i = hit[0]
        tf = cat.loc[i, "track_file"]
        if tf and not tf.startswith("gfw_"):
            continue
        fname = tf or f"gfw_{mmsi}.csv"
        path = library / "tracks" / fname
        old = pd.read_csv(path, dtype=str) if path.exists() else pd.DataFrame(columns=["Timestamp"])
        if "Source" not in old:
            old["Source"] = ""
        new = pd.DataFrame({"Timestamp": g["time"].dt.strftime("%Y-%m-%d %H:%M:%S"), "Latitude": g["lat"].astype(str),
                            "Longitude": g["lon"].astype(str),
                            "Speed": g["speed"].map(lambda x: "" if pd.isna(x) else f"{x:.1f}"),
                            "MMSI": mmsi, "ShipName": g["name"].fillna("").astype(str), "Source": SOURCE})
        both = prefer_gfw(pd.concat([old, new], ignore_index=True)
                          .drop_duplicates("Timestamp", keep="first").sort_values("Timestamp"))
        added = len(both) - len(old)
        if added <= 0:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        both.to_csv(path, index=False)
        if not tf:
            cat.loc[i, "track_file"] = fname
        ships, positions = ships + 1, positions + added
    cat.to_csv(cat_path, index=False)
    for f in files:
        f.unlink()
    return {"ships": ships, "positions": positions}


def event_positions(ev: pd.DataFrame, after, mmsi: str) -> pd.DataFrame:
    """Hourly stand-in positions for GFW loitering and port-visit events (at the event's location, the start, every
    whole hour and the end), only after `after` (the newest GFW position; None: all)."""
    out = []
    for _, e in ev.iterrows():
        t0 = pd.to_datetime(e["start"], errors="coerce", utc=True)
        t1 = pd.to_datetime(e["end"], errors="coerce", utc=True)
        lat, lon = pd.to_numeric(e.get("lat"), errors="coerce"), pd.to_numeric(e.get("lon"), errors="coerce")
        if pd.isna(t0) or pd.isna(t1) or pd.isna(lat) or pd.isna(lon) or t1 < t0:
            continue
        t0, t1 = t0.tz_localize(None), t1.tz_localize(None)
        times = pd.DatetimeIndex([t0]).append(pd.date_range(t0.ceil("h"), t1.floor("h"), freq="h")).append(
            pd.DatetimeIndex([t1])).floor("s").unique()
        if after is not None:
            times = times[times > after]
        kn = pd.to_numeric(e.get("kn"), errors="coerce") if e["kind"] == "loitering" else 0.0
        for t in times:
            out.append({"Timestamp": t.strftime("%Y-%m-%d %H:%M:%S"), "Latitude": f"{lat:.5f}",
                        "Longitude": f"{lon:.5f}", "Speed": "" if pd.isna(kn) else f"{kn:.1f}", "MMSI": mmsi,
                        "Source": EVENT_SOURCE})
    return pd.DataFrame(out, columns=["Timestamp", "Latitude", "Longitude", "Speed", "MMSI", "Source"])


def fill_from_events(library: Path = LIBRARY, events_file: Path | None = None) -> dict:
    """Rebuild each ship's GFW-event stand-in positions (after its newest GFW position) from gfw_events.csv.
    An hour that already has an aisstream position keeps that one (it is the ship's real position).
    Ships whose track is a hand-made file (not gfw_*) are left alone."""
    events_file = events_file or library / EVENTS_FILE.name
    if not events_file.exists():
        return {"ships": 0, "positions": 0}
    ev = pd.read_csv(events_file, dtype=str).fillna("")
    ev = ev[ev["kind"].isin(EVENT_KINDS)]
    cat_path = library / "vessels.csv"
    cat = pd.read_csv(cat_path, dtype=str).fillna("")
    ships = positions = 0
    for mmsi, g in ev.groupby("mmsi"):
        hit = cat.index[cat["mmsi"] == mmsi]
        if not len(hit):
            continue
        i = hit[0]
        tf = cat.loc[i, "track_file"]
        if tf and not tf.startswith("gfw_"):
            continue
        fname = tf or f"gfw_{mmsi}.csv"
        path = library / "tracks" / fname
        old = pd.read_csv(path, dtype=str) if path.exists() else pd.DataFrame(columns=["Timestamp"])
        if "Source" not in old:
            old["Source"] = ""
        old["Source"] = old["Source"].fillna("")
        kept = old[old["Source"] != EVENT_SOURCE]
        new = event_positions(g, newest_gfw(kept), mmsi)
        for col in kept.columns.difference(new.columns):        # identity (ShipName, Flag, IMO...) from the track
            vals = kept[col].dropna().astype(str)
            vals = vals[vals.str.strip() != ""]
            new[col] = vals.iloc[-1] if len(vals) else ""
        ais_hours = set(pd.to_datetime(kept.loc[kept["Source"] == SOURCE, "Timestamp"], errors="coerce").dt.floor("h"))
        new = new[~pd.to_datetime(new["Timestamp"]).dt.floor("h").isin(ais_hours)]
        both = (pd.concat([kept, new], ignore_index=True).drop_duplicates("Timestamp", keep="first")
                .sort_values("Timestamp").reset_index(drop=True))
        n_new = int((both["Source"] == EVENT_SOURCE).sum())
        positions, ships = positions + n_new, ships + bool(n_new)
        text = both.to_csv(index=False)
        if not len(both) or (path.exists() and path.read_text() == text):
            continue                                   # unchanged: leave the file (and its date) alone
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if not tf:
            cat.loc[i, "track_file"] = fname
    cat.to_csv(cat_path, index=False)
    return {"ships": ships, "positions": positions}


def write_status(file: Path | None = None, **fields) -> None:
    file = file or STATUS_FILE
    try:
        status = json.loads(file.read_text())
    except (FileNotFoundError, ValueError):
        status = {}
    status.update(fields)
    file.write_text(json.dumps(status, indent=1) + "\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seconds", type=float, default=1200, help="how long to listen (default 20 min)")
    ap.add_argument("--events", action="store_true", help="only rebuild the GFW event stand-in positions")
    ap.add_argument("--merge", action="store_true", help="merge the buffer into library/tracks instead of listening")
    args = ap.parse_args(argv)
    today = dt.date.today().isoformat()
    if args.events:
        e = fill_from_events()
        write_status(event_positions=e["positions"], event_ships=e["ships"])
        print(f"GFW event positions: {e['positions']} for {e['ships']} ships.")
        return 0
    if args.merge:
        n = merge_into_library()
        e = fill_from_events()
        write_status(last_merge=today, merged_positions=n["positions"], merged_ships=n["ships"],
                     event_positions=e["positions"], event_ships=e["ships"])
        print(f"Merged {n['positions']} aisstream positions for {n['ships']} ships into the library; "
              f"GFW event positions: {e['positions']} for {e['ships']} ships.")
        return 0
    key = os.environ.get("AISSTREAM_API_KEY", "").strip()
    if not key:
        print("No AISSTREAM_API_KEY: nothing recorded. Sign up at https://aisstream.io and add the key as a "
              "repository secret named AISSTREAM_API_KEY.")
        return 0
    mmsis = followed_mmsis()
    print(f"Listening {args.seconds:.0f}s to aisstream.io for {min(len(mmsis), MAX_SHIPS)} ships")
    rows, error = [], None
    try:
        asyncio.run(record(key, mmsis, args.seconds, rows=rows))
    except RuntimeError as exc:                   # bad key etc.: the person has to act
        error = str(exc)
    size = append_buffer(session_file(), rows) if rows else 0      # keep what arrived, even after an error
    seen = sorted({r["mmsi"] for r in rows})
    write_status(RECORDER_FILE, ok=error is None, error=error, last_attempt=today, last_positions=len(rows),
                 last_ships=len(seen))
    print(f"{len(rows)} positions from {len(seen)} ships; this session's file has {size} ship-hours.")
    if error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
