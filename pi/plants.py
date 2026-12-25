"""Plant freeze warnings (#94).

The assigned outdoor sensor is compared with the National Weather
Service (NWS) overnight forecast. Warnings are sent before dark,
never overnight: a first warning in the afternoon and an
early-evening update only when the forecast worsens.
"""

import statistics
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo("America/Phoenix")
NIGHT_START_HOUR = 18
NIGHT_END_HOUR = 8
INITIAL_CORRECTION_C = 0.0
WORSENING_C = 1 * 5 / 9
FREEZING_C = 0.0
LEVELS = {None: 0, "warn": 1, "urgent": 2}


def _f(celsius):
    return celsius * 9 / 5 + 32


def night_window(night_date):
    """Local 6 PM to 8 AM window for a night_date (YYYY-MM-DD)."""
    start_day = datetime.fromisoformat(night_date).date()
    start = datetime(
        start_day.year, start_day.month, start_day.day,
        NIGHT_START_HOUR, tzinfo=LOCAL_TZ)
    end_day = start_day + timedelta(days=1)
    end = datetime(
        end_day.year, end_day.month, end_day.day,
        NIGHT_END_HOUR, tzinfo=LOCAL_TZ)
    return start, end


def yard_correction_c(nights, starting_correction_c=0.0):
    """Median actual-minus-forecast low from recent recorded nights.

    Until three comparable nights exist, use the user-entered
    recommended starting correction (0 by default). The median keeps
    one bad night from moving warnings very far, but there is no
    clamp: a sheltered or cold-pooling yard can differ from the
    forecast by more than 5 degrees Fahrenheit.
    """
    differences = [
        night["actual_low_c"] - night["forecast_low_c"]
        for night in nights
        if night.get("actual_low_c") is not None
        and night.get("forecast_low_c") is not None
    ][:14]
    if len(differences) < 3:
        return starting_correction_c, len(differences)
    return statistics.median(differences), len(differences)


def effective_correction_c(settings, nights):
    """(correction_c, sample_count, auto_correction_c).

    Auto learns from recorded nights. Manual uses the Settings
    value instead, while the auto value is still reported so the
    two can be compared.
    """
    auto_c, sample_count = yard_correction_c(
        nights, settings.get("plants.starting_correction_c", 0.0))
    if settings.get("plants.correction_mode") == "manual":
        return settings["plants.manual_correction_c"], sample_count, auto_c
    return auto_c, sample_count, auto_c


def warning_level(predicted_low_c, settings):
    if predicted_low_c <= settings["plants.urgent_temp_c"]:
        return "urgent"
    if predicted_low_c <= settings["plants.warn_temp_c"]:
        return "warn"
    return None


def should_send(previous, level, predicted_low_c):
    """First warning, escalation, or a materially colder forecast."""
    if level is None:
        return False
    if previous is None or not previous.get("warning_sent_at"):
        return True
    if LEVELS[level] > LEVELS.get(previous.get("warning_level"), 0):
        return True
    previous_predicted = previous.get("predicted_low_c")
    return (
        previous_predicted is not None
        and predicted_low_c <= previous_predicted - WORSENING_C
    )


def forecast_for_night(forecast, night_date):
    start, end = night_window(night_date)
    periods = [
        period for period in forecast.periods
        if period.start < end and period.end > start
    ]
    if not periods:
        return None, []
    return min(period.temp_c for period in periods), [
        period.temp_c for period in periods
    ]


def outcome_from_readings(readings, settings):
    """Actual low and hours below thresholds from (ts, temp_c)."""
    if not readings:
        return None
    parsed = []
    for ts, temp_c in readings:
        if temp_c is None:
            continue
        parsed.append((datetime.fromisoformat(ts), float(temp_c)))
    if not parsed:
        return None
    parsed.sort()
    low_at, low_c = min(parsed, key=lambda item: item[1])
    thresholds = {
        "hours_below_warn": settings["plants.warn_temp_c"],
        "hours_below_urgent": settings["plants.urgent_temp_c"],
        "hours_below_freezing": FREEZING_C,
    }
    hours = {key: 0.0 for key in thresholds}
    for (ts, temp_c), (next_ts, _next_temp) in zip(parsed, parsed[1:]):
        seconds = min((next_ts - ts).total_seconds(), 15 * 60)
        if seconds <= 0:
            continue
        for key, threshold in thresholds.items():
            if temp_c <= threshold:
                hours[key] += seconds / 3600
    return {
        "actual_low_c": low_c,
        "actual_low_at": low_at.astimezone(timezone.utc).isoformat(
            timespec="seconds"),
        **hours,
    }


def record_outcome_if_due(db, settings, now):
    """After 8 AM, fill in last night from the assigned sensor."""
    local = now.astimezone(LOCAL_TZ)
    if local.hour < NIGHT_END_HOUR:
        return False
    night_date = (local.date() - timedelta(days=1)).isoformat()
    slug = settings["plants.sensor_slug"]
    nights = db.get_plant_nights(slug, limit=30)
    night = next(
        (item for item in nights if item["night_date"] == night_date),
        None)
    if night is None or night.get("outcome_recorded_at"):
        return False
    start, end = night_window(night_date)
    start_ts = start.astimezone(timezone.utc).isoformat(
        timespec="seconds")
    end_ts = end.astimezone(timezone.utc).isoformat(
        timespec="seconds")
    plant_outcome = outcome_from_readings(
        db.get_plant_readings(slug, start_ts, end_ts), settings)
    warning_slug = settings.get(
        "plants.warning_sensor_slug", slug)
    warning_outcome = outcome_from_readings(
        db.get_plant_readings(warning_slug, start_ts, end_ts),
        settings)
    lows = [low for _slug, low in db.get_outdoor_lows(
        start_ts, end_ts, exclude_slug=slug) if low is not None]
    average_low = sum(lows) / len(lows) if lows else None
    basis = settings.get("plants.warning_basis", "sensor")
    if basis == "average" and average_low is not None:
        actual_low = average_low
        outcome = warning_outcome or plant_outcome
    elif warning_outcome is not None:
        actual_low = warning_outcome["actual_low_c"]
        outcome = warning_outcome
    else:
        return False
    if outcome is None:
        return False
    return db.record_plant_outcome(
        night_date, slug, actual_low,
        outcome["actual_low_at"], outcome["hours_below_warn"],
        outcome["hours_below_urgent"],
        outcome["hours_below_freezing"],
        now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        plant_actual_low_c=(
            plant_outcome["actual_low_c"] if plant_outcome else None),
        warning_actual_low_c=(
            warning_outcome["actual_low_c"]
            if warning_outcome else None),
        average_actual_low_c=average_low)


def check_plants_once(db, settings, forecast, now, notify):
    """Record tonight's forecast and warn before dark when due.

    ``notify(title, message)`` returns True only when sent. The
    forecast is recorded even when warnings are disabled, so the
    yard correction keeps learning; no warning is sent then.
    """
    if forecast is None:
        return False
    local = now.astimezone(LOCAL_TZ)
    warning_hour = settings["plants.warning_hour"]
    update_hour = settings["plants.update_hour"]
    # Before the warning hour there is nothing to do. At or after
    # 10 PM there are no plant warnings, even as a catch-up.
    if local.hour < warning_hour or local.hour >= 22:
        return False

    slug = settings["plants.sensor_slug"]
    night_date = local.date().isoformat()
    forecast_low_c, hourly_c = forecast_for_night(forecast, night_date)
    if forecast_low_c is None:
        return False

    nights = db.get_plant_nights(slug, limit=30)
    previous = next(
        (item for item in nights if item["night_date"] == night_date),
        None)
    correction_c, sample_count, _auto_c = effective_correction_c(
        settings, nights)
    predicted_low_c = forecast_low_c + correction_c
    level = warning_level(predicted_low_c, settings)

    # The afternoon check always records. The early-evening check
    # refreshes the snapshot too, but only sends on worsening.
    sent_at = None
    sent_level = None
    if (
        settings["plants.enabled"]
        and should_send(previous, level, predicted_low_c)
    ):
        urgent = level == "urgent"
        title = (
            "Plant freeze warning" if urgent
            else "Plant cold warning")
        message = (
            f"Cover the plants tonight. Predicted outdoor low "
            f"{_f(predicted_low_c):.0f}F "
            f"(forecast {_f(forecast_low_c):.0f}F, yard correction "
            f"{correction_c * 9 / 5:+.1f}F from {sample_count} "
            f"recorded night(s)).")
        if notify(title, message):
            sent_at = now.astimezone(timezone.utc).isoformat(
                timespec="seconds")
            sent_level = level

    db.record_plant_forecast(
        night_date, slug,
        forecast.fetched_at.astimezone(timezone.utc).isoformat(
            timespec="seconds"),
        forecast_low_c, hourly_c, predicted_low_c, correction_c,
        warning_level=sent_level, warning_sent_at=sent_at,
        warning_sensor_slug=settings.get(
            "plants.warning_sensor_slug", slug),
        warning_basis=settings.get("plants.warning_basis", "sensor"))
    return sent_at is not None
