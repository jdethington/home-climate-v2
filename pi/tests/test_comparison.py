"""Tests for reusable recommendation comparisons (#68, Module 4)."""

from datetime import datetime, timedelta, timezone

from comparisons import COMPARISONS, ComparisonEngine
from nws_forecast import Forecast, ForecastPeriod
from recommendation import ZoneSample, average_zone_samples, dew_point
from seasonal import Decision, SeasonalSettings, fahrenheit_c


NOW = datetime(2026, 12, 18, 13, 0, tzinfo=timezone(timedelta(hours=-7)))


def forecast():
    return Forecast(
        periods=tuple(
            ForecastPeriod(
                NOW + timedelta(hours=index),
                NOW + timedelta(hours=index + 1),
                fahrenheit_c(45 if index == 0 else 65),
                fahrenheit_c(40),
                0.0,
            )
            for index in range(72)
        ),
        fetched_at=NOW,
    )


def sample(key, temp_f, humidity=30.0):
    temp_c = fahrenheit_c(temp_f)
    return ZoneSample(key, temp_c, humidity, temp_c)


def evaluate(engine, candidate, season="winter", dust_alert=None):
    baseline = Decision("CLOSED", None, ["baseline"])
    current = (
        (sample("indoor1", 65),),
        (sample("outdoor1", 68),),
    )
    return engine.evaluate(
        COMPARISONS[0],
        baseline,
        current,
        candidate,
        SeasonalSettings(),
        season,
        forecast(),
        NOW,
        dust_alert=dust_alert,
    )


def test_definition_is_stable_and_candidate_is_lacrosse_only():
    definition = COMPARISONS[0]
    assert definition.id == "current-vs-lacrosse-v1"
    assert definition.baseline_label == "Current"
    assert definition.candidate_label == "With La Crosse"
    assert definition.candidate_kind == "current_plus_lacrosse"


def test_zone_average_counts_sensors_equally_and_dewpoint_humidity_subset():
    average = average_zone_samples((
        sample("esp32", 68, 40),
        ZoneSample("ecobee-remote", fahrenheit_c(77)),
        sample("lacrosse", 59, 60),
    ))
    assert average.sensor_count == 3
    assert average.humidity_count == 2
    assert average.temp_c == fahrenheit_c(68)
    assert average.humidity == 50.0
    assert average.dewpoint_c == dew_point(fahrenheit_c(63.5), 50.0)
    assert average[0] == average.temp_c


def test_candidate_latch_is_separate_and_holds_open():
    engine = ComparisonEngine()
    opened = evaluate(engine, (
        (sample("indoor1", 65), sample("lacrosse-kitchen", 65)),
        (sample("outdoor1", 68), sample("lacrosse-fence", 68)),
    ))
    assert opened.baseline.state == "CLOSED"
    assert opened.candidate.state == "OPEN"
    assert opened.candidate.direction == "warming"

    # A 0.5F difference would not open from CLOSED, but the
    # candidate's own latch holds it open.
    held = evaluate(engine, (
        (sample("indoor1", 65),),
        (sample("outdoor1", 65.5),),
    ))
    assert held.candidate.state == "OPEN"
    assert "staying open" in held.candidate.reasons[0]


def test_candidate_missing_data_and_dust_fail_closed():
    engine = ComparisonEngine()
    missing = evaluate(engine, ((sample("indoor1", 65),), ()))
    assert missing.candidate.state == "CLOSED"
    assert "no fresh outdoor readings" in missing.candidate.reasons[0]
    assert missing.candidate_outdoor is None

    dusty = evaluate(
        engine,
        ((sample("indoor1", 65),), (sample("outdoor1", 68),)),
        dust_alert="Blowing Dust Warning",
    )
    assert dusty.candidate.state == "CLOSED"
    assert "dust alert" in dusty.candidate.reasons[0]


def test_candidate_season_change_resets_latch():
    engine = ComparisonEngine()
    opened = evaluate(engine, (
        (sample("indoor1", 65),),
        (sample("outdoor1", 68),),
    ))
    assert opened.candidate.state == "OPEN"
    changed = evaluate(
        engine,
        ((sample("indoor1", 65),), (sample("outdoor1", 65.5),)),
        season="spring_fall",
    )
    assert changed.candidate.state == "CLOSED"

