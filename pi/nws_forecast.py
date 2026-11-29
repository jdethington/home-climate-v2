"""NWS hourly forecast temperature, cached (issues #52, #65).

Returns the current hour's forecast temperature in Celsius for the
Gilbert gridpoint. Cached for an hour so callers can ask on every
reading without hammering the API. Returns None on any failure, and
on failure returns the last cached value (even if stale) rather than
nothing — a two-hour-old forecast is still useful for arbitration.
"""

import json
import time
import urllib.request

FORECAST_URL = "https://api.weather.gov/gridpoints/PSR/169,52/forecast/hourly"
CACHE_SECONDS = 3600
TIMEOUT_SECONDS = 5

_cache = {"temp_c": None, "fetched_at": 0.0}

def fetch_forecast_temp_c():
    """One NWS call. Returns the current forecast temp in C, or None."""
    try:
        req = urllib.request.Request(
            FORECAST_URL, headers={"User-Agent": "home-climate-v2"}
        )
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            data = json.load(resp)
        period = data["properties"]["periods"][0]
        temp = period["temperature"]
        if period.get("temperatureUnit", "F") == "F":
            temp = (temp - 32) * 5 / 9
        return float(temp)
    except Exception:
        return None

def get_forecast_temp_c(now=None):
    """Cached forecast temp in C. Fetches if the cache is older than an hour."""
    if now is None:
        now = time.monotonic()
    if _cache["temp_c"] is not None and now - _cache["fetched_at"] < CACHE_SECONDS:
        return _cache["temp_c"]
    temp = fetch_forecast_temp_c()
    if temp is not None:
        _cache["temp_c"] = temp
        _cache["fetched_at"] = now
    return _cache["temp_c"]
