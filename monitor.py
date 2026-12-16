"""
Uber Rail Radar - finds HIGH-VALUE Uber jobs created by train disruption.

Instead of "a station has cancellations", it asks for every cancelled or badly
delayed train:
  1. Where are the stranded passengers actually going?   (calling points)
  2. Is that far enough to be a £30-£40+ job?              (distance -> fare estimate)
  3. Is there another train soon that gets them there?     (same station + nearby sister stations)
  4. Is it peak / late night / a major incident?           (bigger crowds, last trains)
Only if the answer is "long trip, long wait" do you get a phone push.

Partial cancellations are handled too: if a Manchester -> Liverpool train is
terminated at Warrington, the alert says "Warrington Bank Quay", because that
is where people get thrown off.

Run once:  python monitor.py        Run forever (recommended):  python monitor.py --loop

Environment variables
  RDM_API_KEY      Consumer key for "Live Departure Board" on raildata.org.uk   (required)
  NTFY_TOPIC       your private ntfy.sh topic name -> instant phone push          (recommended)
  GMAIL_USER / GMAIL_APP_PASS / ALERT_TO   optional email copy of each alert
Tuning (all optional)
  MIN_FARE=30          only alert for jobs estimated at or above this (GBP)
  MIN_GAP=40           minutes until next usable train must be at least this
  MAX_MILES_SHORT=50   furthest trip counted when the wait is under an hour (people just wait)
  MAX_MILES_LONG=150   furthest trip counted when the wait is 2h+ / no train in sight
  MAX_MILES_NIGHT=220  furthest trip counted when the last train has gone late at night
  LOOKAHEAD_MIN=60     look at trains due to leave in the next N minutes
  LOOKBACK_MIN=25      ...and ones that were due up to N minutes ago
  BIG_DELAY=60         a train this many minutes late counts as "effectively cancelled"
  SURGE=1.0            multiply fare estimates (disruption often triggers surge)
  FARE_BASE=2.5  FARE_PER_MILE=1.25  FARE_PER_MIN=0.20   your local UberX rates
  HEALTHCHECK_URL      optional healthchecks.io ping URL - warns you if the radar stops
  DRY_RUN=1            print alerts instead of sending
"""

import argparse
import json
import math
import os
import re
import smtplib
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
UK = ZoneInfo("Europe/London")

# ---------------------------------------------------------------- stations
# CRS code -> area label. Add/remove lines freely.
STATIONS = {
    # Manchester
    "MAN": "Manchester", "MCV": "Manchester", "MCO": "Manchester", "DGT": "Manchester",
    "SFD": "Manchester", "MIA": "Manchester", "SPT": "Manchester",
    # Liverpool
    "LIV": "Liverpool", "LVC": "Liverpool", "MRF": "Liverpool", "LPY": "Liverpool",
    # Warrington
    "WBQ": "Warrington", "WAC": "Warrington",
    # Cheshire
    "CTR": "Cheshire", "CRE": "Cheshire", "MAC": "Cheshire", "WML": "Cheshire",
    "RUN": "Cheshire", "WID": "Cheshire", "NWI": "Cheshire", "HTF": "Cheshire",
    "WSF": "Cheshire", "KNF": "Cheshire", "CNG": "Cheshire", "NAN": "Cheshire",
    "ELP": "Cheshire",
    # Others
    "PRE": "Preston", "SOT": "Stoke",
}

# Stations close enough that a stranded passenger could walk / hop across.
# An alternative train from a sister station counts, with a time penalty.
SISTERS = [
    {"MAN", "MCV", "MCO", "DGT", "SFD"},
    {"LIV", "LVC", "MRF"},
    {"WBQ", "WAC"},
]
SISTER_PENALTY_MIN = 15

MAJOR_WORDS = re.compile(
    r"major disruption|line(s)? (is |are )?blocked|all lines|severe|no trains|"
    r"lines? closed|disruption is expected until the end of the day|do not travel",
    re.I,
)

API_URL = os.environ.get(
    "RDM_URL",
    "https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS/api/20220120/"
    "GetDepBoardWithDetails/{crs}?numRows=150&timeWindow=120",
)


def env_f(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


CFG = {k: env_f(k, v) for k, v in {
    "MIN_FARE": 30, "MIN_GAP": 40, "MAX_MILES_SHORT": 50, "MAX_MILES_LONG": 150,
    "MAX_MILES_NIGHT": 220, "POLL_HUBS": 60, "POLL_OTHERS": 180, "POLL_HOT": 30, "LOOKAHEAD_MIN": 60,
    "LOOKBACK_MIN": 25, "BIG_DELAY": 60, "SURGE": 1.0, "FARE_BASE": 2.5,
    "FARE_PER_MILE": 1.25, "FARE_PER_MIN": 0.20, "ROAD_FACTOR": 1.3,
    "REALERT_MIN": 45,
}.items()}

# ---------------------------------------------------------------- helpers

def load_coords():
    with open(os.path.join(HERE, "stations.json"), encoding="utf-8") as f:
        return {s["crsCode"]: (s["lat"], s["long"], s["stationName"]) for s in json.load(f)}


COORDS = load_coords()


def name_of(crs, fallback=None):
    return COORDS.get(crs, (0, 0, fallback or crs))[2]


def road_miles(a, b):
    if a not in COORDS or b not in COORDS:
        return None
    la1, lo1, _ = COORDS[a]
    la2, lo2, _ = COORDS[b]
    p = math.pi / 180
    h = (math.sin((la2 - la1) * p / 2) ** 2 +
         math.cos(la1 * p) * math.cos(la2 * p) * math.sin((lo2 - lo1) * p / 2) ** 2)
    return 3958.8 * 2 * math.asin(math.sqrt(h)) * CFG["ROAD_FACTOR"]


def est_fare(miles):
    minutes = 8 + miles * 1.5  # ~40 mph average plus getting out of town
    fare = CFG["FARE_BASE"] + CFG["FARE_PER_MILE"] * miles + CFG["FARE_PER_MIN"] * minutes
    return fare * CFG["SURGE"], minutes


def hhmm(s, now):
    """'18:42' -> datetime nearest to now (handles midnight)."""
    if not s or not re.fullmatch(r"\d\d:\d\d", s):
        return None
    t = now.replace(hour=int(s[:2]), minute=int(s[3:]), second=0, microsecond=0)
    if (t - now).total_seconds() > 12 * 3600:
        t -= timedelta(days=1)
    elif (now - t).total_seconds() > 12 * 3600:
        t += timedelta(days=1)
    return t


def is_cancel(x):
    return bool(x.get("isCancelled")) or str(x.get("etd") or x.get("et") or "").lower() == "cancelled"


def expected(sched, est, now):
    """Expected time and delay minutes. Unknown 'Delayed' -> (None, None)."""
    s = hhmm(sched, now)
    e = hhmm(est, now) if est else None
    if e:
        return e, max(0, (e - s).total_seconds() / 60) if s else 0
    if str(est).lower() in ("on time", "") or est is None:
        return s, 0
    return None, None  # "Delayed" / "No report"


def calling_points(svc):
    out = []
    for grp in svc.get("subsequentCallingPoints") or []:
        out += grp.get("callingPoint") or []
    return out


def sisters_of(crs):
    for g in SISTERS:
        if crs in g:
            return g - {crs}
    return set()


def text_of(m):
    v = m.get("Value") or m.get("value") or m.get("xhtmlMessage") if isinstance(m, dict) else m
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(v or ""))).strip()


def multiplier(t):
    """Crowd / value multiplier for the time of day."""
    h = t.hour + t.minute / 60
    wd = t.weekday() < 5
    if wd and (7 <= h < 9.5 or 16.5 <= h < 19):
        return 1.5, "peak"
    if h >= 21.5 or h < 1:
        return 1.6, "late - last trains"
    if t.weekday() >= 4 and (h >= 19 or h < 2):
        return 1.3, "weekend night"
    return 1.0, ""

# ---------------------------------------------------------------- data

def fetch_board(crs):
    key = os.environ.get("RDM_API_KEY")
    if not key:
        raise SystemExit("RDM_API_KEY is not set")
    req = urllib.request.Request(API_URL.format(crs=crs),
                                 headers={"x-apikey": key, "User-Agent": "uber-rail-radar"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.load(r)


def next_running(boards, at_crs, dest, after, now):
    """First running train from at_crs (or a sister) that still calls at dest, leaving >= after."""
    best = None
    for crs, penalty in [(at_crs, 0)] + [(s, SISTER_PENALTY_MIN) for s in sisters_of(at_crs)]:
        b = boards.get(crs)
        if not b:
            continue
        for svc in b.get("trainServices") or []:
            if is_cancel(svc):
                continue
            dep, delay = expected(svc.get("std"), svc.get("etd"), now)
            if dep is None or delay is None or delay >= CFG["BIG_DELAY"]:
                continue
            if dep < after - timedelta(minutes=2):
                continue
            for cp in calling_points(svc):
                if cp.get("crs") == dest and not is_cancel(cp):
                    eff = dep + timedelta(minutes=penalty)
                    if best is None or eff < best[0]:
                        best = (eff, dep, crs, svc.get("operator", ""))
                    break
    return best


def max_miles_for(gap, no_train, t):
    """How far people will realistically Uber, given how long they'd otherwise wait."""
    if gap is None:
        return CFG["MAX_MILES_SHORT"]
    late = t.hour >= 21 or t.hour < 3
    if no_train and late:
        return CFG["MAX_MILES_NIGHT"]          # last train gone: it's Uber, hotel or nothing
    if gap >= 120 or no_train:
        return CFG["MAX_MILES_LONG"]
    if gap <= 60:
        return CFG["MAX_MILES_SHORT"]
    f = (gap - 60) / 60                          # 60-120 min: slide between the two
    return CFG["MAX_MILES_SHORT"] + f * (CFG["MAX_MILES_LONG"] - CFG["MAX_MILES_SHORT"])


def find_opportunities(boards, now):
    """Returns {location_crs: {...}} of qualifying opportunities."""
    lo = now - timedelta(minutes=CFG["LOOKBACK_MIN"])
    hi = now + timedelta(minutes=CFG["LOOKAHEAD_MIN"])
    opps = {}

    for station, board in boards.items():
        notices = [text_of(m) for m in board.get("nrccMessages") or []]
        bus_dests = {cp.get("crs") for svc in board.get("busServices") or []
                     for cp in calling_points(svc)}
        for svc in board.get("trainServices") or []:
            cps = calling_points(svc)
            if not cps:
                continue
            whole = is_cancel(svc)
            dep, delay = expected(svc.get("std"), svc.get("etd"), now)
            big_delay = not whole and delay is not None and delay >= CFG["BIG_DELAY"]

            if whole or big_delay:
                loc, loc_time, stranded = station, hhmm(svc.get("std"), now), cps
                kind = "CANCELLED" if whole else f"+{int(delay)} min LATE"
            else:
                # partial cancellation: find first cancelled calling point
                idx = next((i for i, cp in enumerate(cps) if is_cancel(cp)), None)
                if idx is None:
                    continue
                if idx == 0:
                    loc, loc_time = station, hhmm(svc.get("std"), now)
                else:
                    prev = cps[idx - 1]
                    loc, loc_time = prev.get("crs"), hhmm(prev.get("st"), now)
                stranded = [cp for cp in cps[idx:] if is_cancel(cp)]
                kind = f"TERMINATES at {name_of(loc)}" if idx else "CANCELLED"
            if not loc or not loc_time or not (lo <= loc_time <= hi):
                continue

            reason = svc.get("cancelReason") or svc.get("delayReason") or ""
            after = max(now, loc_time)
            board_end = now + timedelta(minutes=120)  # boards are requested 2 h ahead
            mult, mult_label = multiplier(loc_time)
            hits = []
            for cp in stranded:
                d = cp.get("crs")
                if not d or d == loc:
                    continue
                miles = road_miles(loc, d)
                if miles is None:
                    continue
                fare, mins = est_fare(miles)
                if fare < CFG["MIN_FARE"]:
                    continue
                no_train = False
                if loc in boards:
                    alt = next_running(boards, loc, d, after, now)
                    if alt:
                        gap = (alt[0] - after).total_seconds() / 60
                        alt_txt = f"next train {alt[1]:%H:%M}" + (
                            f" from {name_of(alt[2])}" if alt[2] != loc else "")
                    else:
                        no_train = True
                        gap = max(CFG["MIN_GAP"], (board_end - after).total_seconds() / 60)
                        alt_txt = ("LAST TRAIN GONE" if loc_time.hour >= 21 or loc_time.hour < 3
                                   else f"no train before {board_end:%H:%M}")
                else:
                    gap, alt_txt = None, "next train unknown"
                if gap is not None and gap < CFG["MIN_GAP"]:
                    continue
                if gap is None and fare < CFG["MIN_FARE"] * 1.3:
                    continue  # only alert unknown-gap cases if clearly valuable
                if miles > max_miles_for(gap, no_train, loc_time):
                    continue
                bus = d in bus_dests
                score = (fare * mult * (0.6 if bus else 1.0) *
                         (1 + min((gap or 60), 120) / 120) * (1.3 if no_train else 1.0))
                hits.append({
                    "dest": d, "name": cp.get("locationName") or name_of(d),
                    "fare": fare, "miles": miles, "drive_min": mins,
                    "gap": gap, "alt": alt_txt, "bus": bus, "score": score,
                    "no_train": no_train,
                })
            if not hits:
                continue
            hits.sort(key=lambda h: -h["fare"])
            o = opps.setdefault(loc, {"loc": loc, "services": [], "notices": set(),
                                      "score": 0, "major": False})
            sid = svc.get("serviceID") or f"{svc.get('std')}-{svc.get('operator')}"
            if any(s["id"] == sid for s in o["services"]):
                continue
            o["services"].append({
                "id": sid, "time": loc_time, "kind": kind, "reason": reason,
                "operator": svc.get("operator", ""),
                "to": (svc.get("destination") or [{}])[0].get("locationName", "?"),
                "hits": hits, "mult": mult_label,
            })
            o["score"] += sum(h["score"] for h in hits)
            if loc == station:
                o["notices"].update(n for n in notices if n)
        # flag major incidents
    for loc, o in opps.items():
        if any(MAJOR_WORDS.search(n) for n in o["notices"]) or len(o["services"]) >= 3:
            o["major"] = True
            o["score"] *= 1.5
    return opps

# ---------------------------------------------------------------- alerts

def format_alert(o):
    loc = o["loc"]
    best = max(h["fare"] for s in o["services"] for h in s["hits"])
    n = len(o["services"])
    title = (f"{'🔥 MAJOR - ' if o['major'] else ''}Up to ~£{best:.0f} | {name_of(loc)}"
             f" | {n} train{'s' if n > 1 else ''} hit")
    lines = []
    for s in sorted(o["services"], key=lambda s: s["time"]):
        head = f"{s['time']:%H:%M} to {s['to']} {s['kind']}"
        if s["operator"]:
            head += f" ({s['operator']})"
        lines.append(head)
        if s["reason"]:
            lines.append(f"  why: {s['reason'][:90]}")
        for h in s["hits"][:5]:
            gap = ("2h+ wait" if h["no_train"] else
                   f"{h['gap']:.0f} min wait" if h["gap"] is not None else "wait unknown")
            extra = " · replacement bus" if h["bus"] else ""
            lines.append(f"  → {h['name']} ~£{h['fare']:.0f} ({h['miles']:.0f} mi) · {gap}, "
                         f"{h['alt']}{extra}")
        if s["mult"]:
            lines.append(f"  ⏰ {s['mult']}")
    for nt in list(o["notices"])[:2]:
        lines.append(f"ℹ {nt[:160]}")
    return title, "\n".join(lines)


def maps_link(crs):
    if crs in COORDS:
        la, lo, _ = COORDS[crs]
        return f"https://www.google.com/maps/dir/?api=1&destination={la},{lo}"
    return "https://www.nationalrail.co.uk/"


def push(o, title, body):
    if os.environ.get("DRY_RUN"):
        print(f"\n=== PUSH (priority {5 if o['major'] or o['score'] > 150 else 4}) ===\n{title}\n{body}\n")
        return
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        payload = {
            "topic": topic, "title": title, "message": body,
            "priority": 5 if o["major"] or o["score"] > 150 else 4,
            "tags": ["rotating_light" if o["major"] else "taxi"],
            "click": maps_link(o["loc"]),
            "actions": [
                {"action": "view", "label": "Navigate", "url": maps_link(o["loc"])},
                {"action": "view", "label": "Live board",
                 "url": f"https://www.nationalrail.co.uk/live-trains/departures/{o['loc']}/"},
            ],
        }
        req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15).read()
    if os.environ.get("GMAIL_USER") and os.environ.get("GMAIL_APP_PASS"):
        msg = MIMEText(body + f"\n\nNavigate: {maps_link(o['loc'])}", "plain", "utf-8")
        msg["Subject"] = title
        msg["From"] = os.environ["GMAIL_USER"]
        msg["To"] = os.environ.get("ALERT_TO", os.environ["GMAIL_USER"])
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as s:
            s.login(os.environ["GMAIL_USER"], os.environ["GMAIL_APP_PASS"])
            s.send_message(msg)

# ---------------------------------------------------------------- state

STATE_FILE = os.path.join(HERE, "state.json")


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)


def should_alert(o, state, now):
    """Alert if something new appeared, it got upgraded to major, or it's been a while."""
    keys = sorted(f"{s['id']}>{h['dest']}" for s in o["services"] for h in s["hits"])
    prev = state.get(o["loc"])
    if prev:
        new = set(keys) - set(prev["keys"])
        upgraded = o["major"] and not prev.get("major")
        age = (now.timestamp() - prev["ts"]) / 60
        if not new and not upgraded and age < CFG["REALERT_MIN"]:
            return False
        if not new and not upgraded:
            keys = sorted(set(keys) | set(prev["keys"]))
    state[o["loc"]] = {"keys": keys, "ts": now.timestamp(), "major": o["major"]}
    return True

# ---------------------------------------------------------------- main

# Big stations with long-distance trains are checked most often.
HUBS = {"MAN", "MCV", "MIA", "SPT", "LIV", "LPY", "WBQ", "CRE", "PRE", "SOT", "CTR"}
HOT = set()   # stations with live disruption - checked every POLL_HOT seconds


def run_once(fetch=fetch_board, now=None, state=None, cache=None):
    now = now or datetime.now(UK)
    own_state = state is None
    state = load_state() if own_state else state
    boards, errors = {}, []
    stale = cache is None
    for crs in STATIONS:
        if not stale:
            age = time.time() - cache.get(crs, (0, None))[0]
            every = (CFG["POLL_HOT"] if crs in HOT else
                     CFG["POLL_HUBS"] if crs in HUBS else CFG["POLL_OTHERS"])
            if age < every - 5 and cache[crs][1] is not None:
                boards[crs] = cache[crs][1]
                continue
        try:
            boards[crs] = fetch(crs)
            if cache is not None:
                cache[crs] = (time.time(), boards[crs])
        except Exception as e:  # keep going if one station fails
            errors.append(f"{crs}: {e}")
            if cache and crs in cache:
                boards[crs] = cache[crs][1]
        time.sleep(0 if os.environ.get("DRY_RUN") else 0.15)

    opps = find_opportunities(boards, now)
    # anything with a cancellation becomes "hot" (plus its sister stations)
    HOT.clear()
    for crs, b in boards.items():
        if any(is_cancel(sv) or any(is_cancel(c) for c in calling_points(sv))
               for sv in b.get("trainServices") or []):
            HOT.add(crs)
            HOT.update(sisters_of(crs))
    sent = 0
    for o in sorted(opps.values(), key=lambda o: -o["score"]):
        if should_alert(o, state, now):
            title, body = format_alert(o)
            try:
                push(o, title, body)
                sent += 1
            except Exception as e:
                errors.append(f"push failed: {e}")
    # forget old entries
    for k in [k for k, v in state.items() if now.timestamp() - v["ts"] > 6 * 3600]:
        del state[k]
    if own_state:
        save_state(state)
    print(f"{now:%a %H:%M:%S} checked {len(boards)}/{len(STATIONS)} stations, "
          f"{len(opps)} opportunity location(s), {sent} alert(s) sent")
    if errors:
        print("  errors: " + "; ".join(errors[:8]))
    hc = os.environ.get("HEALTHCHECK_URL")
    if hc and not os.environ.get("DRY_RUN") and len(errors) < len(STATIONS):
        try:
            urllib.request.urlopen(hc, timeout=10).read()
        except Exception:
            pass
    return opps


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true",
                    help="run forever with adaptive polling (hot 30s / hubs 60s / others 180s)")
    a = ap.parse_args()
    if not a.loop:
        run_once()
        return
    cache, state = {}, load_state()
    print(f"Radar running: {len(STATIONS)} stations, hubs every {CFG['POLL_HUBS']:.0f}s, "
          f"others every {CFG['POLL_OTHERS']:.0f}s, disrupted every {CFG['POLL_HOT']:.0f}s")
    while True:
        started = time.time()
        try:
            run_once(state=state, cache=cache)
            save_state(state)
        except Exception as e:
            print(f"run failed: {e}", file=sys.stderr)
        sys.stdout.flush()
        time.sleep(max(5, CFG["POLL_HOT"] - (time.time() - started)))


if __name__ == "__main__":
    main()
