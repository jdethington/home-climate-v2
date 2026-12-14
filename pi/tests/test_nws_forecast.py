"""Tests for the cached National Weather Service (NWS) forecast."""
from datetime import datetime, timedelta, timezone

import pytest

import nws_forecast
from nws_forecast import Forecast, ForecastPeriod

TZ = timezone(timedelta(hours=-7))
START = datetime(2026, 12, 14, 13, tzinfo=TZ)


@pytest.fixture(autouse=True)
def _reset_cache():
    nws_forecast._cache["forecast"] = None
    nws_forecast._cache["last_failure_at"] = None
    yield
    nws_forecast._cache["forecast"] = None
    nws_forecast._cache["last_failure_at"] = None


def _forecast(temps=None, rains=None, fetched_at=START):
    temps = temps or [20.0] * 72
    rains = rains or [0.0] * 72
    periods = tuple(
        ForecastPeriod(
            start=START + timedelta(hours=index),
            end=START + timedelta(hours=index + 1),
            temp_c=temp,
            dewpoint_c=5.0,
            rain_chance=rains[index],
        )
        for index, temp in enumerate(temps)
    )
    return Forecast(periods=periods, fetched_at=fetched_at)


def _response(count=72):
    periods = []
    for index in range(count):
        start = START + timedelta(hours=index)
        periods.append({
            "startTime": start.isoformat(),
            "endTime": (start + timedelta(hours=1)).isoformat(),
            "temperature": 68,
            "temperatureUnit": "F",
            "dewpoint": {"unitCode": "wmoUnit:degC", "value": 5.0},
            "probabilityOfPrecipitation": {
                "unitCode": "wmoUnit:percent", "value": 10,
            },
        })
    return {"properties": {"periods": periods}}


def test_parse_forecast_converts_temperature_and_keeps_details():
    forecast = nws_forecast.parse_forecast(
        _response(), START + timedelta(minutes=31)
    )
    assert forecast.periods[0].start == START
    assert forecast.periods[0].temp_c == 20.0
    assert forecast.periods[0].dewpoint_c == 5.0
    assert forecast.periods[0].rain_chance == 10.0
    assert forecast.periods[-1].end >= START + timedelta(hours=48)


def test_parse_forecast_requires_48_hours():
    assert nws_forecast.parse_forecast(_response(count=47), START) is None


def test_cache_refresh_retry_and_stale_rules(monkeypatch):
    good = _forecast()
    answers = [good, None, None, None, None]
    calls = []

    def fake_fetch(fetched_at):
        calls.append(fetched_at)
        return answers.pop(0)

    monkeypatch.setattr(nws_forecast, "fetch_forecast", fake_fetch)
    assert nws_forecast.get_forecast(START) is good
    assert nws_forecast.get_forecast(START + timedelta(minutes=30)) is good
    assert len(calls) == 1

    # Refresh is due after an hour. A failure keeps the good forecast
    # and is not retried for 15 minutes.
    assert nws_forecast.get_forecast(START + timedelta(hours=1)) is good
    assert nws_forecast.get_forecast(
        START + timedelta(hours=1, minutes=10)
    ) is good
    assert len(calls) == 2
    assert nws_forecast.get_forecast(
        START + timedelta(hours=1, minutes=15)
    ) is good
    assert len(calls) == 3

    # Exactly 6 hours old is still usable; older is unavailable.
    assert nws_forecast.get_forecast(START + timedelta(hours=6)) is good
    assert nws_forecast.get_forecast(
        START + timedelta(hours=6, minutes=15)
    ) is None


def test_failed_first_fetch_waits_before_retry(monkeypatch):
    calls = []
    monkeypatch.setattr(
        nws_forecast,
        "fetch_forecast",
        lambda fetched_at: calls.append(fetched_at),
    )
    assert nws_forecast.get_forecast(START) is None
    assert nws_forecast.get_forecast(START + timedelta(minutes=10)) is None
    assert len(calls) == 1


def test_current_temperature_still_works_for_suspect_sensors(monkeypatch):
    temps = [20.0] * 72
    temps[0] = 18.5
    monkeypatch.setattr(
        nws_forecast, "fetch_forecast", lambda fetched_at: _forecast(temps)
    )
    assert nws_forecast.get_forecast_temp_c(START) == 18.5

    