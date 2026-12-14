from dataclasses import replace
from datetime import datetime, timedelta, timezone

from nws_forecast import Forecast, ForecastPeriod
from seasonal import (
    SeasonalSettings,
    ThermostatStatus,
    choose_season,
    fahrenheit_c,
)

START = datetime(2026, 12, 14, 13, 0, tzinfo=timezone(timedelta(hours=-7)))


def _forecast(low_f=45, high_f=65):
    temps = [fahrenheit_c(60)] * 72
    temps[0] = fahrenheit_c(low_f)
    temps[1] = fahrenheit_c(high_f)
    periods = tuple(
        ForecastPeriod(
            start=START + timedelta(hours=index),
            end=START + timedelta(hours=index + 1),
            temp_c=temp,
            dewpoint_c=fahrenheit_c(40),
            rain_chance=0.0,
        )
        for index, temp in enumerate(temps)
    )
    return Forecast(periods=periods, fetched_at=START)


def _thermostat(name, mode, age_minutes=0):
    return ThermostatStatus(
        name=name,
        mode=mode,
        updated_at=START - timedelta(minutes=age_minutes),
    )


def test_manual_season_wins_without_a_forecast():
    settings = SeasonalSettings(season="winter")
    choice = choose_season(settings, None, START)
    assert choice.season == "winter"
    assert "Settings" in choice.reason


def test_forecast_winter_below_75f():
    choice = choose_season(SeasonalSettings(), _forecast(high_f=74), START)
    assert choice.season == "winter"


def test_forecast_summer_at_90f():
    choice = choose_season(
        SeasonalSettings(), _forecast(low_f=65, high_f=90), START
    )
    assert choice.season == "summer"


def test_forecast_summer_when_low_is_above_70f():
    forecast = _forecast(low_f=71, high_f=85)
    periods = list(forecast.periods)
    periods[2:] = [
        replace(period, temp_c=fahrenheit_c(80)) for period in periods[2:]
    ]
    forecast = replace(forecast, periods=tuple(periods))
    assert choose_season(SeasonalSettings(), forecast, START).season == "summer"


def test_forecast_between_seasons_is_spring_fall():
    choice = choose_season(
        SeasonalSettings(), _forecast(low_f=55, high_f=82), START
    )
    assert choice.season == "spring_fall"


def test_selected_thermostat_wins_when_they_disagree():
    settings = SeasonalSettings(use_thermostat_mode=True)
    thermostats = {
        "Home": _thermostat("Home", "heat"),
        "Hall": _thermostat("Hall", "cool"),
    }
    choice = choose_season(settings, _forecast(), START, thermostats)
    assert choice.season == "winter"
    assert choice.reason.startswith("Home")


def test_off_selected_thermostat_lets_the_other_win():
    settings = SeasonalSettings(use_thermostat_mode=True)
    thermostats = {
        "Home": _thermostat("Home", "off"),
        "Hall": _thermostat("Hall", "cool"),
    }
    choice = choose_season(settings, _forecast(), START, thermostats)
    assert choice.season == "summer"
    assert choice.reason.startswith("Hall")


def test_thermostat_auto_is_spring_fall():
    settings = SeasonalSettings(use_thermostat_mode=True)
    thermostats = {"Home": _thermostat("Home", "auto")}
    choice = choose_season(settings, _forecast(), START, thermostats)
    assert choice.season == "spring_fall"


def test_stale_selected_thermostat_uses_the_other():
    settings = SeasonalSettings(use_thermostat_mode=True)
    thermostats = {
        "Home": _thermostat("Home", "heat", age_minutes=16),
        "Hall": _thermostat("Hall", "cool"),
    }
    choice = choose_season(settings, _forecast(), START, thermostats)
    assert choice.season == "summer"


def test_both_thermostats_stale_uses_forecast():
    settings = SeasonalSettings(use_thermostat_mode=True)
    thermostats = {
        "Home": _thermostat("Home", "cool", age_minutes=16),
        "Hall": _thermostat("Hall", "cool", age_minutes=16),
    }
    choice = choose_season(settings, _forecast(), START, thermostats)
    assert choice.season == "winter"


def test_missing_forecast_has_no_auto_season():
    choice = choose_season(SeasonalSettings(), None, START)
    assert choice.season is None

    