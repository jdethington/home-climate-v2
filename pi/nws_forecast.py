"""National Weather Service (NWS) hourly forecast, cached (#52, #65).

The seasonal recommender needs more than the current temperature:
the overnight low, the next 24 hours, dew point, and rain chance.
One fetch keeps 72 hours of hourly periods, which is enough to
predict the next 24 hours while each predicted hour still checks
its own following day. A forecast must cover at least 48 hours.

Refresh hourly. After a failed fetch, wait 15 minutes before trying
again and keep using the last good forecast for up to 6 hours. An
older forecast is unavailable, so the recommender can fail CLOSED
instead of acting on weather that may no longer be true.
"""

import json
import math
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

FORECAST_URL = "https://api.weather.gov/gridpoints/PSR/169,52/forecast/hourly"
TIMEOUT_SECONDS = 5
REFRESH_AFTER = timedelta(hours=1)
RETRY_AFTER = timedelta(minutes=15)
MAX_AGE = timedelta(hours=6)
REQUIRED_COVERAGE = timedelta(hours=48)
KEEP_COVERAGE = timedelta(hours=72)


@dataclass(frozen=True)
class ForecastPeriod:
    start: datetime
    end: datetime
    temp_c: float
    dewpoint_c: float | None
    rain_chance: float | None


@dataclass(frozen=True)
class Forecast:
    periods: tuple[ForecastPeriod, ...]
    fetched_at: datetime


_cache = {"forecast": None, "last_failure_at": None}

def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _temperature_c(value, unit):
    value = _number(value)
    if value is None:
        return None
    unit = str(unit or "")
    if unit == "F" or unit.endswith("degF"):
        return (value - 32) * 5 / 9
    if unit == "C" or unit.endswith("degC"):
        return value
    return None


def parse_forecast(data, fetched_at):
    """Turn an NWS hourly response into a Forecast, or None."""
    try:
        raw_periods = data["properties"]["periods"]
    except (KeyError, TypeError):
        return None
    if not isinstance(raw_periods, list):
        return None

    periods = []
    for raw in raw_periods:
        if not isinstance(raw, dict):
            continue
        try:
            start = datetime.fromisoformat(raw["startTime"])
            end = datetime.fromisoformat(raw["endTime"])
        except (KeyError, TypeError, ValueError):
            continue
        if start.tzinfo is None or end.tzinfo is None or end <= start:
            continue
        temp_c = _temperature_c(
            raw.get("temperature"), raw.get("temperatureUnit", "F")
        )
        if temp_c is None:
            continue

        dewpoint = raw.get("dewpoint") or {}
        rain = raw.get("probabilityOfPrecipitation") or {}
        rain_chance = _number(rain.get("value"))
        if rain_chance is not None and not 0 <= rain_chance <= 100:
            rain_chance = None
        periods.append(ForecastPeriod(
            start=start,
            end=end,
            temp_c=temp_c,
            dewpoint_c=_temperature_c(
                dewpoint.get("value"), dewpoint.get("unitCode", "degC")
            ),
            rain_chance=rain_chance,
        ))

    periods.sort(key=lambda period: period.start)
    keep_until = fetched_at + KEEP_COVERAGE
    periods = [
        period for period in periods
        if period.end > fetched_at and period.start < keep_until
    ]
    if not periods or periods[-1].end < fetched_at + REQUIRED_COVERAGE:
        return None
    return Forecast(periods=tuple(periods), fetched_at=fetched_at)


def fetch_forecast(fetched_at=None):
    """One NWS call. Return a Forecast, or None on any failure."""
    if fetched_at is None:
        fetched_at = datetime.now(timezone.utc)
    try:
        req = urllib.request.Request(
            FORECAST_URL, headers={"User-Agent": "home-climate-v2"}
        )
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            data = json.load(resp)
    except Exception:
        return None
    return parse_forecast(data, fetched_at)

def _usable(forecast, now):
    return forecast is not None and now - forecast.fetched_at <= MAX_AGE


def get_forecast(now=None):
    """Cached forecast, refreshing and retrying on the rules above."""
    if now is None:
        now = datetime.now(timezone.utc)
    cached = _cache["forecast"]
    if cached is not None and now - cached.fetched_at < REFRESH_AFTER:
        return cached

    last_failure = _cache["last_failure_at"]
    if last_failure is not None and now - last_failure < RETRY_AFTER:
        return cached if _usable(cached, now) else None

    fresh = fetch_forecast(now)
    if fresh is not None:
        _cache["forecast"] = fresh
        _cache["last_failure_at"] = None
        return fresh
    _cache["last_failure_at"] = now
    return cached if _usable(cached, now) else None


def periods_overlapping(forecast, start, end):
    """Forecast periods that overlap the half-open window [start, end)."""
    return [
        period for period in forecast.periods
        if period.start < end and period.end > start
    ]


def temperature_range_c(forecast, start, end):
    """(low, high) forecast temperatures in a window, or None."""
    temps = [
        period.temp_c
        for period in periods_overlapping(forecast, start, end)
    ]
    return (min(temps), max(temps)) if temps else None


def next_24h_range_c(forecast, now):
    return temperature_range_c(forecast, now, now + timedelta(hours=24))


def overnight_low_c(forecast, now):
    """Lowest forecast temperature from 10 PM to 8 AM local time.

    During the day this is the coming night. During the night it is
    only the rest of the current night, because hours already past
    cannot be prepared for.
    """
    local = now.astimezone(forecast.periods[0].start.tzinfo)
    if 8 <= local.hour < 22:
        start = local.replace(hour=22, minute=0, second=0, microsecond=0)
        end = (local + timedelta(days=1)).replace(
            hour=8, minute=0, second=0, microsecond=0
        )
    elif local.hour >= 22:
        start = local
        end = (local + timedelta(days=1)).replace(
            hour=8, minute=0, second=0, microsecond=0
        )
    else:
        start = local
        end = local.replace(hour=8, minute=0, second=0, microsecond=0)
    result = temperature_range_c(forecast, start, end)
    return result[0] if result is not None else None


def current_period(forecast, now):
    for period in forecast.periods:
        if period.start <= now < period.end:
            return period
    return None


def rain_chance_percent(forecast, now):
    """Highest rain chance in the current or next forecast hour."""
    for index, period in enumerate(forecast.periods):
        if period.start <= now < period.end:
            selected = forecast.periods[index:index + 2]
            if len(selected) < 2:
                return None
            chances = [item.rain_chance for item in selected]
            return None if None in chances else max(chances)
    return None


def get_forecast_temp_c(now=None):
    """Current forecast temperature for suspect-sensor arbitration."""
    if now is None:
        now = datetime.now(timezone.utc)
    forecast = get_forecast(now)
    if forecast is None:
        return None
    period = current_period(forecast, now)
    return period.temp_c if period is not None else None
