"""Seasonal recommendation logic (issue #65).

This module is deliberately separate from the sensor averages in
recommendation.py. It receives plain values and returns plain
decisions, so the same rules can judge the house now and simulate
the next 24 hours later.

Temperatures are Celsius here. The Settings page will convert to
and from Fahrenheit at the edge, just as the rest of the Pi does.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from nws_forecast import next_24h_range_c

THERMOSTAT_MAX_AGE = timedelta(minutes=15)
SEASON_LABELS = {
    "winter": "Winter",
    "spring_fall": "Spring/Fall",
    "summer": "Summer",
}


def fahrenheit_c(value):
    return (value - 32) * 5 / 9


@dataclass(frozen=True)
class SeasonalSettings:
    season: str = "auto"
    use_thermostat_mode: bool = False
    overriding_thermostat: str = "Home"
    forecast_winter_high_c: float = fahrenheit_c(75)
    forecast_summer_high_c: float = fahrenheit_c(90)
    forecast_summer_low_c: float = fahrenheit_c(70)
    open_difference_c: float = 5 / 9
    winter_heating_setpoint_c: float = fahrenheit_c(68)
    winter_comfort_high_c: float = fahrenheit_c(75)
    summer_cooling_setpoint_c: float = fahrenheit_c(75)
    summer_comfort_low_c: float = fahrenheit_c(72)
    cooling_dewpoint_difference_c: float = 0.0
    warming_dewpoint_high_c: float = fahrenheit_c(60)
    rain_chance_limit: float = 50.0


@dataclass(frozen=True)
class ThermostatStatus:
    name: str
    mode: str | None
    updated_at: datetime | None
    heating_setpoint_c: float | None = None
    cooling_setpoint_c: float | None = None


@dataclass(frozen=True)
class SeasonChoice:
    season: str | None
    reason: str


def _fresh_thermostat(status, now):
    return (
        status is not None
        and status.mode in ("heat", "cool", "off", "auto")
        and status.updated_at is not None
        and now - status.updated_at <= THERMOSTAT_MAX_AGE
    )


def _thermostat_choice(status):
    season = {
        "heat": "winter",
        "cool": "summer",
        "off": "spring_fall",
        "auto": "spring_fall",
    }[status.mode]
    mode = status.mode.capitalize()
    return SeasonChoice(
        season, f"{status.name} thermostat is in {mode} mode"
    )


def _forecast_choice(settings, forecast, now):
    if forecast is None:
        return SeasonChoice(None, "forecast unavailable")
    result = next_24h_range_c(forecast, now)
    if result is None:
        return SeasonChoice(None, "forecast unavailable")
    low, high = result
    if high < settings.forecast_winter_high_c:
        return SeasonChoice(
            "winter",
            f"forecast high {high:.1f}C is below "
            f"{settings.forecast_winter_high_c:.1f}C",
        )
    if high >= settings.forecast_summer_high_c:
        return SeasonChoice(
            "summer",
            f"forecast high {high:.1f}C meets "
            f"{settings.forecast_summer_high_c:.1f}C",
        )
    if low > settings.forecast_summer_low_c:
        return SeasonChoice(
            "summer",
            f"forecast low {low:.1f}C is above "
            f"{settings.forecast_summer_low_c:.1f}C",
        )
    return SeasonChoice(
        "spring_fall",
        f"forecast {low:.1f}C to {high:.1f}C is between seasons",
    )


def choose_season(settings, forecast, now, thermostats=None):
    """Choose Winter, Spring/Fall, or Summer and say why.

    A manual season always wins. In Auto, thermostat mode is used
    only when the user enabled it. The selected thermostat wins in
    Heat, Cool, or Auto; if it is Off, the other thermostat wins.
    Stale thermostats are ignored, and if neither is fresh the
    forecast decides. Thermostat temperatures never enter here.
    """
    if settings.season in SEASON_LABELS:
        label = SEASON_LABELS[settings.season]
        return SeasonChoice(settings.season, f"{label} selected in Settings")

    if settings.use_thermostat_mode:
        thermostats = thermostats or {}
        selected_name = settings.overriding_thermostat
        other_name = "Hall" if selected_name == "Home" else "Home"
        selected = thermostats.get(selected_name)
        other = thermostats.get(other_name)
        if _fresh_thermostat(selected, now):
            if selected.mode != "off" or not _fresh_thermostat(other, now):
                return _thermostat_choice(selected)
            return _thermostat_choice(other)
        if _fresh_thermostat(other, now):
            return _thermostat_choice(other)

    return _forecast_choice(settings, forecast, now)