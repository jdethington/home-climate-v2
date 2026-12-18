"""Tests for backfill handling in main.on_message (issue #82, Module 1)."""

import json
from datetime import datetime, timedelta, timezone
import queue
import threading
from pathlib import Path

import main
from database import Database
from ecobee import EcobeeReading, RemoteSensor
from lacrosse import SENSORS, LaCrosseReading, LaCrosseSensor
from nws_forecast import Forecast, ForecastPeriod
from recommendation import Recommender, SuspectDetector, dew_point
from seasonal import Decision, SeasonalSettings, fahrenheit_c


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


def _ecobee_reading(minutes=0, current=19.6):
    return EcobeeReading(
        "Home", "heat", "idle", current, 17.2, 17.2, 26.7, 38.0,
        (RemoteSensor(10, "Kitchen", 30.0),),
        datetime.now(timezone.utc) + timedelta(minutes=minutes))


def test_ecobee_poll_queues_status_and_other_thermostat_is_skipped(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    updates = queue.Queue()
    assert main.poll_ecobees_once(
        db, updates,
        reader=lambda: {"Home": _ecobee_reading(), "Hall": None})
    userdata = {"recommender": Recommender(), "ecobee_updates": updates}
    userdata["recommender"].update(
        "indoor1", 20, 40, location_type="indoor")
    assert main.drain_ecobee_updates(userdata)
    indoor, _ = userdata["recommender"].averages()
    assert indoor[0] == 25.0  # ESP32 + remote, not Other thermostat
    assert indoor[2] == dew_point(20, 40)
    assert userdata["thermostats"]["Home"].mode == "heat"
    assert userdata["thermostats"]["Home"].heating_setpoint_c is None
    db.close()


def test_promoted_ecobee_thermostat_temp_counts_but_humidity_does_not(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    updates = queue.Queue()
    main.poll_ecobees_once(
        db, updates, reader=lambda: {"Home": _ecobee_reading()})
    updates.get_nowait()
    db.set_location_type("ecobee-home-thermostat", "indoor")
    main.poll_ecobees_once(
        db, updates,
        reader=lambda: {"Home": _ecobee_reading(minutes=5, current=10.0)})
    userdata = {"recommender": Recommender(), "ecobee_updates": updates}
    userdata["recommender"].update(
        "indoor1", 20, 40, location_type="indoor")
    main.drain_ecobee_updates(userdata)
    indoor, _ = userdata["recommender"].averages()
    assert indoor[0] == 20.0  # (20 ESP32 + 10 thermostat + 30 remote) / 3
    assert indoor[1] == 40.0
    assert indoor[2] == dew_point(20, 40)
    db.close()


def test_ecobee_unavailable_and_poller_failure_do_not_crash(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    updates = queue.Queue()
    assert not main.poll_ecobees_once(
        db, updates, reader=lambda: {"Home": None, "Hall": None})
    assert updates.empty()
    db.close()
    stop = threading.Event()

    def broken():
        stop.set()
        raise ModuleNotFoundError("aiohomekit")

    main.ecobee_poller(
        str(tmp_path / "test.db"), None, updates, stop,
        reader=broken, interval=0)


def test_thermostat_status_conversion_ignores_bad_rows():
    statuses = main.thermostat_statuses({
        "Home": {"mode": "heat", "updated_at": "2026-12-15T21:23:00+00:00"},
        "Hall": {"mode": "heat", "updated_at": "broken"},
    })
    assert list(statuses) == ["Home"]
    assert statuses["Home"].updated_at.tzinfo == timezone.utc


def test_ecobee_wakeup_recalculates_in_callback(tmp_path, monkeypatch):
    updates = queue.Queue()
    updates.put({"items": [], "thermostats": {"Home": "fresh"}})
    userdata = {
        "db": Database(str(tmp_path / "test.db")),
        "recommender": Recommender(), "detector": SuspectDetector(),
        "ecobee_updates": updates, "last_verdict": "CLOSED",
        "last_suspects": {}, "ntfy": {"enabled": False},
    }
    seen = []
    def fake_evaluation(data, hidden):
        seen.append(data["thermostats"])
        return {
            "decision": Decision("CLOSED", None, ["test"]),
            "details": {},
            "now": datetime.now(timezone.utc),
        }
    monkeypatch.setattr(main, "seasonal_evaluation", fake_evaluation)
    monkeypatch.setattr(
        main, "record_comparison_snapshots", lambda data, evaluation: 0)
    monkeypatch.setattr(main, "get_forecast_temp_c", lambda: None)
    published = []

    class Client:
        def publish(self, topic, payload, retain=False):
            published.append(topic)

    main.on_message(Client(), userdata,
                    FakeMsg({}, topic=main.ECOBEE_READY_TOPIC))
    assert seen == [{"Home": "fresh"}]
    assert "homeclimate/recommendation" in published
    userdata["db"].close()


# --- La Crosse poller (issue #68, Module 2B) ---

LACROSSE_ENVIRON = {"LACROSSE_VIEW_EMAIL": "fake@example.com",
                    "LACROSSE_VIEW_PASSWORD": "fake-password"}


def _lacrosse_sensors():
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    by_key = {x.key: x for x in SENSORS}
    return (
        LaCrosseSensor(by_key["jacob-desk"], "fake-private-desk",
                       "Weather Station Display", ()),
        LaCrosseSensor(by_key["backyard-fence"], "fake-private-fence",
                       "LTV-WSDTH04", (
                           LaCrosseReading(now, temp_c=20.0, humidity=27.0,
                                           wind_speed_kmh=6.6),
                           LaCrosseReading(now + timedelta(minutes=1),
                                           wind_speed_kmh=7.2),
                       )),
    )


def test_lacrosse_poll_stores_counts_and_overlap_once(tmp_path, capsys):
    db = Database(str(tmp_path / "test.db"))
    sensors = _lacrosse_sensors()
    assert main.poll_lacrosse_once(db, reader=lambda: sensors) == 2
    # The same overlapping 15-minute window inserts nothing twice.
    assert main.poll_lacrosse_once(db, reader=lambda: sensors) == 0
    assert db.conn.execute(
        "SELECT COUNT(*) FROM devices WHERE mac LIKE 'lacrosse:%'"
    ).fetchone()[0] == 2
    assert db.conn.execute(
        "SELECT COUNT(*) FROM readings WHERE node_id LIKE 'lacrosse-%'"
    ).fetchone()[0] == 2
    out = capsys.readouterr().out
    assert "2 sensor(s), 2 reading(s), 2 new timestamp(s)" in out
    assert "fake-private" not in out
    db.close()


def test_lacrosse_poll_unavailable_stores_nothing(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    assert main.poll_lacrosse_once(db, reader=lambda: None) is None
    assert db.conn.execute(
        "SELECT COUNT(*) FROM devices WHERE mac LIKE 'lacrosse:%'"
    ).fetchone()[0] == 0
    db.close()


def test_lacrosse_poller_missing_credentials_disabled_once(tmp_path, capsys):
    def never():
        raise AssertionError("reader must not run without credentials")

    path = tmp_path / "test.db"
    main.lacrosse_poller(str(path), threading.Event(),
                         reader=never, environ={})
    assert capsys.readouterr().out == "lacrosse: disabled, credentials not set\n"
    assert not path.exists()


def test_lacrosse_poller_immediate_failure_then_recovery(tmp_path, monkeypatch):
    # Store only: no recommendation, MQTT wake-up, or alert path.
    monkeypatch.setattr(
        main, "publish_recommendation",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("recommendation")))
    calls = []

    def reader():
        calls.append(1)
        if len(calls) == 1:
            raise OSError("cloud down")
        return _lacrosse_sensors()

    class Stop:
        def __init__(self):
            self.waits = []

        def is_set(self):
            return len(self.waits) >= 2

        def wait(self, seconds):
            self.waits.append(seconds)

    stop = Stop()
    main.lacrosse_poller(str(tmp_path / "test.db"), stop, reader=reader,
                         environ=LACROSSE_ENVIRON)
    assert len(calls) == 2  # immediate first poll, failure kept the loop
    assert len(stop.waits) == 2
    assert all(290 < wait <= 300 for wait in stop.waits)
    db = Database(str(tmp_path / "test.db"))
    assert db.conn.execute(
        "SELECT COUNT(*) FROM readings WHERE node_id LIKE 'lacrosse-%'"
    ).fetchone()[0] == 2
    db.close()


def test_lacrosse_poller_is_started_without_a_client():
    source = "".join(Path(main.__file__).read_text(encoding="utf-8").split())
    assert "LACROSSE_POLL_SECONDS=300" in source
    assert "target=lacrosse_poller" in source
    assert 'args=(config["database"]["path"],stop_event)' in source


def test_comparison_snapshot_uses_lacrosse_without_changing_official(
        tmp_path):
    userdata = seasonal_userdata(tmp_path, indoor_f=65, outdoor_f=65.5)
    by_key = {x.key: x for x in SENSORS}
    userdata["db"].record_lacrosse_sensors([
        LaCrosseSensor(
            by_key["kitchen-weather"], "fake-private-kitchen", "Fake",
            (LaCrosseReading(
                SEASONAL_NOW, temp_c=fahrenheit_c(65), humidity=30.0),)),
        LaCrosseSensor(
            by_key["backyard-fence"], "fake-private-fence", "Fake",
            (LaCrosseReading(
                SEASONAL_NOW, temp_c=fahrenheit_c(75), humidity=30.0,
                wind_speed_kmh=100.0),)),
        LaCrosseSensor(
            by_key["backyard-rain"], "fake-private-rain", "Fake",
            (LaCrosseReading(
                SEASONAL_NOW, rain_value=99.0,
                rain_unit="millimeters"),)),
    ])
    evaluation = main.seasonal_evaluation(
        userdata, set(), now=SEASONAL_NOW,
        forecast=seasonal_forecast())
    # Current outdoor is only 0.5F warmer, below the open
    # difference. Adding the fence makes candidate outdoor much
    # warmer; wind and rain are not verdict inputs.
    assert evaluation["decision"].state == "CLOSED"
    assert main.record_comparison_snapshots(userdata, evaluation) == 1
    assert main.record_comparison_snapshots(userdata, evaluation) == 0
    snapshots = userdata["db"].get_comparison_snapshots(
        "current-vs-lacrosse-v1")
    assert len(snapshots) == 1
    assert snapshots[0]["baseline_state"] == "CLOSED"
    assert snapshots[0]["candidate_state"] == "OPEN"
    assert snapshots[0]["baseline_outdoor_sensor_count"] == 1
    assert snapshots[0]["candidate_outdoor_sensor_count"] == 2
    assert "fake-private" not in str(snapshots)
    # Snapshot work never writes the official verdict or flips.
    assert userdata["db"].get_latest_recommendation() == ("CLOSED", [])
    assert userdata["db"].conn.execute(
        "SELECT COUNT(*) FROM events").fetchone()[0] == 0
    userdata["db"].close()


def test_comparison_snapshot_failure_does_not_block_official_publish(
        tmp_path, monkeypatch):
    userdata = seasonal_userdata(tmp_path)
    userdata.update({
        "detector": SuspectDetector(),
        "last_verdict": "CLOSED",
        "last_suspects": {},
        "ntfy": {"enabled": False},
    })
    def current_forecast(now):
        return Forecast(
            periods=tuple(
                ForecastPeriod(
                    now + timedelta(hours=index),
                    now + timedelta(hours=index + 1),
                    fahrenheit_c(45 if index == 0 else 65),
                    fahrenheit_c(40),
                    0.0,
                )
                for index in range(72)
            ),
            fetched_at=now,
        )
    monkeypatch.setattr(main, "get_forecast", current_forecast)
    monkeypatch.setattr(main, "get_forecast_temp_c", lambda: None)
    monkeypatch.setattr(
        main, "record_comparison_snapshots",
        lambda data, evaluation: (_ for _ in ()).throw(
            RuntimeError("snapshot down")))
    published = []

    class Client:
        def publish(self, topic, payload, retain=False):
            published.append(topic)

    verdict, _ = main.publish_recommendation(Client(), userdata)
    assert verdict == "OPEN"
    assert "homeclimate/recommendation" in published
    assert userdata["db"].get_latest_recommendation()[0] == "OPEN"
    userdata["db"].close()

