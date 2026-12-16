# Uber Rail Radar

This sends a phone alert only when train disruption is likely to create a **£30+ Uber job**:
- a long trip
- a long wait for the next train
- a real crowd of stranded passengers

## How it scans (non-stop, adaptive)
- **Disrupted stations, plus their neighbours:** every **30 s**
- **Big hubs** (Piccadilly, Victoria, Airport, Stockport, Lime Street, South Parkway, Warrington BQ, Crewe, Preston, Stoke, Chester): every **60 s**
- **Small stations:** every **3 min**

This keeps it near-instant where it matters without hammering the free API.

## Distance rule (slides with the wait)
| Wait for next train | Longest trip that counts |
|---|---|
| under 60 min | 50 miles (people tend to just wait) |
| 60–120 min | slides from 50 to 150 miles |
| 2 h+ / no train in sight | 150 miles |
| last train gone (after 21:00) | 220 miles (Uber, hotel or nothing) |

## 1. Accounts you need (all free)
1. **raildata.org.uk:** subscribe to "Live Departure Board" and copy the Consumer key.
2. **ntfy app** on your phone: subscribe to a long random topic, e.g. `hamza-radar-8k2x91qz`.
3. Optional, **healthchecks.io:** create a check with a period of 5 min and copy its ping URL. If the radar ever stops, you get an email.

## 2. Pick where it runs 24/7

### Option A: Oracle Cloud Always Free VM (best, runs forever)
1. Sign up at oracle.com/cloud/free. A card is needed for identity checks only. Stay on "Always Free" resources.
2. Create an instance with **Ubuntu** and shape **VM.Standard.E2.1.Micro** (Always Free).
3. SSH in, then run:
   ```
   sudo apt-get update && sudo apt-get install -y git unzip
   # upload the zip (or git clone your repo), then:
   unzip uber-rail-radar.zip && cd uber-radar && bash install.sh
   ```
4. Done. It restarts itself after crashes and reboots. To watch the log: `journalctl -u uber-radar -f`

### Option B: an old Android phone (no card, no cloud)
1. Install **Termux** from F-Droid, not the Play Store.
2. In Termux:
   ```
   pkg install python unzip termux-api
   termux-wake-lock
   unzip /sdcard/Download/uber-rail-radar.zip && cd uber-radar
   export RDM_API_KEY=xxxx NTFY_TOPIC=xxxx
   python monitor.py --loop
   ```
3. Keep it plugged in on Wi-Fi. In Android settings, turn off battery optimisation for Termux.

### Option C: Raspberry Pi or old laptop at home
Run `bash install.sh` exactly as in Option A.

## Tuning (edit `/etc/uber-radar.env`, then `sudo systemctl restart uber-radar`)
| Setting | Default | Meaning |
|---|---|---|
| MIN_FARE | 30 | Minimum estimated fare (£) |
| MIN_GAP | 40 | Minimum wait (minutes) before the next usable train |
| MAX_MILES_SHORT / LONG / NIGHT | 50 / 150 / 220 | The sliding distance rule above |
| SURGE | 1.0 | Raise this (e.g. 1.3) if disruption usually brings surge pricing |
| FARE_BASE / FARE_PER_MILE / FARE_PER_MIN | 2.5 / 1.25 / 0.20 | Set these to match your real UberX earnings |
| POLL_HOT / POLL_HUBS / POLL_OTHERS | 30 / 60 / 180 | Scan speeds in seconds |
