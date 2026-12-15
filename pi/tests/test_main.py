"""Tests for backfill handling in main.on_message (issue #82, Module 1)."""

import json
from datetime import datetime, timedelta, timezone

import main
from database import Database
from nws_forecast import Forecast, ForecastPeriod
from recommendation import Recommender
from seasonal import SeasonalSettings, fahrenheit_c


class FakeMsg:
    def __init__(self, payload, topic="homeclimate/sensor/indoor1"):
        self.topic = topic
        self.payload = json.dumps(payload).encode()


def make_userdata(tmp_path):
    # Only db + calibration: the backfill path must not touch the
    # filter, recommender, or detector, so their absence proves it.
    return {"db": Database(str(tmp_path / "test.db")), "calibration": {}}


BACKFILL = {
    "node_id": "indoor1", "temp_c": 21.5, "humidity": 40.0,
    "batt_v": None, "fw_version": "1.1.13", "age_s": 3600,
}


def test_backfill_stored_at_computed_timestamp(tmp_path):
    userdata = make_userdata(tmp_path)
    before = datetime.now(timezone.utc)
    main.on_message(None, userdata, FakeMsg(BACKFILL))
    rows = userdata["db"].conn.execute(
        "SELECT ts, temp_c FROM readings").fetchall()
    assert len(rows) == 1
    ts = datetime.fromisoformat(rows[0][0])
    assert before - timedelta(seconds=3605) <= ts
    assert ts <= before - timedelta(seconds=3595)
    assert rows[0][1] == 21.5


def test_backfill_dedup_on_retry(tmp_path):
    userdata = make_userdata(tmp_path)
    main.on_message(None, userdata, FakeMsg(BACKFILL))
    # A drain retry of the same entry recomputes a timestamp within
    # a second or two; it must not double-store.
    main.on_message(None, userdata, FakeMsg(BACKFILL))
    count = userdata["db"].conn.execute(
        "SELECT COUNT(*) FROM readings").fetchone()[0]
    assert count == 1


def test_reading_timestamp_live_and_bogus_ages():
    assert main.reading_timestamp({}) == (None, 0)
    assert main.reading_timestamp({"age_s": 0}) == (None, 0)
    assert main.reading_timestamp({"age_s": -5}) == (None, 0)
    assert main.reading_timestamp({"age_s": "3600"}) == (None, 0)
    assert main.reading_timestamp({"age_s": True}) == (None, 0)
    assert main.reading_timestamp({"age_s": 8 * 24 * 3600}) == (None, 0)


def test_reading_timestamp_computes_past_ts():
    before = datetime.now(timezone.utc)
    ts, age = main.reading_timestamp({"age_s": 3600})
    assert age == 3600
    parsed = datetime.fromisoformat(ts)
    assert before - timedelta(seconds=3605) <= parsed
    assert parsed <= before - timedelta(seconds=3595)


def test_pending_node_update_releases_only_on_target_gateway(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    db.queue_node_update(
        "indoor1", "http://pi/firmware/node.bin", "1.2.0", "1.2.0")
    published = []

    class Result:
        rc = 0

    class Client:
        def publish(self, topic, payload):
            published.append((topic, json.loads(payload)))
            return Result()

    main.release_pending_node_updates(Client(), db, "1.1.0")
    assert published == []
    assert len(db.get_pending_node_updates()) == 1

    main.release_pending_node_updates(Client(), db, "1.2.0")
    assert published == [(
        "homeclimate/cmd/indoor1",
        {"ota": True, "url": "http://pi/firmware/node.bin"})]
    assert db.get_pending_node_updates() == []


SEASONAL_NOW = datetime(
    2026, 12, 14, 13, 0, tzinfo=timezone(timedelta(hours=-7)))


def seasonal_forecast():
    temps = [fahrenheit_c(60)] * 72
    temps[0] = fahrenheit_c(45)
    temps[1] = fahrenheit_c(65)
    return Forecast(
        periods=tuple(
            ForecastPeriod(
                SEASONAL_NOW + timedelta(hours=index),
                SEASONAL_NOW + timedelta(hours=index + 1),
                temp,
                fahrenheit_c(40),
                0.0,
            )
            for index, temp in enumerate(temps)
        ),
        fetched_at=SEASONAL_NOW,
    )


def seasonal_userdata(tmp_path, indoor_f=65, outdoor_f=68):
    recommender = Recommender()
    if indoor_f is not None:
        recommender.update(
            "indoor1", fahrenheit_c(indoor_f), 30, location_type="indoor")
    if outdoor_f is not None:
        recommender.update(
            "outdoor1", fahrenheit_c(outdoor_f), 30,
            location_type="outdoor")
    return {
        "db": Database(str(tmp_path / "test.db")),
        "recommender": recommender,
        "seasonal_settings": SeasonalSettings(),
    }


def test_seasonal_recommendation_opens_and_builds_details(tmp_path):
    userdata = seasonal_userdata(tmp_path)
    verdict, reasons, details = main.seasonal_recommendation(
        userdata, set(), now=SEASONAL_NOW, forecast=seasonal_forecast())
    assert verdict == "OPEN"
    assert "banking free heat" in reasons[0]
    assert details["season"] == "winter"
    assert details["direction"] == "warming"
    assert details["rain_chance"] == 0.0
    assert details["forecast_updated_at"] == SEASONAL_NOW.isoformat()
    userdata["db"].set_latest_recommendation(verdict, reasons, details)
    assert userdata["db"].get_latest_recommendation_details() == details


def test_seasonal_recommendation_missing_readings_close(tmp_path):
    userdata = seasonal_userdata(tmp_path, outdoor_f=None)
    verdict, reasons, details = main.seasonal_recommendation(
        userdata, set(), now=SEASONAL_NOW, forecast=seasonal_forecast())
    assert verdict == "CLOSED"
    assert "no fresh outdoor readings" in reasons[0]
    assert details["season"] == "winter"


def test_season_change_does_not_carry_open_latch(tmp_path):
    userdata = seasonal_userdata(tmp_path, indoor_f=65, outdoor_f=65.5)
    userdata["seasonal_settings"] = SeasonalSettings(season="winter")
    userdata["seasonal_season"] = "summer"
    userdata["seasonal_state"] = "OPEN"
    userdata["seasonal_direction"] = "cooling"
    verdict, _, _ = main.seasonal_recommendation(
        userdata, set(), now=SEASONAL_NOW, forecast=seasonal_forecast())
    assert verdict == "CLOSED"


def test_expired_dust_alert_is_ignored():
    alerts = [{
        "event": "Dust Storm Warning",
        "expires": (SEASONAL_NOW - timedelta(minutes=1)).isoformat(),
    }]
    assert main.active_dust_alert(alerts, SEASONAL_NOW) == (None, None)
    alerts[0]["expires"] = (
        SEASONAL_NOW + timedelta(hours=2)).isoformat()
    event, expires = main.active_dust_alert(alerts, SEASONAL_NOW)
    assert event == "Dust Storm Warning"
    assert expires == SEASONAL_NOW + timedelta(hours=2)

