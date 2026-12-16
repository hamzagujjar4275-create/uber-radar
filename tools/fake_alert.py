"""Sends ONE realistic test alert to your phone, using a made-up Manchester Piccadilly disruption."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import monitor as m
from datetime import datetime, timedelta

now = datetime.now(m.UK).replace(second=0, microsecond=0)
t = lambda mins: (now + timedelta(minutes=mins)).strftime("%H:%M")
def cp(crs, n, mins): return {"crs": crs, "locationName": n, "st": t(mins), "et": "Cancelled", "isCancelled": True}
def svc(sid, dep):
    return {"serviceID": sid, "std": t(dep), "etd": "Cancelled", "isCancelled": True, "length": 5,
            "operator": "TransPennine Express", "cancelReason": "a fault with the signalling system",
            "destination": [{"locationName": "Leeds"}],
            "subsequentCallingPoints": [{"callingPoint": [cp("HUD", "Huddersfield", dep + 35), cp("LDS", "Leeds", dep + 65)]}]}
boards = {"MAN": {"trainServices": [svc("T1", 10), svc("T2", 40)],
                  "nrccMessages": [{"Value": "Lines are blocked between Manchester and Leeds. Disruption expected until 19:00."}]}}
o = max(m.find_opportunities(boards, now, None), key=lambda o: o["value"])
title, body = m.format_alert(o)
m.push(o, "TEST · " + title, "⚠ TEST ALERT - not a real disruption\n\n" + body, "test-" + now.strftime("%H%M"))
print("sent:", title)
