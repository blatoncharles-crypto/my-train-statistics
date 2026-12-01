#!/usr/bin/env python3
"""Log my commute trips and their delays to data/trips.csv using the iRail API.

Stations, usual trains and travel days come from config/route.json. Run it in
the evening (after the last train). For each expected trip of the day it looks
the trains up with the iRail vehicle endpoint.

    python3 track_commute.py                  # today
    python3 track_commute.py --date 2026-11-18

Two delays are stored per trip:
  - train_delay_min:   delay of the train actually taken, at to_station
  - journey_delay_min: actual arrival at to_station minus planned_arrival - the NMBS
                       definition used for compensation. planned_arrival is the scheduled
                       arrival of the train I planned to take:
                         planned trip        -> the usual train (both delays are the same)
                         other, reason=choice     -> the chosen train itself (I left later/earlier
                                                     by choice, so only its own delay counts)
                         other, reason=disruption -> the usual train (it was late or cancelled)
`cancelled` says whether the usual train was cancelled (departure at from_station,
arrival at to_station, or every stop of the train).

Corrections made on the dashboard land in data/corrections.csv (append-only, the
latest row per date + direction wins). Every run applies them to trips.csv for
every corrected day from CORRECTION_WINDOW_DAYS ago up to tomorrow:
  - skipped -> status=skipped, source=manual, both delays empty (the arrival times
               are kept, so an undo can bring the delays back)
  - other   -> the chosen train, status=other, source=manual, the correction's reason
               (choice/disruption; missing = choice), delays fetched for it
  - planned -> back to the usual train, status=planned, source=auto, delays fetched again

Rules for existing rows on a day without a correction:
  - source=manual -> never touched
  - status=skipped -> never touched
  - status=planned -> left alone once it has a journey delay or the usual train was
                      cancelled (then journey_delay_min stays empty until a correction
                      says which train was taken)
  - status=other -> (re)fetched for the train in that row
Running it twice gives the same result and never adds duplicate rows.

Location check-ins (data/checkins.csv: timestamp,station,source - written by the checkin
workflow when an iPhone Shortcut sends a repository_dispatch on arriving at a station) tell
which train I actually took, from config "location_since" on and only for the day being logged:
  - check-ins are paired per day in time order: one at from_station followed by one at
    to_station is a trip (duplicates within CHECKIN_DEDUP_MIN at the same station are ignored)
  - the train: actual departure >= check-in - 2 min and actual arrival <= check-out + 5 min.
    Several fit, or no check-out -> up to 3 candidates. If the choice changes the reason (own
    choice vs. measured against the usual train) or which side of 30 min the journey delay
    falls, the trip is certainty=uncertain (?) and the workflow opens a GitHub issue
    "Confirm train: <date> <direction>"; otherwise the most likely train is used (📍 located)
  - a travel day without any check-in -> skipped, source=location
Priority: manual (a correction) > location > auto (the usual train).

Note: iRail only has real-time data for the current day, so a delay is only logged
when the script runs on the day itself (after the arrival). A trip without real-time
data is never logged as 0 minutes. A past day can be marked "skipped" at any time,
but "other train" only gets a delay on the day itself.
"""
import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parent
CONFIG_FILE = ROOT / "config" / "route.json"
TRIPS_FILE = ROOT / "data" / "trips.csv"
CORRECTIONS_FILE = ROOT / "data" / "corrections.csv"
CONNECTIONS_FILE = ROOT / "data" / "connections.json"   # timetable for the dashboard's "Other train" picker
CHECKINS_FILE = ROOT / "data" / "checkins.csv"          # station arrivals sent by the iPhone (checkin workflow)
FIELDS = ["date", "direction", "train", "from_station", "to_station", "scheduled_departure",
          "scheduled_arrival", "planned_arrival", "actual_arrival", "train_delay_min",
          "journey_delay_min", "status", "reason", "source", "cancelled", "certainty", "candidates"]
REASONS = ("choice", "disruption")
RESULT_FIELDS = ["planned_arrival", "actual_arrival", "train_delay_min", "journey_delay_min"]
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
CORRECTION_WINDOW_DAYS = 14   # same window the dashboard allows corrections in
API = "https://api.irail.be/v1/vehicle"
CONNECTIONS_API = "https://api.irail.be/v1/connections"
PICKER_WINDOW = (-60, 120)    # the picker offers trains from 1 h before to 2 h after the usual departure
CONNECTIONS_AHEAD_DAYS = 2    # connections.json runs to today + 2 days (and at least the next 2 travel days)
COMPENSATION_MIN = 30         # journey delay that counts for NMBS repeated-delay compensation
MAX_CANDIDATES = 3
CHECKIN_DEDUP_MIN = 10        # a second check-in at the same station within this many minutes is a duplicate
BOARD_SLACK = 2               # train departs at the earliest this many minutes before the check-in
ALIGHT_SLACK = 5              # ... and arrives at the latest this many minutes after the check-out
MAX_TRIP_MIN = 150            # a check-in and check-out further apart than this are not one trip
TZ = ZoneInfo("Europe/Brussels")


def get_vehicle(train, day, attempts=4):
    """Return the iRail vehicle data for `train` (e.g. "IC 506") on `day`, or None if it doesn't run."""
    params = {"id": "BE.NMBS." + train.replace(" ", ""), "date": day.strftime("%d%m%y"), "format": "json", "lang": "en"}
    return get_json(API, params, attempts)


def get_json(url, params, attempts=4):
    """GET an iRail endpoint, retrying the 502/504s it regularly returns. None on a 404."""
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params),
                                 headers={"User-Agent": "train-commute-tracker/1.0"})
    for i in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            err = e
        except (urllib.error.URLError, json.JSONDecodeError) as e:  # iRail sometimes returns a 502/504
            err = e
        if i == attempts - 1:
            raise err
        print(f"  request failed ({err}), retrying...", file=sys.stderr)
        time.sleep(5 * (i + 1))


def hhmm(ts):
    return datetime.fromtimestamp(int(ts), TZ).strftime("%H:%M")


def scheduled_trains(from_id, to_id, day, start, end):
    """[[train, departure, arrival]] of the direct trains from_id -> to_id leaving between minute
    `start` and `end` of `day` (scheduled times, HH:MM)."""
    return [[c["train"], c["departure"], c["arrival"]] for c in connections_between(from_id, to_id, day, start, end)]


def connections_between(from_id, to_id, day, start, end):
    """Direct trains from_id -> to_id with a scheduled departure between minute `start` and `end` of
    `day`: train, departure/arrival (HH:MM), dep/arr and dep_actual/arr_actual (minutes of the day;
    the actual times include iRail's real-time delay, so they only differ on the current day) and
    cancelled. Uses get_json, so the 502/504s iRail regularly returns are retried."""
    found, t = {}, max(0, start)
    for _ in range(10):                        # 6 connections per page
        if t > end:
            break
        data = get_json(CONNECTIONS_API, {"from": from_id, "to": to_id, "date": day.strftime("%d%m%y"),
                                          "time": f"{t // 60:02d}{t % 60:02d}", "timesel": "departure",
                                          "format": "json", "lang": "en", "results": 6})
        conns = (data or {}).get("connection", [])
        latest = t
        for c in conns:
            dep, arr = hhmm(c["departure"]["time"]), hhmm(c["arrival"]["time"])
            m = int(dep[:2]) * 60 + int(dep[3:])
            latest = max(latest, m)
            if datetime.fromtimestamp(int(c["departure"]["time"]), TZ).date() != day or not start <= m <= end:
                continue
            if int((c.get("vias") or {}).get("number", 0)) == 0:
                d, a = c["departure"], c["arrival"]
                am = int(arr[:2]) * 60 + int(arr[3:])
                found[d["vehicleinfo"]["shortname"]] = {
                    "train": d["vehicleinfo"]["shortname"], "departure": dep, "arrival": arr, "dep": m, "arr": am,
                    "dep_actual": m + round(int(d.get("delay") or 0) / 60), "arr_actual": am + round(int(a.get("delay") or 0) / 60),
                    "cancelled": "1" in (d.get("canceled"), a.get("canceled"))}
        if not conns or latest < t:
            break
        t = latest + 1
    return sorted(found.values(), key=lambda c: c["dep"])


def update_connections(config, today):
    """Write data/connections.json: the direct trains around the usual departure, per travel day and
    direction, from CORRECTION_WINDOW_DAYS ago up to and including today + CONNECTIONS_AHEAD_DAYS, and
    at least the next CONNECTIONS_AHEAD_DAYS travel days (so on a Friday, Monday and Tuesday). The
    dashboard offers today's and tomorrow's trips, so tomorrow must be there before tomorrow's evening
    run. The picker reads this file instead of calling iRail from the browser (iRail answers ~15% of
    requests with a 504). Past days already in the file are kept (their timetable doesn't change);
    today and later are fetched again, and if that fails the data already there is kept. Days outside
    the window are dropped, so the file stays small."""
    try:
        old = json.loads(CONNECTIONS_FILE.read_text()).get("days", {})
    except (OSError, ValueError):
        old = {}
    is_travel = lambda d: DAYS[d.weekday()] in config["travel_days"]
    window = {today + timedelta(days=n) for n in range(-CORRECTION_WINDOW_DAYS, CONNECTIONS_AHEAD_DAYS + 1)}
    ahead, nxt = 0, today
    while ahead < CONNECTIONS_AHEAD_DAYS and nxt < today + timedelta(days=14):
        nxt += timedelta(days=1)
        if is_travel(nxt):
            window.add(nxt)
            ahead += 1
    travel = sorted(d for d in window if is_travel(d))
    home, work = config["stations"]["home"]["id"], config["stations"]["work"]["id"]
    legs = {"out": (home, work), "back": (work, home)}
    days, fetched = {}, 0
    for day in travel:
        key = day.isoformat()
        if day < today and set(old.get(key, {})) >= set(config["trains"]):
            days[key] = old[key]
            continue
        try:
            entry = {}
            for direction, usual in config["trains"].items():
                dep = int(usual["departure"][:2]) * 60 + int(usual["departure"][3:])
                entry[direction] = scheduled_trains(*legs[direction], day, dep + PICKER_WINDOW[0], dep + PICKER_WINDOW[1])
                if not entry[direction]:               # never store an empty timetable: it would never be re-fetched
                    raise ValueError(f"no {direction} trains returned")
            days[key] = entry
            fetched += 1
        except Exception as e:                     # never let the picker data break the evening run
            kept = key in old
            print(f"::warning::connections.json: fetching {key} failed ({e}) - "
                  f"{'kept the data already there' if kept else 'no data for that day yet'}")
            if kept:
                days[key] = old[key]
    lines = ",\n".join(f'  "{k}": {json.dumps(v, separators=(",", ":"))}' for k, v in sorted(days.items()))
    updated = datetime.now(TZ).replace(microsecond=0).isoformat()
    text = '{"updated": %s, "window_minutes": %s, "days": {\n%s\n}}\n' % (
        json.dumps(updated), json.dumps(list(PICKER_WINDOW)), lines)
    CONNECTIONS_FILE.write_text(text)
    print(f"data/connections.json updated ({len(days)} days {min(days, default='-')} .. {max(days, default='-')}, "
          f"{fetched} fetched, {len(text)} bytes)")


def minutes_between(later, earlier):
    """Whole minutes from HH:MM `earlier` to HH:MM `later` (same day)."""
    (h1, m1), (h2, m2) = (map(int, later.split(":")), map(int, earlier.split(":")))
    return (h1 * 60 + m1) - (h2 * 60 + m2)


def lookup(train, day, from_id, to_id):
    """Look up one train between two stations. Returns (info, None) or (None, reason).

    info: scheduled_departure, scheduled_arrival, arr_ts (scheduled arrival, unix),
    cancelled (bool) and - only when iRail has real-time data for it - actual_ts and
    train_delay_min."""
    data = get_vehicle(train, day)
    if data is None:
        return None, f"{train} does not run on {day}"
    stops = data["stops"]["stop"]
    ids = [s["stationinfo"]["id"] for s in stops]
    if from_id not in ids or to_id not in ids[ids.index(from_id) + 1:]:
        return None, f"{train} does not run from {from_id} to {to_id}"
    dep = stops[ids.index(from_id)]
    arr = stops[ids.index(to_id, ids.index(from_id) + 1)]
    cancelled = ("1" in (dep.get("departureCanceled"), dep.get("canceled"), arr.get("arrivalCanceled"))
                 or all(s.get("canceled") == "1" for s in stops))
    info = {"scheduled_departure": hhmm(dep["scheduledDepartureTime"]),
            "scheduled_arrival": hhmm(arr["scheduledArrivalTime"]),
            "dep_ts": int(dep["scheduledDepartureTime"]), "arr_ts": int(arr["scheduledArrivalTime"]),
            "dep_actual_ts": int(dep["scheduledDepartureTime"]) + int(dep.get("departureDelay") or 0),
            "cancelled": cancelled}
    # iRail only serves real-time delays for the current day (older days come back as 0).
    actual_ts = info["arr_ts"] + int(arr.get("arrivalDelay") or 0)
    if not cancelled and day == datetime.now(TZ).date() and (arr.get("arrived") == "1" or actual_ts <= time.time()):
        info.update(actual_ts=actual_ts, train_delay_min=round((actual_ts - info["arr_ts"]) / 60))
    return info, None


def minute_of(ts):
    t = datetime.fromtimestamp(int(ts), TZ)
    return t.hour * 60 + t.minute


def hm(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def read_checkins():
    """[(datetime in Belgian time, station id)] from data/checkins.csv, oldest first."""
    events = []
    for r in read_csv(CHECKINS_FILE):
        try:
            when = datetime.fromisoformat(r["timestamp"].strip().replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=TZ)
        events.append((when.astimezone(TZ), r.get("station", "").strip()))
    return sorted(events)


def parse_candidates(text):
    """'IC 506/08:08/planned/7|IC 3607/08:22/disruption/19' -> list of dicts."""
    out = []
    for part in filter(None, (text or "").split("|")):
        train, dep, kind, journey = (part.split("/") + ["", "", "", ""])[:4]
        out.append({"train": train, "dep": dep, "kind": kind, "journey": journey})
    return out


def is_complete(row):
    """A row the evening run doesn't need to look at again."""
    return row["journey_delay_min"] != "" or (row["status"] == "planned" and row["cancelled"] == "true")


def read_csv(path):
    if not path.exists():
        return []
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def write_trips(rows):
    rows.sort(key=lambda r: (r["date"], r["scheduled_departure"] or "99:99", r["direction"]))
    TRIPS_FILE.parent.mkdir(exist_ok=True)
    with TRIPS_FILE.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def latest_corrections():
    """{(date, direction): correction} with the last row per key (file order = time order)."""
    latest = {}
    for c in read_csv(CORRECTIONS_FILE):
        if c["direction"] in ("out", "back") and c["status"] in ("planned", "skipped", "other"):
            if c["status"] == "other" and c.get("reason") not in REASONS:
                c["reason"] = "choice"
            latest[(c["date"], c["direction"])] = c
    return latest


class Day:
    def __init__(self, day, config, rows, by_key, checkins=()):
        self.day, self.config, self.rows, self.by_key = day, config, rows, by_key
        since = config.get("location_since")
        # check-ins only count from location_since on, and only on the day itself (real-time delays)
        self.located = bool(since) and day.isoformat() >= since and day == datetime.now(TZ).date()
        self.checkins = [(t.hour * 60 + t.minute, sid) for t, sid in checkins if t.date() == day]
        home, work = config["stations"]["home"]["id"], config["stations"]["work"]["id"]
        self.legs = {"out": (home, work), "back": (work, home)}

    def new_row(self, direction):
        from_id, to_id = self.legs[direction]
        usual = self.config["trains"][direction]
        row = {"date": self.day.isoformat(), "direction": direction, "train": usual["train"],
               "from_station": from_id, "to_station": to_id, "scheduled_departure": usual["departure"],
               "scheduled_arrival": "", "planned_arrival": "", "actual_arrival": "", "train_delay_min": "",
               "journey_delay_min": "", "status": "planned", "reason": "", "source": "auto", "cancelled": "false",
               "certainty": "", "candidates": ""}
        self.rows.append(row)
        self.by_key[(row["date"], direction)] = row
        return row

    def fetch(self, label, train, from_id, to_id):
        info, reason = lookup(train, self.day, from_id, to_id)
        if info is None:
            print(f"{label}: {train} - {reason}", file=sys.stderr)
        elif "actual_ts" not in info and not info["cancelled"]:
            print(f"{label}: {train} - no real-time arrival data (not arrived yet, or not today)")
        return info

    def measure(self, label, direction, train, from_id, to_id, reason="disruption", known=None):
        """Fields for a trip on `train` (the usual one or another).

        The journey delay is measured against the usual train, except for reason=choice, where
        the chosen train is the planned one. `known` is an existing row for the same train: if
        iRail has no real-time data any more, its actual arrival is reused (e.g. when only the
        reason changes after the day). Returns None if no train can be found at all."""
        usual_name = self.config["trains"][direction]["train"]
        against_usual = train == usual_name or reason != "choice"
        usual = self.fetch(label, usual_name, from_id, to_id) if against_usual else None
        taken = usual if train == usual_name else self.fetch(label, train, from_id, to_id)
        planned = usual if against_usual else taken
        fields = {k: "" for k in RESULT_FIELDS}
        if usual:
            fields["cancelled"] = "true" if usual["cancelled"] else "false"
        if planned:
            fields["planned_arrival"] = planned["scheduled_arrival"]
        if taken:
            fields.update(scheduled_departure=taken["scheduled_departure"], scheduled_arrival=taken["scheduled_arrival"])
            if "actual_ts" in taken:
                fields.update(actual_arrival=hhmm(taken["actual_ts"]), train_delay_min=str(taken["train_delay_min"]))
            elif known and known.get("actual_arrival") and known.get("train_delay_min") != "":
                fields.update(actual_arrival=known["actual_arrival"], train_delay_min=known["train_delay_min"])
        if fields["train_delay_min"] != "" and planned is taken:
            fields["journey_delay_min"] = fields["train_delay_min"]          # planned train = train taken
        elif taken and "actual_ts" in taken and planned:
            fields["journey_delay_min"] = str(round((taken["actual_ts"] - planned["arr_ts"]) / 60))
        elif fields["actual_arrival"] and fields["planned_arrival"]:
            fields["journey_delay_min"] = str(minutes_between(fields["actual_arrival"], fields["planned_arrival"]))
        return fields if usual or taken else None

    def describe(self, row):
        if row["journey_delay_min"] != "":
            extra = f" (train {row['train_delay_min']}, {row['reason']})" if row["status"] == "other" else ""
            return f"journey delay {row['journey_delay_min']} min{extra}"
        return "usual train cancelled, journey delay unknown" if row["cancelled"] == "true" else "delay unknown"

    def apply_correction(self, direction, corr):
        """Bring the trips.csv row in line with the latest correction for this trip."""
        self._apply_correction(direction, corr)
        row = self.by_key.get((self.day.isoformat(), direction))
        if row and (row["certainty"] or row["candidates"]):
            row.update(certainty="", candidates="")      # I said which train it was

    def _apply_correction(self, direction, corr):
        key, label = (self.day.isoformat(), direction), f"{self.day} {direction}"
        usual = self.config["trains"][direction]["train"]
        row = self.by_key.get(key)
        status = corr["status"]

        if status == "skipped":
            if row and row["status"] == "skipped" and row["source"] == "manual":
                return
            row = row or self.new_row(direction)
            row.update(status="skipped", reason="", source="manual", train_delay_min="", journey_delay_min="")
            print(f"{label}: marked as not travelled")
            return

        if status == "other":
            train, reason = corr["train"].strip(), corr["reason"]
            if (row and row["status"] == "other" and row["source"] == "manual" and row["train"] == train
                    and row["reason"] == reason and is_complete(row)):
                return
            row = row or self.new_row(direction)
            known = dict(row) if row["train"] == train else None
            fields = self.measure(label, direction, train, row["from_station"], row["to_station"], reason, known)
            row.update(train=train, status="other", reason=reason, source="manual", **{k: "" for k in RESULT_FIELDS})
            if fields:
                row.update(fields)
            print(f"{label}: other train {train} ({reason}), {self.describe(row)}")
            return

        # planned: undo any correction
        if row is None or (row["source"] in ("auto", "location") and row["status"] == "planned" and row["train"] == usual):
            return self.auto_update(direction, infer=False)   # nothing to undo, normal logging
        # undoing "skipped" on the usual train: its arrival times are still there
        keep = row["train"] == usual and row["actual_arrival"] and row["planned_arrival"]
        old = {k: row[k] for k in ("planned_arrival", "actual_arrival")}
        fields = self.measure(label, direction, usual, row["from_station"], row["to_station"])
        row.update(train=usual, status="planned", reason="", source="auto", **{k: "" for k in RESULT_FIELDS})
        if fields:
            row.update(fields)
        if row["journey_delay_min"] == "" and row["cancelled"] != "true" and keep:
            delay = str(minutes_between(old["actual_arrival"], old["planned_arrival"]))
            row.update(old, train_delay_min=delay, journey_delay_min=delay)
        print(f"{label}: back to the usual train {usual}, {self.describe(row)}")

    def trips_from_checkins(self):
        """{direction: {"cin": minute or None, "cout": minute or None}} from today's check-ins."""
        stations = {self.legs[d][0]: d for d in self.legs}             # from_station -> direction
        events = []
        for m, sid in self.checkins:
            if sid not in stations:
                continue
            if events and events[-1][1] == sid and m - events[-1][0] < CHECKIN_DEDUP_MIN:
                continue                                                 # duplicate
            events.append((m, sid))
        dep = {d: int(t["departure"][:2]) * 60 + int(t["departure"][3:]) for d, t in self.config["trains"].items()}
        found = {}
        def keep(direction, trip, anchor):
            old = found.get(direction)
            if not old or abs(anchor - dep[direction]) < abs(old["anchor"] - dep[direction]):
                found[direction] = {**trip, "anchor": anchor}
        i = 0
        while i < len(events):
            (m, sid), nxt = events[i], events[i + 1] if i + 1 < len(events) else None
            d = stations[sid]
            if nxt and nxt[1] == self.legs[d][1] and nxt[0] - m <= MAX_TRIP_MIN:
                keep(d, {"cin": m, "cout": nxt[0]}, m)                   # check-in followed by check-out
                i += 2
                continue
            # a lone check-in: departing from here, or arriving here at the end of the other direction?
            other = next(x for x in self.legs if self.legs[x][1] == sid)
            if abs(m - dep[d]) <= abs(m - dep[other]):
                keep(d, {"cin": m, "cout": None}, m)
            else:
                keep(other, {"cin": None, "cout": m}, dep[other])
            i += 1
        return found

    def infer(self, label, direction):
        """Which train did I take according to the check-ins? None if there are none for this trip.

        Returns {"best": candidate, "candidates": [...], "certainty": "located"|"uncertain"}; each
        candidate has train, dep (minute), kind ("planned"/"choice"/"disruption") and journey."""
        trip = self.trips_from_checkins().get(direction)
        if not trip:
            return None
        cin, cout = trip["cin"], trip["cout"]
        usual = self.config["trains"][direction]
        from_id, to_id = self.legs[direction]
        dep0 = int(usual["departure"][:2]) * 60 + int(usual["departure"][3:])
        info = self.fetch(label, usual["train"], from_id, to_id)
        usual_cancelled = bool(info and info["cancelled"])
        usual_dep_actual = minute_of(info["dep_actual_ts"]) if info else dep0
        usual_arr = minute_of(info["arr_ts"]) if info else None

        start, end = (cin - BOARD_SLACK, cin + 120) if cin is not None else (cout - 120, cout + ALIGHT_SLACK)
        fits = []
        for c in connections_between(from_id, to_id, self.day, start - 30, end):
            if c["cancelled"]:
                continue
            if cin is not None and c["dep_actual"] < cin - BOARD_SLACK:
                continue
            if cout is not None and not (c["arr_actual"] <= cout + ALIGHT_SLACK and (cin is None or c["arr_actual"] > cin)):
                continue
            if c["train"] == usual["train"]:
                kind, journey = "planned", c["arr_actual"] - c["arr"]
            else:
                late_for_usual = cin is not None and cin > dep0
                waited = usual_cancelled or usual_dep_actual > c["dep_actual"]
                kind = "choice" if late_for_usual or not waited else "disruption"
                journey = c["arr_actual"] - (c["arr"] if kind == "choice" or usual_arr is None else usual_arr)
            fits.append({**c, "kind": kind, "journey": journey})
        if not fits:
            print(f"{label}: check-ins found, but no train fits them - using the usual train", file=sys.stderr)
            return None
        if cout is not None:      # the train that got me there just before I checked out
            fits.sort(key=lambda c: (-c["arr_actual"], c["dep"]))
        else:                     # no check-out: the first trains after I got to the station
            fits.sort(key=lambda c: (c["dep_actual"], c["dep"]))
        cands = fits[:MAX_CANDIDATES]
        # Only ask when the choice matters: own choice vs. measured against the usual train (the usual
        # train itself or a disruption), or which side of the compensation line the journey delay falls.
        buckets = {(c["kind"] == "choice", c["journey"] >= COMPENSATION_MIN) for c in cands}
        sure = len(buckets) == 1 or (len(fits) == 1 and cout is not None)
        return {"best": cands[0], "candidates": cands, "certainty": "located" if sure else "uncertain"}

    def auto_update(self, direction, infer=True):
        """Normal logging for a day without a correction (only for the day being logged)."""
        key, label = (self.day.isoformat(), direction), f"{self.day} {direction}"
        usual = self.config["trains"][direction]
        row = self.by_key.get(key)
        if row:
            if row["source"] == "manual":
                print(f"{label}: manual row, kept as is")
                return
            if row["status"] == "skipped":
                print(f"{label}: skipped, nothing to fetch")
                return
            if is_complete(row) and (row["status"] == "planned" or row["certainty"] or row["source"] == "location"):
                print(f"{label}: already logged ({row['train']}, {self.describe(row)})")
                return
            train = row["train"] if row["status"] == "other" else usual["train"]
            from_id, to_id = row["from_station"], row["to_station"]
            reason = (row["reason"] or "choice") if row["status"] == "other" else "disruption"
        else:
            train = usual["train"]
            from_id, to_id = self.legs[direction]
            reason = "disruption"

        if infer and self.located and not self.checkins:
            # no check-in at all on this travel day: I didn't travel. Keep the usual train's arrival
            # times (no delays), so "As planned" can bring the delay back if the phone just missed it.
            fields = self.measure(label, direction, usual["train"], from_id, to_id) or {}
            row = row or self.new_row(direction)
            row.update(fields, train=usual["train"], status="skipped", reason="", source="location",
                       train_delay_min="", journey_delay_min="", certainty="", candidates="")
            print(f"{label}: no check-ins today -> not travelled (location)")
            return
        found = self.infer(label, direction) if infer and self.located else None
        if found:
            best = found["best"]
            train = best["train"]
            reason = "disruption" if best["kind"] == "planned" else best["kind"]
        fields = self.measure(label, direction, train, from_id, to_id, reason)
        if not fields or (fields["journey_delay_min"] == "" and fields.get("cancelled") != "true"):
            return                                       # never log a trip without a real result
        row = row or self.new_row(direction)
        row.update(fields, train=train)
        if found:
            other = train != usual["train"]
            row.update(status="other" if other else "planned", reason=reason if other else "", source="location",
                       certainty=found["certainty"],
                       candidates="" if found["certainty"] == "located" else "|".join(
                           f"{c['train']}/{hm(c['dep'])}/{c['kind']}/{c['journey']}" for c in found["candidates"]))
            print(f"{label}: check-ins -> {train} ({'📍 located' if found['certainty'] == 'located' else '? uncertain: ' + row['candidates']})")
        if row["scheduled_departure"] != usual["departure"] and row["status"] == "planned":
            print(f"{label}: note - {train} now departs at {row['scheduled_departure']}, "
                  f"config says {usual['departure']}", file=sys.stderr)
        print(f"{label}: {train} {row['scheduled_departure']}, {self.describe(row)}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", type=date.fromisoformat, default=datetime.now(TZ).date())
    run_day = parser.parse_args().date
    config = json.loads(CONFIG_FILE.read_text())
    today = datetime.now(TZ).date()

    rows = [{**dict.fromkeys(FIELDS, ""), **r} for r in read_csv(TRIPS_FILE)]   # older files lack newer columns
    before = json.dumps(rows, sort_keys=True)
    by_key = {(r["date"], r["direction"]): r for r in rows}
    corrections = latest_corrections()
    checkins = read_checkins()
    was_asking = {(r["date"], r["direction"]) for r in rows if r["certainty"] == "uncertain"}

    first, last = today - timedelta(days=CORRECTION_WINDOW_DAYS), today + timedelta(days=1)
    days = {run_day} | {date.fromisoformat(d) for d, _ in corrections if first.isoformat() <= d <= last.isoformat()}

    for day in sorted(days):
        if DAYS[day.weekday()] not in config["travel_days"]:
            if day == run_day:
                print(f"{day} is not a travel day, nothing to do.")
            continue
        d = Day(day, config, rows, by_key, checkins)
        for direction in config["trains"]:
            corr = corrections.get((day.isoformat(), direction))
            if corr:
                d.apply_correction(direction, corr)
            elif day == run_day:
                d.auto_update(direction)

    try:
        update_connections(config, today)
    except Exception as e:                         # the picker data must never break the evening run
        print(f"::warning::connections.json not updated: {e}")

    if json.dumps(rows, sort_keys=True) != before:
        write_trips(rows)
        print("data/trips.csv updated")
    write_confirmations(config, rows, was_asking)


def write_confirmations(config, rows, was_asking):
    """Tell the workflow which "Confirm train" issues to open or close (tab-separated lines).
    An uncertain trip is one where the choice changes the reason or the 30-minute line."""
    names = {s["id"]: s["name"] for s in config["stations"].values()}
    label = {"planned": "the usual train", "choice": "own choice", "disruption": "due to delay"}
    lines = []
    for r in rows:
        key, title = (r["date"], r["direction"]), f"Confirm train: {r['date']} {r['direction']}"
        if r["certainty"] == "uncertain":
            body = (f"The evening run couldn't tell which train you took on {r['date']} "
                    f"({names.get(r['from_station'], r['from_station'])} → {names.get(r['to_station'], r['to_station'])}), "
                    f"and the choice changes the reason or whether it's a compensation case "
                    f"(journey delay ≥ {COMPENSATION_MIN} min):\\n\\n" +
                    "".join(f"- {c['dep']} · {c['train']} ({label.get(c['kind'], c['kind'])}): journey delay "
                            f"{'+' if c['journey'].lstrip('-').isdigit() and int(c['journey']) > 0 else ''}{c['journey']} min\\n"
                            for c in parse_candidates(r["candidates"])) +
                    "\\nOpen the dashboard and tap the right train on that trip.")
            lines.append(f"open\t{title}\t{body}")
        elif key in was_asking:
            lines.append(f"close\t{title}\t")
    for line in lines:
        print("confirm:", *line.split("\t")[:2])
    if os.environ.get("CONFIRM_FILE"):
        Path(os.environ["CONFIRM_FILE"]).write_text("".join(l + "\n" for l in lines))


if __name__ == "__main__":
    main()
