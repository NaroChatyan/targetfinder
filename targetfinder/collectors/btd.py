"""arkadiyt/bounty-targets-data mirror (hourly scopes for H1 / Bugcrowd / Intigriti / YesWeHack)."""
import time, threading
from .. import http
BASE = "https://raw.githubusercontent.com/arkadiyt/bounty-targets-data/main/data/"
_cache = {}
_lock = threading.Lock()
TTL = 1800   # seconds; sync.run also clears the cache at the start of every run

def clear():
    with _lock:
        _cache.clear()

def load(name):
    with _lock:
        hit = _cache.get(name)
        if hit is not None and time.monotonic() - hit[0] <= TTL:
            return hit[1]
    data = http.get_json(BASE + name + "_data.json")
    with _lock:
        _cache[name] = (time.monotonic(), data)
    return data
