"""Plant freeze warning tests (#94, Module 2)."""

from datetime import datetime, timedelta, timezone

from database import Database
from nws_forecast import Forecast, ForecastPeriod
from plants import (
    INITIAL_CORRECTION_C,
    LOCAL_TZ,
    check_plants_once,
    record_outcome_if_due,
    yard_correction_c,
)


def _settings(db):
    return db.get_settings()


def _forecast(low_f, fetched_at):
    low_c = (low_f - 32) * 5 / 9
    start = datetime(2026, 12, 22, 18, tzinfo=LOCAL_TZ)
    periods = tuple(
        ForecastPeriod(
            start=start + timedelta(hours=hour),
            end=start + timedelta(hours=hour + 1),
            temp_c=low_c + hour * 0.1,
            dewpoint_c=None,
            rain_chance=None,
        )
        for hour in range(14)
    )
    return Forecast(periods=periods, fetched_at=fetched_at)


def test_yard_correction_starts_cold_then_learns_median():
    assert yard_correction_c([]) == (INITIAL_CORRECTION_C, 0)
    nights = [
        {"actual_low_c": 0.0, "forecast_low_c": 1.0},
        {"actual_low_c": 2.0, "forecast_low_c": 1.0},
        {"actual_low_c": 1.5, "forecast_low_c": 1.0},
        {"actual_low_c": None, "forecast_low_c": 1.0},
    ]
    correction, count = yard_correction_c(nights)
    assert correction == 0.5
    assert count == 3


def test_afternoon_warning_records_and_deduplicates(tmp_path):
    db = Database(str(tmp_path / "plants.db"))
    settings = _settings(db)
    settings["plants.starting_correction_c"] = -8 * 5 / 9
    sent = []
    now = datetime(2026, 12, 22, 16, 5, tzinfo=LOCAL_TZ)
    forecast = _forecast(38, now.astimezone(timezone.utc))

    assert check_plants_once(
        db, settings, forecast, now,
        lambda title, message: sent.append((title, message)) or True)
    assert len(sent) == 1
    assert sent[0][0] == "Plant freeze warning"
    assert "Predicted outdoor low 30F" in sent[0][1]

    # Same forecast at the update hour: recorded, not resent.
    later = datetime(2026, 12, 22, 19, 5, tzinfo=LOCAL_TZ)
    assert not check_plants_once(
        db, settings, forecast, later,
        lambda title, message: sent.append((title, message)) or True)
    assert len(sent) == 1
    night = db.get_plant_nights("back_porch")[0]
    assert night["warning_level"] == "urgent"
    assert night["warning_sent_at"] is not None


def test_no_overnight_warning_and_disabled_still_records(tmp_path):
    db = Database(str(tmp_path / "plants.db"))
    settings = _settings(db)
    sent = []
    notify = lambda title, message: sent.append(title) or True
    forecast = _forecast(
        30, datetime(2026, 12, 22, 23, tzinfo=LOCAL_TZ)
        .astimezone(timezone.utc))
    night = datetime(2026, 12, 22, 23, 5, tzinfo=LOCAL_TZ)
    assert not check_plants_once(db, settings, forecast, night, notify)
    assert sent == []
    assert db.get_plant_nights("back_porch") == []

    settings["plants.enabled"] = False
    afternoon = datetime(2026, 12, 22, 16, 5, tzinfo=LOCAL_TZ)
    assert not check_plants_once(
        db, settings, forecast, afternoon, notify)
    assert sent == []
    assert len(db.get_plant_nights("back_porch")) == 1


def test_outcome_recorded_after_eight_am(tmp_path):
    db = Database(str(tmp_path / "plants.db"))
    settings = _settings(db)
    porch_id = db.get_location_by_slug("back_porch")["id"]
    # 2026-12-23 01:00 and 01:05 Phoenix = 08:00/08:05 UTC.
    db.insert_reading(
        "outdoor1", 1.0, 30.0, None, "1.1.13", location_id=porch_id,
        ts="2026-12-23T08:00:00+00:00")
    db.insert_reading(
        "outdoor1", 0.0, 30.0, None, "1.1.13", location_id=porch_id,
        ts="2026-12-23T08:05:00+00:00")
    db.insert_reading(
        "outdoor1", 2.0, 30.0, None, "1.1.13", location_id=porch_id,
        ts="2026-12-23T08:10:00+00:00")
    backyard_id = db.get_location_by_slug("backyard")["id"]
    db.insert_reading(
        "outdoor2", -1.0, 30.0, None, "1.1.13",
        location_id=backyard_id, ts="2026-12-23T08:05:00+00:00")
    db.insert_reading(
        "outdoor2", 1.0, 30.0, None, "1.1.13",
        location_id=backyard_id, ts="2026-12-23T08:10:00+00:00")
    db.record_plant_forecast(
        "2026-12-22", "back_porch", "2026-12-22T23:00:00+00:00",
        2.0, [2.0], 1.0, -1.0)

    morning = datetime(2026, 12, 23, 8, 5, tzinfo=LOCAL_TZ)
    assert record_outcome_if_due(db, settings, morning)
    night = db.get_plant_nights("back_porch")[0]
    assert night["actual_low_c"] == -1.0
    assert night["plant_actual_low_c"] == 0.0
    assert night["warning_actual_low_c"] == -1.0
    assert night["average_actual_low_c"] == -1.0
    assert night["hours_below_freezing"] == 5 / 60
    assert night["outcome_recorded_at"] is not None
    assert not record_outcome_if_due(db, settings, morning)

