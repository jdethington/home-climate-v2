from dataclasses import replace
from datetime import datetime, timedelta, timezone

from nws_forecast import Forecast, ForecastPeriod
from seasonal import (
    Conditions,
    SeasonalSettings,
    ThermostatStatus,
    choose_season,
    decide,
    fahrenheit_c,
    predict_windows,
    settings_from_values,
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


def _conditions(indoor_f, outdoor_f, indoor_dew_f=50, outdoor_dew_f=40):
    return Conditions(
        indoor_temp_c=fahrenheit_c(indoor_f),
        indoor_dewpoint_c=(
            None if indoor_dew_f is None else fahrenheit_c(indoor_dew_f)
        ),
        outdoor_temp_c=fahrenheit_c(outdoor_f),
        outdoor_dewpoint_c=(
            None if outdoor_dew_f is None else fahrenheit_c(outdoor_dew_f)
        ),
    )


def _change_periods(forecast, indexes, **changes):
    periods = list(forecast.periods)
    for index in indexes:
        periods[index] = replace(periods[index], **changes)
    return replace(forecast, periods=tuple(periods))


def test_winter_opens_to_bank_heat():
    decision = decide(
        SeasonalSettings(), "winter", _conditions(70, 72), _forecast(), START
    )
    assert decision.state == "OPEN"
    assert decision.direction == "warming"


def test_winter_stays_open_while_outdoor_is_warmer_at_all():
    decision = decide(
        SeasonalSettings(),
        "winter",
        _conditions(70, 70.5),
        _forecast(),
        START,
        state="OPEN",
        direction="warming",
    )
    assert decision.state == "OPEN"


def test_winter_closes_at_comfort_high():
    decision = decide(
        SeasonalSettings(),
        "winter",
        _conditions(75, 78),
        _forecast(),
        START,
        state="OPEN",
        direction="warming",
    )
    assert decision.state == "CLOSED"


def test_winter_needs_a_cold_night():
    forecast = _change_periods(
        _forecast(), range(9, 19), temp_c=fahrenheit_c(70)
    )
    decision = decide(
        SeasonalSettings(), "winter", _conditions(70, 72), forecast, START
    )
    assert decision.state == "CLOSED"
    assert "overnight" in decision.reasons[0]


def test_warming_dew_point_high_blocks_opening():
    decision = decide(
        SeasonalSettings(),
        "winter",
        _conditions(70, 72, outdoor_dew_f=61),
        _forecast(),
        START,
    )
    assert decision.state == "CLOSED"
    assert "dew point" in decision.reasons[0]


def test_summer_opens_to_bank_cooling():
    decision = decide(
        SeasonalSettings(),
        "summer",
        _conditions(78, 70, indoor_dew_f=50, outdoor_dew_f=50),
        _forecast(low_f=65, high_f=90),
        START,
    )
    assert decision.state == "OPEN"
    assert decision.direction == "cooling"


def test_cooling_dew_point_difference_can_allow_higher_dew_point():
    settings = SeasonalSettings(cooling_dewpoint_difference_c=50 / 9)
    decision = decide(
        settings,
        "summer",
        _conditions(78, 70, indoor_dew_f=50, outdoor_dew_f=60),
        _forecast(low_f=65, high_f=90),
        START,
    )
    assert decision.state == "OPEN"


def test_summer_closes_at_comfort_low():
    decision = decide(
        SeasonalSettings(),
        "summer",
        _conditions(72, 68),
        _forecast(low_f=65, high_f=90),
        START,
        state="OPEN",
        direction="cooling",
    )
    assert decision.state == "CLOSED"


def test_spring_fall_outdoor_temperature_chooses_direction():
    forecast = _forecast(low_f=55, high_f=82)
    warming = decide(
        SeasonalSettings(),
        "spring_fall",
        _conditions(73.5, 75),
        forecast,
        START,
    )
    cooling = decide(
        SeasonalSettings(),
        "spring_fall",
        _conditions(73.5, 70),
        forecast,
        START,
    )
    assert warming.direction == "warming"
    assert cooling.direction == "cooling"


def test_spring_fall_neither_forecast_stays_closed():
    forecast = _change_periods(
        _forecast(low_f=65, high_f=74),
        range(9, 19),
        temp_c=fahrenheit_c(70),
    )
    decision = decide(
        SeasonalSettings(),
        "spring_fall",
        _conditions(73.5, 75),
        forecast,
        START,
    )
    assert decision.state == "CLOSED"


def test_open_direction_does_not_flip_straight_to_the_other():
    decision = decide(
        SeasonalSettings(),
        "spring_fall",
        _conditions(74, 68),
        _forecast(low_f=55, high_f=82),
        START,
        state="OPEN",
        direction="warming",
    )
    assert decision.state == "CLOSED"
    assert decision.direction is None


def test_dust_and_rain_are_hard_vetoes():
    settings = SeasonalSettings()
    conditions = _conditions(70, 72)
    dust = decide(
        settings,
        "winter",
        conditions,
        _forecast(),
        START,
        dust_alert="Blowing Dust Advisory",
    )
    rainy = _change_periods(_forecast(), [1], rain_chance=50.0)
    rain = decide(settings, "winter", conditions, rainy, START)
    assert dust.state == "CLOSED" and "dust" in dust.reasons[0]
    assert rain.state == "CLOSED" and "rain" in rain.reasons[0]


def test_missing_dew_point_or_forecast_fails_closed():
    settings = SeasonalSettings()
    missing_dew = decide(
        settings,
        "winter",
        _conditions(70, 72, outdoor_dew_f=None),
        _forecast(),
        START,
    )
    missing_forecast = decide(
        settings, "winter", _conditions(70, 72), None, START
    )
    assert missing_dew.state == "CLOSED"
    assert missing_forecast.state == "CLOSED"


def _predict(forecast, **kwargs):
    return predict_windows(
        SeasonalSettings(),
        "winter",
        fahrenheit_c(70),
        fahrenheit_c(50),
        forecast,
        START,
        **kwargs,
    )


def test_prediction_merges_consecutive_helpful_hours():
    forecast = _forecast()
    forecast = _change_periods(
        forecast, [2, 3], temp_c=fahrenheit_c(72)
    )
    forecast = _change_periods(
        forecast, [4], temp_c=fahrenheit_c(70.5)
    )
    windows = _predict(forecast)
    assert len(windows) == 1
    assert windows[0].start == START + timedelta(hours=2)
    assert windows[0].end == START + timedelta(hours=5)
    assert windows[0].direction == "warming"


def test_prediction_rain_splits_a_window():
    forecast = _change_periods(
        _forecast(), [2, 3, 4, 5], temp_c=fahrenheit_c(72)
    )
    forecast = _change_periods(forecast, [4], rain_chance=50.0)
    windows = _predict(forecast)
    assert [(window.start, window.end) for window in windows] == [
        (START + timedelta(hours=2), START + timedelta(hours=3)),
        (START + timedelta(hours=5), START + timedelta(hours=6)),
    ]


def test_prediction_dust_blocks_until_it_expires():
    forecast = _change_periods(
        _forecast(), [2, 3, 4, 5], temp_c=fahrenheit_c(72)
    )
    windows = _predict(
        forecast,
        dust_alert="Blowing Dust Advisory",
        dust_expires=START + timedelta(hours=4),
    )
    assert len(windows) == 1
    assert windows[0].start == START + timedelta(hours=4)
    assert windows[0].end == START + timedelta(hours=6)


def test_prediction_starts_from_the_current_open_state():
    forecast = _change_periods(
        _forecast(), [0], temp_c=fahrenheit_c(70.5)
    )
    assert _predict(forecast) == []
    windows = _predict(forecast, state="OPEN", direction="warming")
    assert len(windows) == 1
    assert windows[0].end == START + timedelta(hours=1)


def test_prediction_stops_at_24_hours():
    forecast = _change_periods(
        _forecast(), [23, 24], temp_c=fahrenheit_c(72)
    )
    windows = _predict(forecast)
    assert len(windows) == 1
    assert windows[0].end == START + timedelta(hours=24)


def test_prediction_without_a_forecast_is_empty():
    assert _predict(None) == []


def test_settings_from_database_values():
    settings = settings_from_values({
        "seasonal.season": "winter",
        "seasonal.use_thermostat_mode": True,
        "seasonal.overriding_thermostat": "Hall",
        "seasonal.rain_chance_limit": 40.0,
    })
    assert settings.season == "winter"
    assert settings.use_thermostat_mode is True
    assert settings.overriding_thermostat == "Hall"
    assert settings.rain_chance_limit == 40.0
    assert settings.winter_heating_setpoint_c == fahrenheit_c(68)


def test_missing_indoor_dew_point_fails_closed():
    decision = decide(
        SeasonalSettings(), "winter",
        _conditions(70, 72, indoor_dew_f=None), _forecast(), START)
    assert decision.state == "CLOSED"
    assert "missing humidity" in decision.reasons[0]

