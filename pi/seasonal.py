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

from nws_forecast import (
    next_24h_range_c,
    overnight_low_c,
    periods_overlapping,
    rain_chance_percent,
)

THERMOSTAT_MAX_AGE = timedelta(minutes=15)
COMFORT_DEADBAND_C = 5 / 9  # 1 Fahrenheit degree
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

@dataclass(frozen=True)
class Conditions:
    indoor_temp_c: float
    indoor_dewpoint_c: float | None
    outdoor_temp_c: float
    outdoor_dewpoint_c: float | None


@dataclass(frozen=True)
class Decision:
    state: str
    direction: str | None
    reasons: list


def _closed(state, reason):
    prefix = "closing" if state == "OPEN" else "staying closed"
    return Decision("CLOSED", None, [f"{prefix}: {reason}"])


def _warming(settings, conditions, overnight_low, opening):
    """Return (ok, failure, reasons) for banking free heat."""
    indoor = conditions.indoor_temp_c
    outdoor = conditions.outdoor_temp_c
    dewpoint = conditions.outdoor_dewpoint_c
    if overnight_low is None:
        return False, "overnight forecast unavailable", []
    if overnight_low >= settings.winter_heating_setpoint_c:
        return False, (
            f"overnight low {overnight_low:.1f}C is not below "
            f"{settings.winter_heating_setpoint_c:.1f}C"
        ), []
    comfort_limit = settings.winter_comfort_high_c
    if opening:
        comfort_limit -= COMFORT_DEADBAND_C
        if indoor > comfort_limit:
            return False, (
                f"indoor {indoor:.1f}C is above {comfort_limit:.1f}C"
            ), []
    elif indoor >= comfort_limit:
        return False, f"indoor {indoor:.1f}C reached {comfort_limit:.1f}C", []
    difference = outdoor - indoor
    if difference <= 0:
        return False, "outdoor air is no longer warmer", []
    if opening and difference < settings.open_difference_c:
        return False, (
            f"outdoor {outdoor:.1f}C is {difference:.1f}C warmer "
            f"than indoor {indoor:.1f}C, below the open difference"
        ), []
    if dewpoint is None:
        return False, "outdoor dew point unavailable", []
    if dewpoint > settings.warming_dewpoint_high_c:
        return False, (
            f"outdoor dew point {dewpoint:.1f}C is above "
            f"{settings.warming_dewpoint_high_c:.1f}C"
        ), []
    return True, "", [
        f"outdoor {outdoor:.1f}C is {difference:.1f}C warmer "
        f"than indoor {indoor:.1f}C",
        f"overnight low {overnight_low:.1f}C is below "
        f"{settings.winter_heating_setpoint_c:.1f}C",
        f"outdoor dew point {dewpoint:.1f}C is at or below "
        f"{settings.warming_dewpoint_high_c:.1f}C",
    ]


def _cooling(settings, conditions, next_24h_high, opening):
    """Return (ok, failure, reasons) for banking free cooling."""
    indoor = conditions.indoor_temp_c
    outdoor = conditions.outdoor_temp_c
    indoor_dewpoint = conditions.indoor_dewpoint_c
    outdoor_dewpoint = conditions.outdoor_dewpoint_c
    if next_24h_high is None:
        return False, "next-24-hour forecast unavailable", []
    if next_24h_high <= settings.summer_cooling_setpoint_c:
        return False, (
            f"next-24-hour high {next_24h_high:.1f}C is not above "
            f"{settings.summer_cooling_setpoint_c:.1f}C"
        ), []
    comfort_limit = settings.summer_comfort_low_c
    if opening:
        comfort_limit += COMFORT_DEADBAND_C
        if indoor < comfort_limit:
            return False, (
                f"indoor {indoor:.1f}C is below {comfort_limit:.1f}C"
            ), []
    elif indoor <= comfort_limit:
        return False, f"indoor {indoor:.1f}C reached {comfort_limit:.1f}C", []
    difference = indoor - outdoor
    if difference <= 0:
        return False, "outdoor air is no longer cooler", []
    if opening and difference < settings.open_difference_c:
        return False, (
            f"outdoor {outdoor:.1f}C is {difference:.1f}C cooler "
            f"than indoor {indoor:.1f}C, below the open difference"
        ), []
    if indoor_dewpoint is None or outdoor_dewpoint is None:
        return False, "dew point unavailable (missing humidity)", []
    dewpoint_limit = (
        indoor_dewpoint + settings.cooling_dewpoint_difference_c
    )
    if outdoor_dewpoint > dewpoint_limit:
        return False, (
            f"outdoor dew point {outdoor_dewpoint:.1f}C is above "
            f"the {dewpoint_limit:.1f}C limit "
            f"(indoor {indoor_dewpoint:.1f}C)"
        ), []
    return True, "", [
        f"outdoor {outdoor:.1f}C is {difference:.1f}C cooler "
        f"than indoor {indoor:.1f}C",
        f"next-24-hour high {next_24h_high:.1f}C is above "
        f"{settings.summer_cooling_setpoint_c:.1f}C",
        f"outdoor dew point {outdoor_dewpoint:.1f}C is at or below "
        f"the {dewpoint_limit:.1f}C limit "
        f"(indoor {indoor_dewpoint:.1f}C)",
    ]


def decide(
    settings,
    season,
    conditions,
    forecast,
    now,
    state="CLOSED",
    direction=None,
    dust_alert=None,
):
    """Judge one moment: OPEN or CLOSED, direction, and reasons.

    Dust and rain are hard vetoes. Winter only banks heat, Summer
    only banks cooling, and Spring/Fall uses both rules. Once open,
    the remembered direction keeps its own close rules; it never
    flips straight into the other direction.
    """
    if dust_alert:
        return _closed(state, f"dust alert: {dust_alert}")
    if season not in SEASON_LABELS or forecast is None:
        return _closed(state, "forecast unavailable")

    if conditions.indoor_dewpoint_c is None or conditions.outdoor_dewpoint_c is None:
        return _closed(state, "dew point unavailable (missing humidity)")

    rain = rain_chance_percent(forecast, now)
    if rain is None:
        return _closed(state, "rain chance unavailable")
    
    if rain >= settings.rain_chance_limit:
        return _closed(
            state,
            f"rain chance {rain:.0f}% meets the "
            f"{settings.rain_chance_limit:.0f}% limit",
        )

    overnight_low = overnight_low_c(forecast, now)
    result = next_24h_range_c(forecast, now)
    next_24h_high = result[1] if result is not None else None
    warming_qualifies = (
        overnight_low is not None
        and overnight_low < settings.winter_heating_setpoint_c
    )
    cooling_qualifies = (
        next_24h_high is not None
        and next_24h_high > settings.summer_cooling_setpoint_c
    )

    allowed = {
        "winter": ("warming",),
        "spring_fall": ("warming", "cooling"),
        "summer": ("cooling",),
    }[season]
    opening = state != "OPEN"

    if not opening:

        if direction not in allowed:
            return _closed(state, "season changed")
        
        chosen = direction
    elif season == "winter":
        chosen = "warming"
    elif season == "summer":
        chosen = "cooling"
    elif warming_qualifies and cooling_qualifies:

        if conditions.outdoor_temp_c > conditions.indoor_temp_c:
            chosen = "warming"
        elif conditions.outdoor_temp_c < conditions.indoor_temp_c:
            chosen = "cooling"
        else:
            return _closed(state, "outdoor and indoor temperatures are equal")
        
    elif warming_qualifies:
        chosen = "warming"
    elif cooling_qualifies:
        chosen = "cooling"
    else:
        return _closed(
            state, "neither a cold night nor a hot day is forecast"
        )

    if chosen == "warming":
        ok, failure, reasons = _warming(
            settings, conditions, overnight_low, opening
        )
        headline = "banking free heat before a cold night"
    else:
        ok, failure, reasons = _cooling(
            settings, conditions, next_24h_high, opening
        )
        headline = "banking free cooling before a hot day"
    if not ok:
        return _closed(state, failure)
    prefix = "opening" if opening else "staying open"
    return Decision("OPEN", chosen, [f"{prefix}: {headline}"] + reasons)

@dataclass(frozen=True)
class PredictedWindow:
    start: datetime
    end: datetime
    direction: str


def predict_windows(
    settings,
    season,
    indoor_temp_c,
    indoor_dewpoint_c,
    forecast,
    now,
    state="CLOSED",
    direction=None,
    dust_alert=None,
    dust_expires=None,
):
    """Estimate helpful OPEN windows in the next 24 hours.

    Indoor temperature and dew point are held constant. This is a
    planning estimate, not a thermal model: opening the house will
    change the indoor temperature, and the live recommendation will
    judge the real sensors when that hour arrives.
    """
    if season not in SEASON_LABELS or forecast is None:
        return []

    end = now + timedelta(hours=24)
    windows = []
    for period in periods_overlapping(forecast, now, end):
        moment = max(now, period.start)
        active_dust = dust_alert if (
            dust_alert
            and (dust_expires is None or moment < dust_expires)
        ) else None
        decision = decide(
            settings,
            season,
            Conditions(
                indoor_temp_c=indoor_temp_c,
                indoor_dewpoint_c=indoor_dewpoint_c,
                outdoor_temp_c=period.temp_c,
                outdoor_dewpoint_c=period.dewpoint_c,
            ),
            forecast,
            moment,
            state=state,
            direction=direction,
            dust_alert=active_dust,
        )
        state = decision.state
        direction = decision.direction
        if state != "OPEN":
            continue

        window = PredictedWindow(
            start=moment,
            end=min(period.end, end),
            direction=direction,
        )
        if (
            windows
            and windows[-1].direction == window.direction
            and windows[-1].end == window.start
        ):
            previous = windows.pop()
            window = PredictedWindow(
                previous.start, window.end, window.direction
            )
        windows.append(window)
    return windows

def settings_from_values(values):
    """Build SeasonalSettings from the database's dotted keys."""
    defaults = SeasonalSettings()
    return SeasonalSettings(
        season=values.get("seasonal.season", defaults.season),
        use_thermostat_mode=values.get(
            "seasonal.use_thermostat_mode", defaults.use_thermostat_mode
        ),
        overriding_thermostat=values.get(
            "seasonal.overriding_thermostat",
            defaults.overriding_thermostat,
        ),
        forecast_winter_high_c=values.get(
            "seasonal.forecast_winter_high_c",
            defaults.forecast_winter_high_c,
        ),
        forecast_summer_high_c=values.get(
            "seasonal.forecast_summer_high_c",
            defaults.forecast_summer_high_c,
        ),
        forecast_summer_low_c=values.get(
            "seasonal.forecast_summer_low_c",
            defaults.forecast_summer_low_c,
        ),
        open_difference_c=values.get(
            "seasonal.open_difference_c", defaults.open_difference_c
        ),
        winter_heating_setpoint_c=values.get(
            "seasonal.winter_heating_setpoint_c",
            defaults.winter_heating_setpoint_c,
        ),
        winter_comfort_high_c=values.get(
            "seasonal.winter_comfort_high_c",
            defaults.winter_comfort_high_c,
        ),
        summer_cooling_setpoint_c=values.get(
            "seasonal.summer_cooling_setpoint_c",
            defaults.summer_cooling_setpoint_c,
        ),
        summer_comfort_low_c=values.get(
            "seasonal.summer_comfort_low_c",
            defaults.summer_comfort_low_c,
        ),
        cooling_dewpoint_difference_c=values.get(
            "seasonal.cooling_dewpoint_difference_c",
            defaults.cooling_dewpoint_difference_c,
        ),
        warming_dewpoint_high_c=values.get(
            "seasonal.warming_dewpoint_high_c",
            defaults.warming_dewpoint_high_c,
        ),
        rain_chance_limit=values.get(
            "seasonal.rain_chance_limit", defaults.rain_chance_limit
        ),
    )

