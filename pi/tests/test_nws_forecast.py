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


def test_next_24h_range_excludes_the_following_hour():
    temps = [20.0] * 72
    temps[0] = 10.0
    temps[23] = 30.0
    temps[24] = 40.0
    assert nws_forecast.next_24h_range_c(_forecast(temps), START) == (10.0, 30.0)


def test_overnight_low_uses_coming_night_during_the_day():
    temps = [20.0] * 72
    temps[18] = 2.0   # 7-8 AM
    temps[19] = 0.0   # after the overnight window
    assert nws_forecast.overnight_low_c(_forecast(temps), START) == 2.0


def test_overnight_low_uses_only_the_rest_of_the_night():
    temps = [20.0] * 72
    temps[11] = 0.0   # midnight, already past at 2:30 AM
    temps[18] = 4.0   # 7-8 AM
    now = datetime(2026, 12, 15, 2, 30, tzinfo=TZ)
    assert nws_forecast.overnight_low_c(_forecast(temps), now) == 4.0


def test_rain_chance_uses_current_and_next_hour():
    rains = [0.0] * 72
    rains[0] = 20.0
    rains[1] = 60.0
    rains[2] = 90.0
    forecast = _forecast(rains=rains)
    assert nws_forecast.rain_chance_percent(forecast, START) == 60.0


def test_rain_chance_is_unavailable_when_a_value_is_missing():
    rains = [0.0] * 72
    rains[1] = None
    assert nws_forecast.rain_chance_percent(
        _forecast(rains=rains), START
    ) is None


