"""
Uber Rail Radar v4.1 - follows you, thinks like a stranded passenger, never disturbs you while driving.

For every cancelled, badly delayed or short-terminated train it asks, per destination:
  1. What are this passenger's real options?  next direct train (any operator), a one-change
     connection, a train from a walkable nearby station, tram, Merseyrail, replacement bus.
  2. How late will they get home vs. plan?    (best alternative arrival - planned arrival)
  3. Would they pay the Uber fare for that?   willingness-to-pay curve by delay, time of day,
     last-train-gone, airport trips.
  4. How many people is that?                 train length x how full x share going there.
  5. Is it worth YOUR drive?                  other drivers nearby, how long the demand lasts,
     and your live distance from the station (OwnTracks -> ntfy, optional).
Only one alert per incident, with a 1-10 score - and only during your shifts.

v4: reads your live location + speed (OwnTracks -> private ntfy topic). Watches the stations
around you anywhere in the UK, only alerts for STRONG opportunities you can reach within
MAX_DRIVE minutes, and holds every alert while you are driving - it fires once you stop.

v4.1 health checks (each one tells you once when it breaks, and once when it's fixed):
  rail data   most stations failing, or the hubs suddenly showing no trains at all
  location    OwnTracks not reporting for LOC_STALE_MIN minutes during your shift
  alerts      a phone alert that couldn't be delivered after 3 tries (emailed via healthchecks.io)
  script      the scan crashing several times in a row, or the whole run dying
Plus a quiet "radar on" message at the start of each shift, so silence never leaves you guessing.

Run:  python monitor.py           (one check)
      python monitor.py --loop    (keeps checking until the shift ends)

Environment
  RDM_API_KEY        Rail Data Marketplace consumer key                       (required)
  NTFY_TOPIC         ntfy topic for alerts                                    (required)
  LOC_TOPIC          optional private ntfy topic your OwnTracks app posts location to
  HEALTHCHECK_URL    optional healthchecks.io ping URL
Tuning (optional)
  MIN_FARE=30  MIN_GROUPS=3.0  MIN_VALUE=150  MAX_DRIVE=20  IDLE_MIN=4  SURGE=1.0
  FARE_BASE=2.5  FARE_PER_MILE=1.25  FARE_PER_MIN=0.20
  SHIFT_START=12  SHIFT_END_WEEKDAY=3  SHIFT_END_WEEKEND=7  WEEKEND_SHIFTS=4,5,6 (Fri,Sat,Sun)
  DRY_RUN=1  print instead of sending        IGNORE_SHIFT=1  run outside shift hours
"""

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from bisect import bisect_left
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
UK = ZoneInfo("Europe/London")


def env_f(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


CFG = {k: env_f(k, v) for k, v in {
    "MIN_FARE": 30, "MIN_GROUPS": 3.0, "MIN_VALUE": 150, "SURGE": 1.0, "MAX_DRIVE": 20,
    "NEAR_STATIONS": 15, "POLL_NEAR": 120, "MAX_WATCH": 45, "DRIVING_KMH": 12, "IDLE_MIN": 4,
    "FARE_BASE": 2.5, "FARE_PER_MILE": 1.25, "FARE_PER_MIN": 0.20, "ROAD_FACTOR": 1.3,
    "MAX_MILES": 220, "LOOKAHEAD_MIN": 60, "LOOKBACK_MIN": 25, "MIN_DELAY": 30,
    "POLL_HUBS": 60, "POLL_OTHERS": 180, "POLL_HOT": 30,
    "SHIFT_START": 12, "SHIFT_END_WEEKDAY": 3, "SHIFT_END_WEEKEND": 7, "PRE_SHIFT_MIN": 30,
    "REALERT_MIN": 90, "CITY_MPH": 22, "OPEN_MPH": 50,
    "LOC_STALE_MIN": 45, "RAIL_FAIL_SHARE": 0.5, "BAD_LOOPS": 4,
}.items()}
WEEKEND_SHIFTS = {int(x) for x in os.environ.get("WEEKEND_SHIFTS", "4,5,6").split(",") if x.strip()}

API_URL = os.environ.get(
    "RDM_URL",
    "https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS/api/20220120/"
    "GetDepBoardWithDetails/{crs}?numRows=150&timeWindow=120",
)

# ---------------------------------------------------------------- geography
STATIONS = {
    "MAN": "Manchester", "MCV": "Manchester", "MCO": "Manchester", "DGT": "Manchester",
    "SFD": "Manchester", "MIA": "Manchester", "SPT": "Manchester",
    "LIV": "Liverpool", "LVC": "Liverpool", "MRF": "Liverpool", "LPY": "Liverpool",
    "WBQ": "Warrington", "WAC": "Warrington",
    "CTR": "Cheshire", "CRE": "Cheshire", "MAC": "Cheshire", "WML": "Cheshire",
    "RUN": "Cheshire", "WID": "Cheshire", "NWI": "Cheshire", "HTF": "Cheshire",
    "WSF": "Cheshire", "KNF": "Cheshire", "CNG": "Cheshire", "NAN": "Cheshire",
    "ELP": "Cheshire", "PRE": "Preston", "SOT": "Stoke",
}
HUBS = {"MAN", "MCV", "MIA", "SPT", "LIV", "LPY", "WBQ", "CRE", "PRE", "SOT", "CTR"}
SISTERS = [{"MAN", "MCV", "MCO", "DGT", "SFD"}, {"LIV", "LVC", "MRF"}, {"WBQ", "WAC"}]
WALK_MIN = 15

# How many other drivers you compete with at each pickup point (1 = few, lower = crowded).
COMPETITION = {"MAN": 0.6, "MCV": 0.65, "MIA": 0.55, "LIV": 0.6, "MCO": 0.8, "DGT": 0.8,
               "SPT": 0.85, "PRE": 0.85, "CRE": 0.9, "WBQ": 0.9, "LPY": 0.85, "SOT": 0.9,
               "CTR": 0.85, "LVC": 0.75, "MRF": 0.8}

# Relative passenger weight of destination stations (bigger = more people heading there).
BIG = {"LDS": 5, "LIV": 5, "MAN": 5, "MCV": 4, "EUS": 5, "BHM": 5, "YRK": 3, "SHF": 4, "NCL": 3,
       "GLC": 3, "EDB": 3, "PRE": 3, "CRE": 3, "SOT": 3, "HUD": 3, "BPN": 3, "LAN": 2, "WGN": 3,
       "WGW": 2, "BON": 3, "CTR": 3, "SPT": 3, "WBQ": 3, "WAC": 2, "MIA": 4, "LPY": 3, "MKC": 3,
       "NOT": 3, "DBY": 3, "BRI": 3, "CDF": 3, "HUL": 3, "SCA": 2, "BLK": 2, "BBN": 2,
       "OXR": 2, "CAR": 2, "OXN": 2, "RDG": 3, "BTN": 2, "MCO": 3}

# Manchester tram alternatives: (national-rail station reachable by Metrolink) -> tram minutes
# from the city centre. Trams run ~06:00-23:45.
TRAM = {"MIA": 45, "ALT": 30, "NVR": 28, "RCD": 55, "AHN": 25, "ECC": 25, "EDY": 30,
        "OLW": 35, "MLY": 35}
TRAM_ORIGINS = {"MAN", "MCV", "DGT", "SFD", "MCO"}
AIRPORTS = {"MIA", "LPY"}

BASE_LOC = (53.4774, -2.2309)  # Manchester Piccadilly - used when no live location


def load_coords():
    with open(os.path.join(HERE, "stations.json"), encoding="utf-8") as f:
        return {s["crsCode"]: (s["lat"], s["long"], s["stationName"]) for s in json.load(f)}


COORDS = load_coords()


def name_of(crs):
    return COORDS.get(crs, (0, 0, crs))[2]


def haversine(a, b):
    p = math.pi / 180
    h = (math.sin((b[0] - a[0]) * p / 2) ** 2 +
         math.cos(a[0] * p) * math.cos(b[0] * p) * math.sin((b[1] - a[1]) * p / 2) ** 2)
    return 3958.8 * 2 * math.asin(math.sqrt(h))


def road_miles(a, b):
    if a not in COORDS or b not in COORDS:
        return None
    return haversine(COORDS[a][:2], COORDS[b][:2]) * CFG["ROAD_FACTOR"]


def est_fare(miles):
    minutes = 8 + miles * 1.5
    return (CFG["FARE_BASE"] + CFG["FARE_PER_MILE"] * miles + CFG["FARE_PER_MIN"] * minutes) * CFG["SURGE"]


def sisters_of(crs):
    for g in SISTERS:
        if crs in g:
            return g - {crs}
    return set()

# ---------------------------------------------------------------- time helpers

def hhmm(s, now):
    if not s or not re.fullmatch(r"\d\d:\d\d", str(s)):
        return None
    t = now.replace(hour=int(s[:2]), minute=int(s[3:]), second=0, microsecond=0)
    if (t - now).total_seconds() > 12 * 3600:
        t -= timedelta(days=1)
    elif (now - t).total_seconds() > 12 * 3600:
        t += timedelta(days=1)
    return t


def is_cancel(x):
    return bool(x.get("isCancelled")) or str(x.get("etd") or x.get("et") or "").lower() == "cancelled"


def exp_time(sched, est, now):
    """Expected time from scheduled + estimate. Unknown 'Delayed' -> sched + 20 min."""
    s = hhmm(sched, now)
    if s is None:
        return None
    e = hhmm(est, now)
    if e:
        return e
    if str(est or "").lower() == "delayed":
        return s + timedelta(minutes=20)
    return s


def calling_points(svc):
    out = []
    for grp in svc.get("subsequentCallingPoints") or []:
        out += grp.get("callingPoint") or []
    return out


def mins(a, b):
    return (a - b).total_seconds() / 60


def in_shift(now):
    """Shifts start SHIFT_START every day; Fri/Sat/Sun shifts run to 07:00, others to 03:00."""
    if os.environ.get("IGNORE_SHIFT"):
        return True
    start = now.replace(hour=int(CFG["SHIFT_START"]), minute=0, second=0, microsecond=0)
    if now >= start - timedelta(minutes=CFG["PRE_SHIFT_MIN"]):
        return True
    yday = (now - timedelta(days=1)).weekday()
    end_h = CFG["SHIFT_END_WEEKEND"] if yday in WEEKEND_SHIFTS else CFG["SHIFT_END_WEEKDAY"]
    return now < now.replace(hour=int(end_h), minute=0, second=0, microsecond=0)


def crowd_load(t):
    """Rough share of seats filled, by time of day."""
    h, wd = t.hour + t.minute / 60, t.weekday()
    weekend_night = wd in (4, 5) and (h >= 18) or wd in (5, 6) and h < 4
    if wd < 5 and (7 <= h < 9.5 or 16.5 <= h < 19):
        return 0.75, "peak"
    if weekend_night:
        return 0.6, "weekend night"
    if h >= 21.5 or h < 4:
        return 0.35, "late"
    if h >= 19:
        return 0.45, "evening"
    return (0.5 if wd >= 5 else 0.4), ""

# ---------------------------------------------------------------- passenger decision model

def willingness_to_pay(delay, no_alt, overnight, t, dest):
    """What a typical group would pay (GBP) to avoid this delay."""
    if overnight:
        w = 170
    elif no_alt:
        w = 95
    elif delay < CFG["MIN_DELAY"]:
        return 0
    elif delay < 60:
        w = 15 + (delay - 30) / 30 * 20
    elif delay < 120:
        w = 35 + (delay - 60) / 60 * 35
    else:
        w = 85
    h = t.hour + t.minute / 60
    if h >= 21.5 or h < 4:
        w *= 1.35
    elif t.weekday() < 5 and (7 <= h < 9.5 or 16.5 <= h < 19):
        w *= 1.15
    if dest in AIRPORTS:
        w *= 1.5
    return w


def uber_share(wtp, fare, no_alt, overnight):
    """Share of stranded passengers to dest who'd book an Uber."""
    if wtp <= 0:
        return 0.0
    cap = 0.45 if overnight else 0.2 if no_alt else 0.15
    return cap / (1 + math.exp(-(wtp - fare) / (0.2 * fare + 3)))

# ---------------------------------------------------------------- data

def fetch_board(crs):
    key = os.environ.get("RDM_API_KEY")
    if not key:
        raise RuntimeError("RDM_API_KEY secret is missing")
    req = urllib.request.Request(API_URL.format(crs=crs),
                                 headers={"x-apikey": key, "User-Agent": "uber-rail-radar"})
    if time.time() < BACKOFF["until"]:
        raise RuntimeError("backing off (rate limited)")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            BACKOFF["until"] = time.time() + 90
        raise


BACKOFF = {"until": 0}


def text_of(m):
    v = (m.get("Value") or m.get("value") or m.get("xhtmlMessage")) if isinstance(m, dict) else m
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(v or ""))).strip()


def build_index(boards, now):
    """index[station][dest] -> sorted [(dep, arr, label)]; runs[station] -> [(dep, sid, [(crs, arr)])]"""
    index, runs = {}, {}
    for crs, b in boards.items():
        idx, rl = {}, []
        for kind, key in (("train", "trainServices"), ("bus", "busServices")):
            for svc in b.get(key) or []:
                if is_cancel(svc):
                    continue
                dep = exp_time(svc.get("std"), svc.get("etd"), now)
                if dep is None:
                    continue
                sid = svc.get("serviceID") or f"{crs}{svc.get('std')}"
                stops = []
                for cp in calling_points(svc):
                    if is_cancel(cp) or not cp.get("crs"):
                        continue
                    arr = exp_time(cp.get("st"), cp.get("et"), now)
                    if arr is None:
                        continue
                    stops.append((cp["crs"], arr))
                    idx.setdefault(cp["crs"], []).append(
                        (dep, arr, f"{dep:%H:%M} {'replacement bus' if kind == 'bus' else 'train'}"))
                if kind == "train":
                    rl.append((dep, sid, stops))
        for v in idx.values():
            v.sort()
        index[crs], runs[crs] = idx, rl
    return index, runs


def best_alternative(index, runs, at, dest, after, now):
    """Earliest realistic arrival at dest for someone stranded at "at" from time "after".
    Returns (arrival, departure, description) or None."""
    best = None

    def consider(arr, dep, desc):
        nonlocal best
        if best is None or arr < best[0]:
            best = (arr, dep, desc)

    origins = [(at, 0)] + [(s, WALK_MIN) for s in sisters_of(at)]
    for o, walk in origins:
        if o not in index:
            continue
        t0 = after + timedelta(minutes=walk)
        where = "" if o == at else f" from {name_of(o)} (walk)"
        # direct
        for dep, arr, label in index[o].get(dest, []):
            if dep >= t0 - timedelta(minutes=1):
                consider(arr, dep, f"{label}{where}")
        # one change at a station we also watch
        for dep, sid, stops in runs.get(o, []):
            if dep < t0 - timedelta(minutes=1):
                continue
            for x, arr_x in stops:
                if x == dest or x not in index:
                    continue
                lst = index[x].get(dest)
                if not lst:
                    continue
                need = arr_x + timedelta(minutes=5)
                i = bisect_left(lst, (need,))
                for dep2, arr2, _ in lst[i:i + 4]:
                    consider(arr2, dep, f"{dep:%H:%M} train{where}, change at {name_of(x)}")
    # no route to the exact station: train to the nearest reachable station + short local hop
    if best is None:
        for o, walk in origins:
            t0 = after + timedelta(minutes=walk)
            where = "" if o == at else f" from {name_of(o)} (walk)"
            for y, lst in index.get(o, {}).items():
                gap = road_miles(y, dest)
                if gap is None or gap > 12:
                    continue
                for dep, arr, label in lst:
                    if dep >= t0 - timedelta(minutes=1):
                        consider(arr + timedelta(minutes=15 + gap * 2.5), dep,
                                 f"{label}{where} to {name_of(y)} + local taxi/bus")
                        break
    # tram
    if at in TRAM_ORIGINS and dest in TRAM:
        h = after.hour + after.minute / 60
        if 6 <= h < 23.75:
            consider(after + timedelta(minutes=10 + TRAM[dest]), after + timedelta(minutes=10),
                     "Metrolink tram")
    return best

# ---------------------------------------------------------------- driver location (optional)

_LOC = {"t": 0, "state": None}


def _parse_point(m):
    msg = m.get("message", "")
    try:
        d = json.loads(msg)
        if "lat" in d and "lon" in d:
            return {"lat": float(d["lat"]), "lon": float(d["lon"]),
                    "t": float(d.get("tst") or m.get("time") or 0),
                    "vel": float(d["vel"]) if d.get("vel") not in (None, "") else None}
    except (ValueError, TypeError, AttributeError):
        mm = re.match(r"\s*(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)", str(msg))
        if mm:
            return {"lat": float(mm.group(1)), "lon": float(mm.group(2)),
                    "t": float(m.get("time") or 0), "vel": None}
    return None


def driver_state_from_points(points, now_ts):
    """points: oldest->newest. You count as DRIVING until you've been stationary for IDLE_MIN
    minutes - so red lights, junctions and traffic never trigger an alert."""
    if not points:
        return None
    last = points[-1]
    age = (now_ts - last["t"]) / 60
    if age > 120:
        return None
    last_moving = None
    for i, p in enumerate(points):
        v = p["vel"] or 0
        if i > 0:
            q = points[i - 1]
            dt = (p["t"] - q["t"]) / 3600
            if 0 < dt < 0.2:
                v = max(v, haversine((q["lat"], q["lon"]), (p["lat"], p["lon"])) * 1.609 / dt)
        p["_v"] = v
        if v >= CFG["DRIVING_KMH"]:
            last_moving = p["t"]
    still_for = (now_ts - last_moving) / 60 if last_moving else 999
    driving = still_for < CFG["IDLE_MIN"]
    return {"loc": (last["lat"], last["lon"]), "driving": driving, "age": age,
            "speed": last["_v"], "still_for": still_for}


def driver_state():
    topic = os.environ.get("LOC_TOPIC")
    if not topic or os.environ.get("DRY_RUN"):
        return None
    if time.time() - _LOC["t"] < 90:
        return _LOC["state"]
    _LOC["t"] = time.time()
    try:
        with urllib.request.urlopen(f"https://ntfy.sh/{topic}/json?poll=1&since=2h", timeout=10) as r:
            pts = [p for p in (_parse_point(json.loads(l)) for l in r.read().decode().splitlines()
                               if l.strip()) if p]
        pts.sort(key=lambda p: p["t"])
        _LOC["state"] = driver_state_from_points(pts, time.time())
    except Exception:
        pass  # keep the last known state on a network blip
    return _LOC["state"]


def watch_list(loc):
    """Stations to watch: the ones around you + hubs within reach + their walkable neighbours."""
    if loc is None:
        return dict(STATIONS)
    near = []
    for crs, (la, lo, _) in COORDS.items():
        d = drive_minutes(loc, crs)
        if d <= CFG["MAX_DRIVE"] + 5:
            near.append((-BIG.get(crs, 1) - (3 if crs in HUBS else 0), d, crs))
    near.sort()
    out = {c: "near you" for _, _, c in near[:int(CFG["NEAR_STATIONS"])]}
    for h in sorted(HUBS, key=lambda c: drive_minutes(loc, c)):
        if drive_minutes(loc, h) <= 45:
            out.setdefault(h, "hub")
    for c in list(out):
        for s2 in sisters_of(c):
            out.setdefault(s2, "nearby")
    return dict(list(out.items())[:int(CFG["MAX_WATCH"])])


def drive_minutes(frm, crs):
    if crs not in COORDS:
        return 99
    miles = haversine(frm, COORDS[crs][:2]) * CFG["ROAD_FACTOR"]
    town = min(miles, 4.0)                      # first few miles through town
    return 2 + town / CFG["CITY_MPH"] * 60 + max(0.0, miles - 4) / CFG["OPEN_MPH"] * 60

# ---------------------------------------------------------------- core

def find_opportunities(boards, now, driver_loc=None):
    lo = now - timedelta(minutes=CFG["LOOKBACK_MIN"])
    hi = now + timedelta(minutes=CFG["LOOKAHEAD_MIN"])
    index, runs = build_index(boards, now)
    board_end = now + timedelta(minutes=120)
    locs, seen = {}, set()

    for station, board in boards.items():
        notices = [text_of(m) for m in board.get("nrccMessages") or []]
        bus_dests = {cp.get("crs") for s in board.get("busServices") or [] for cp in calling_points(s)}
        for svc in board.get("trainServices") or []:
            cps = calling_points(svc)
            if not cps:
                continue
            whole = is_cancel(svc)
            dep = exp_time(svc.get("std"), svc.get("etd"), now)
            sched = hhmm(svc.get("std"), now)
            delay = mins(dep, sched) if (dep and sched) else 0
            if whole or delay >= CFG["MIN_DELAY"]:
                loc, loc_t, stranded = station, sched, [cp for cp in cps]
                kind = "CANCELLED" if whole else f"+{int(delay)} min late"
            else:
                idx = next((i for i, cp in enumerate(cps) if is_cancel(cp)), None)
                if idx is None:
                    continue
                if idx == 0:
                    loc, loc_t = station, sched
                else:
                    loc, loc_t = cps[idx - 1].get("crs"), hhmm(cps[idx - 1].get("st"), now)
                stranded = [cp for cp in cps[idx:] if is_cancel(cp)]
                kind = f"terminates at {name_of(loc)}" if idx else "CANCELLED"
            if not loc or not loc_t or not (lo <= loc_t <= hi):
                continue

            coaches = svc.get("length") or 4
            try:
                coaches = max(1, min(12, int(coaches)))
            except (TypeError, ValueError):
                coaches = 4
            load, load_lbl = crowd_load(loc_t)
            pax = coaches * 65 * load
            wsum = sum(BIG.get(cp.get("crs"), 1) for cp in cps) or 1
            after = max(now, loc_t)
            sid = svc.get("serviceID") or f"{station}{svc.get('std')}"
            reason = svc.get("cancelReason") or svc.get("delayReason") or ""

            for cp in stranded:
                d = cp.get("crs")
                if not d or d == loc or (sid, loc, d) in seen:
                    continue
                seen.add((sid, loc, d))
                miles = road_miles(loc, d)
                if miles is None or miles > CFG["MAX_MILES"]:
                    continue
                fare = est_fare(miles)
                if fare < CFG["MIN_FARE"]:
                    continue
                planned = hhmm(cp.get("st"), now) or (loc_t + timedelta(minutes=miles * 1.2))
                alt = best_alternative(index, runs, loc, d, after, now) if loc in index else "unknown"
                if alt == "unknown":
                    # stranded at a station we don't watch: be conservative
                    late, no_alt, overnight, window = 60.0, False, False, 40
                    alt_desc = "check live board"
                elif alt:
                    alt_arr, alt_dep, alt_desc = alt
                    late = max(0.0, mins(alt_arr, planned))
                    no_alt = overnight = False
                    window = min(max(mins(alt_dep, now), 15), 50)
                else:
                    no_alt = True
                    late = max(60.0, mins(board_end, planned))
                    overnight = loc_t.hour >= 21 or loc_t.hour < 4
                    alt_desc = "no way there tonight" if overnight else f"no train before {board_end:%H:%M}"
                    window = 60
                wtp = willingness_to_pay(late, no_alt, overnight, loc_t, d)
                share = uber_share(wtp, fare, no_alt, overnight)
                if d in bus_dests and loc == station:
                    share *= 0.6
                if overnight:
                    share *= 0.8  # train companies sometimes arrange taxis for last trains
                riders = pax * BIG.get(d, 1) / wsum * share / 1.6  # groups of ~1.6
                if riders < 0.3:
                    continue
                o = locs.setdefault(loc, {"loc": loc, "dests": {}, "services": {}, "notices": set()})
                e = o["dests"].setdefault(d, {"crs": d, "name": cp.get("locationName") or name_of(d),
                                              "fare": fare, "miles": miles, "riders": 0, "late": 0,
                                              "alt": alt_desc, "window": 0, "no_alt": False,
                                              "overnight": False})
                e["riders"] += riders
                if late >= e["late"]:
                    e["late"], e["alt"] = late, alt_desc
                e["window"] = max(e["window"], window)
                e["no_alt"] |= no_alt
                e["overnight"] |= overnight
                o["services"][sid] = {"time": loc_t, "kind": kind, "reason": reason,
                                      "op": svc.get("operator", ""), "load": load_lbl,
                                      "to": (svc.get("destination") or [{}])[0].get("locationName", "?")}
                if loc == station:
                    o["notices"].update(n for n in notices if n)

    # ---- score each pickup point
    me = driver_loc or BASE_LOC
    out = []
    for loc, o in locs.items():
        comp = COMPETITION.get(loc, 1.0)
        dests = sorted(o["dests"].values(), key=lambda e: -e["riders"] * e["fare"])
        groups = sum(e["riders"] for e in dests) * comp
        value = sum(e["riders"] * e["fare"] for e in dests) * comp
        window = max(e["window"] for e in dests)
        drive = drive_minutes(me, loc)
        o.update(groups=groups, value=value, window=window, drive=drive, dests=dests,
                 live_loc=driver_loc is not None,
                 score=max(1, min(10, round(2 + 2 * math.log2(max(value, 23) / 45)))))
        o["major"] = any(re.search(r"blocked|major disruption|severe|no trains|until the end of the day",
                                   n, re.I) for n in o["notices"])
        if groups < CFG["MIN_GROUPS"] or value < CFG["MIN_VALUE"]:
            o["skip"] = f"too small ({groups:.1f} jobs, £{value:.0f})"
        elif drive > CFG["MAX_DRIVE"] or drive > window - 15:
            o["skip"] = f"too far ({drive:.0f} min drive, demand lasts ~{window:.0f} min)"
        out.append(o)
    return out

# ---------------------------------------------------------------- alerts

def format_alert(o):
    loc = o["loc"]
    where = f"{o['drive']:.0f} min from you" if o["live_loc"] else f"~{o['drive']:.0f} min from Piccadilly"
    title = (f"{'🔥 ' if o['major'] or o['score'] >= 8 else ''}{o['score']}/10 · {name_of(loc)} · "
             f"~{o['groups']:.0f} likely bookings ~£{o['value']:.0f} · {where}")
    lines = []
    for s in sorted(o["services"].values(), key=lambda s: s["time"])[:4]:
        line = f"{s['time']:%H:%M} to {s['to']} {s['kind']}"
        if s["op"]:
            line += f" ({s['op']})"
        if s["reason"]:
            line += f" - {s['reason'][:70]}"
        lines.append(line)
    lines.append("")
    for e in o["dests"][:5]:
        late = "no way there tonight" if e["overnight"] else (
            "no train for 2h+" if e["no_alt"] else f"+{e['late']:.0f} min late via {e['alt']}")
        lines.append(f"→ {e['name']} ~£{e['fare']:.0f} · {late} · ~{e['riders'] * COMPETITION.get(loc, 1):.1f} bookings")
    tags = [s["load"] for s in o["services"].values() if s["load"]]
    lines.append(f"\nDemand lasts ~{o['window']:.0f} min" + (f" · {tags[0]}" if tags else ""))
    for n in list(o["notices"])[:1]:
        lines.append(f"ℹ {n[:150]}")
    return title, "\n".join(lines)


def maps_link(crs):
    la, lo, _ = COORDS.get(crs, (53.4774, -2.2309, ""))
    return f"https://www.google.com/maps/dir/?api=1&destination={la},{lo}"


def push(o, title, body, alert_id):
    prio = 5 if o["score"] >= 8 or o["major"] else 4
    if os.environ.get("DRY_RUN"):
        print(f"\n=== PUSH (priority {prio}) ===\n{title}\n{body}\n")
        return
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    fb = f"https://ntfy.sh/{topic}-feedback"
    payload = {
        "topic": topic, "title": title, "message": body, "priority": prio,
        "tags": ["rotating_light" if prio == 5 else "taxi"], "click": maps_link(o["loc"]),
        "actions": [
            {"action": "view", "label": "Navigate", "url": maps_link(o["loc"])},
            {"action": "http", "label": "👍 Worth it", "url": fb, "method": "POST",
             "body": f"up {alert_id}", "clear": True},
            {"action": "http", "label": "👎 Waste", "url": fb, "method": "POST",
             "body": f"down {alert_id}", "clear": True},
        ],
    }
    ntfy_send(payload)


def ntfy_send(payload, tries=3):
    """Send to ntfy, retrying on network trouble. Raises if every try fails."""
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=15).read()
            return
        except Exception as e:
            last = e
            time.sleep(2 + 4 * i)
    raise RuntimeError(f"ntfy unreachable after {tries} tries: {last}")

# ---------------------------------------------------------------- health checks

def hc_ping(suffix="", msg=""):
    """healthchecks.io: '' = all good, '/fail' = problem (it emails you), '/start' = run began."""
    url = os.environ.get("HEALTHCHECK_URL")
    if not url or os.environ.get("DRY_RUN"):
        return
    try:
        urllib.request.urlopen(urllib.request.Request(url.rstrip("/") + suffix,
                               data=msg[:9000].encode() or None), timeout=10).read()
    except Exception:
        pass


def notify_health(title, body, prio=2):
    """Low-key status message to your phone (priority 2 = quiet, no sound)."""
    topic = os.environ.get("NTFY_TOPIC")
    if os.environ.get("DRY_RUN") or not topic:
        print(f"  [health push p{prio}] {title} | {body}")
        return True
    try:
        ntfy_send({"topic": topic, "title": title, "message": body, "priority": prio,
                   "tags": ["gear"]}, tries=2)
        return True
    except Exception as e:
        print(f"  health push failed: {e}")
        return False


HEALTH_SHORT = {"rail": "Rail data", "rail_empty": "Rail data", "location": "Location",
                "alerts": "Alerts", "script": "Scanning"}
HEALTH_TEXT = {
    "rail": ("Rail data failing", "The radar can't read the live train boards, so it can't see "
             "disruption. Usually a Rail Data Marketplace outage - it retries by itself."),
    "rail_empty": ("Rail data looks empty", "The main hubs are showing no trains at all, which "
                   "isn't normal. The data feed may be broken."),
    "location": ("Location not updating", "OwnTracks hasn't reported for a while, so alerts are "
                 "measured from Piccadilly. Open OwnTracks and tap upload; keep its battery "
                 "setting on Unrestricted."),
    "alerts": ("Alerts not being delivered", "A phone alert couldn't be sent after 3 tries."),
    "script": ("Radar keeps crashing", "The scan has failed several times in a row."),
}


def health_update(state, key, bad, detail, now, driving=False):
    """Tell you ONCE when a check breaks (after it stays broken) and once when it's fixed."""
    h = state.setdefault("health", {}).setdefault(key, {"bad": 0, "told": False})
    title, text = HEALTH_TEXT[key]
    if bad:
        h["bad"] += 1
        h["detail"] = detail[:200]
        need = 1 if key in ("alerts", "location") else CFG["BAD_LOOPS"]
        if h["bad"] >= need and not h["told"] and not driving:
            body = f"{text}\n\nDetail: {detail[:200]}\n{now:%a %H:%M}"
            hc_ping("/fail", f"{title}: {detail}")
            if key == "alerts" or notify_health(f"⚠ Radar: {title}", body, prio=3):
                h["told"] = True
    else:
        if h["told"]:
            notify_health(f"✅ Radar: {HEALTH_SHORT[key]} back to normal",
                          f"Fixed at {now:%H:%M}. Nothing for you to do.")
        h.update(bad=0, told=False, detail="")


def health_problems(state):
    return [f"{k}: {v.get('detail', '')}" for k, v in state.get("health", {}).items() if v.get("told")]


def shift_day(now):
    """The date your current shift started (a 02:00 Saturday scan belongs to Friday's shift)."""
    return (now - timedelta(hours=int(CFG["SHIFT_START"]) - 1)).date().isoformat()


def area_name(loc):
    if not loc:
        return "Piccadilly (no live location)"
    crs = min(COORDS, key=lambda c: haversine(loc, COORDS[c][:2]))
    return f"near {name_of(crs)}"

# ---------------------------------------------------------------- state

STATE_FILE = os.path.join(HERE, "state.json")


def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
        if isinstance(s, dict) and "locs" in s:
            return s
    except (OSError, ValueError):
        pass
    return {"locs": {}, "alerts": [], "feedback": {}, "fb_since": 0}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)


def should_alert(o, state, now):
    prev = state["locs"].get(o["loc"])
    keys = sorted(e["crs"] for e in o["dests"] if e["riders"] >= 1)
    if prev:
        age = (now.timestamp() - prev["ts"]) / 60
        bigger = o["value"] >= 1.5 * prev["value"] or o["score"] >= prev["score"] + 2
        new = set(keys) - set(prev["keys"])
        if age < CFG["REALERT_MIN"] and not bigger and not (new and o["value"] >= 1.2 * prev["value"]):
            return False
    state["locs"][o["loc"]] = {"ts": now.timestamp(), "value": o["value"], "score": o["score"],
                               "keys": keys}
    return True


def poll_feedback(state):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic or os.environ.get("DRY_RUN") or time.time() - state.get("_fb_checked", 0) < 300:
        return
    state["_fb_checked"] = time.time()
    try:
        since = int(state.get("fb_since") or (time.time() - 86400))
        with urllib.request.urlopen(f"https://ntfy.sh/{topic}-feedback/json?poll=1&since={since}",
                                    timeout=10) as r:
            for l in r.read().decode().splitlines():
                m = json.loads(l) if l.strip() else {}
                if m.get("event") == "message":
                    parts = m.get("message", "").split()
                    if len(parts) == 2:
                        state["feedback"][parts[1]] = parts[0]
                    state["fb_since"] = max(state.get("fb_since", 0), int(m.get("time", 0)) + 1)
    except Exception:
        pass

# ---------------------------------------------------------------- main

HOT = set()


def run_once(fetch=fetch_board, now=None, state=None, cache=None, driver=None):
    now = now or datetime.now(UK)
    own_state = state is None
    state = load_state() if own_state else state
    drv = driver if driver is not None else driver_state()
    loc = drv["loc"] if drv else None
    stations = watch_list(loc)
    sig = ",".join(sorted(stations))
    if state.get("_watch_sig") != sig:
        state["_watch_sig"] = sig
        print(f"  watching {len(stations)} stations {area_name(loc)}: " +
              ", ".join(f"{name_of(c)} ({drive_minutes(loc or BASE_LOC, c):.0f}m)" for c in stations))
    boards, errors = {}, []
    for crs, why in stations.items():
        if cache is not None and crs in cache:
            age = time.time() - cache[crs][0]
            every = (CFG["POLL_HOT"] if crs in HOT else CFG["POLL_HUBS"] if crs in HUBS
                     else CFG["POLL_NEAR"] if why in ("near you", "nearby") else CFG["POLL_OTHERS"])
            if age < every - 5:
                boards[crs] = cache[crs][1]
                continue
        try:
            boards[crs] = fetch(crs)
            if cache is not None:
                cache[crs] = (time.time(), boards[crs])
        except Exception as e:
            errors.append(f"{crs}: {e}")
            if cache and crs in cache:
                boards[crs] = cache[crs][1]
        time.sleep(0 if os.environ.get("DRY_RUN") else 0.15)
    if cache is not None:  # forget stations we no longer watch
        for c in [c for c in cache if c not in stations]:
            del cache[c]

    opps = find_opportunities(boards, now, loc)
    HOT.clear()
    for crs, b in boards.items():
        if any(is_cancel(sv) or any(is_cancel(c) for c in calling_points(sv))
               for sv in b.get("trainServices") or []):
            HOT.add(crs)
            HOT.update(sisters_of(crs) & set(stations))

    driving = bool(drv and drv["driving"])
    sent = held = 0
    push_errors = []
    for o in sorted(opps, key=lambda o: -o["value"]):
        if o.get("skip"):
            print(f"  skip {o['loc']}: {o['skip']}")
            continue
        if driving:
            held += 1          # re-checked from wherever you stop
            continue
        if should_alert(o, state, now):
            alert_id = f"{o['loc']}-{int(now.timestamp())}"
            title, body = format_alert(o)
            try:
                push(o, title, body, alert_id)
                sent += 1
                state["alerts"] = (state.get("alerts", []) + [{
                    "id": alert_id, "loc": o["loc"], "score": o["score"],
                    "jobs": round(o["groups"], 1), "value": round(o["value"]),
                    "drive": round(o["drive"])}])[-300:]
            except Exception as e:
                push_errors.append(str(e))
                state["locs"].pop(o["loc"], None)   # try this alert again next loop
    for k in [k for k, v in state["locs"].items() if now.timestamp() - v["ts"] > 6 * 3600]:
        del state["locs"][k]
    poll_feedback(state)

    # ---- health checks
    fail_share = len(errors) / max(1, len(stations))
    health_update(state, "rail", fail_share >= CFG["RAIL_FAIL_SHARE"],
                  f"{len(errors)}/{len(stations)} stations failed - {errors[0] if errors else ''}", now, driving)
    hubs_seen = [c for c in boards if c in HUBS]
    h = now.hour + now.minute / 60
    empty = (len(hubs_seen) >= 2 and 6.5 <= h < 23 and
             all(not boards[c].get("trainServices") for c in hubs_seen))
    health_update(state, "rail_empty", empty, f"{len(hubs_seen)} hubs, all with no trains listed", now, driving)
    if os.environ.get("LOC_TOPIC"):
        stale = drv is None or drv["age"] > CFG["LOC_STALE_MIN"]
        health_update(state, "location", stale,
                      "no location in the last 2 h" if drv is None else f"last update {drv['age']:.0f} min ago",
                      now, driving)
    health_update(state, "alerts", bool(push_errors), "; ".join(push_errors)[:200], now)

    # ---- quiet "radar on" message, once per shift
    if not state.get("_hello") == shift_day(now) and not driving and len(errors) < len(stations):
        loc_txt = (f"location {drv['age']:.0f} min old" if drv else
                   "no live location yet (using Piccadilly)" if os.environ.get("LOC_TOPIC") else "location off")
        if notify_health("🟢 Radar on for your shift",
                         f"Watching {len(stations)} stations {area_name(loc)} · {loc_txt} · "
                         f"rail data {'OK' if not errors else f'{len(errors)} station errors'}.\n"
                         "Silence from now on = nothing worth driving for."):
            state["_hello"] = shift_day(now)
    if own_state:
        save_state(state)
    mode = ("no live location" if not drv else
            f"DRIVING {drv['speed']:.0f} km/h - holding {held}" if driving else
            f"idle {min(drv.get('still_for', 0), 999):.0f} min, location {drv['age']:.0f} min old")
    print(f"{now:%a %H:%M:%S} watched {len(boards)} stations, {len(opps)} disrupted point(s), "
          f"{sent} alert(s) sent [{mode}]" + (f" [{len(errors)} errors]" if errors else ""))
    if errors:
        print("  errors: " + "; ".join(errors[:6]))
    problems = health_problems(state)
    if problems:
        hc_ping("/fail", "\n".join(problems))
    else:
        hc_ping("", f"{len(boards)} stations, {len(opps)} disrupted, {sent} sent, {mode}")
    return opps


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true", help="keep checking until the shift ends")
    a = ap.parse_args()
    if not in_shift(datetime.now(UK)):
        print(f"{datetime.now(UK):%a %H:%M} outside shift hours - not scanning")
        hc_ping("", "outside shift hours")
        return
    if not a.loop:
        run_once()
        return
    cache, state = {}, load_state()
    print("Radar v4 running: follows your location, holds alerts while you drive")
    crashes = 0
    while in_shift(datetime.now(UK)):
        started = time.time()
        try:
            run_once(state=state, cache=cache)
            crashes = 0
            health_update(state, "script", False, "", datetime.now(UK))
        except Exception as e:
            crashes += 1
            print(f"run failed: {e!r}", file=sys.stderr)
            health_update(state, "script", crashes >= 3, repr(e), datetime.now(UK))
        try:
            save_state(state)
        except Exception as e:
            print(f"could not save state: {e}", file=sys.stderr)
        sys.stdout.flush()
        time.sleep(max(5, CFG["POLL_HOT"] - (time.time() - started)))
    print("Shift over - radar stopping")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException as e:   # the whole script died - make sure you hear about it
        hc_ping("/fail", f"Radar crashed: {e!r}")
        notify_health("⚠ Radar crashed", f"{e!r}\nIt will restart with the next scheduled run.", prio=3)
        raise
