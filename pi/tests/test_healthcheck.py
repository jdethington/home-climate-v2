"""Tests for the health checker (issue #54)."""

from datetime import datetime, timedelta, timezone

from healthcheck import (
    find_silent_nodes, check_health, decide_alert,
    acknowledge_episode, fresh_state, check_nan_sensors,
    format_nan_duration, format_nan_alert, decide_nan_alerts,
    fresh_nan_state, load_nan_state,
)
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


def test_no_silent_nodes():
    last_seen = {
        "indoor1": NOW - timedelta(minutes=5),
        "outdoor1": NOW - timedelta(minutes=10),
    }
    assert find_silent_nodes(last_seen, NOW, 30) == []


def test_one_silent_node():
    last_seen = {
        "indoor1": NOW - timedelta(minutes=5),
        "outdoor2": NOW - timedelta(minutes=45),
    }
    assert find_silent_nodes(last_seen, NOW, 30) == [("outdoor2", 45.0)]


def test_silent_sorted_worst_first():
    last_seen = {
        "indoor1": NOW - timedelta(minutes=40),
        "outdoor1": NOW - timedelta(minutes=90),
        "outdoor2": NOW - timedelta(minutes=35),
    }
    result = find_silent_nodes(last_seen, NOW, 30)
    assert [n for n, _ in result] == ["outdoor1", "indoor1", "outdoor2"]


def test_threshold_boundary():
    # Exactly at the threshold is not silent; just past it is.
    last_seen = {"indoor1": NOW - timedelta(minutes=30)}
    assert find_silent_nodes(last_seen, NOW, 30) == []
    last_seen = {"indoor1": NOW - timedelta(minutes=30, seconds=1)}
    assert len(find_silent_nodes(last_seen, NOW, 30)) == 1


def test_empty_input():
    assert find_silent_nodes({}, NOW, 30) == []


class FakeDB:
    """A fake database for testing purposes."""

    def __init__(self, last_seen, retired=frozenset(), nan_streaks=None):
        self._last_seen = last_seen
        self._retired = retired
        self._nan_streaks = nan_streaks or {}

    def get_last_seen(self):
        return self._last_seen

    def get_retired_node_ids(self):
        return self._retired
    
    def get_nan_streak(self, node_id, streak):
        return self._nan_streaks.get(node_id, 0)
    

def test_check_health_excludes_retired_nodes():
    db = FakeDB(
        {
            "indoor1": "2026-11-25T11:55:00+00:00",
            "indoor9": "2026-11-12T16:55:00+00:00",
        },
        retired={"indoor9"},
    )
    status = check_health(db, 30, now=NOW)
    assert status["total_nodes"] == 1
    assert status["silent"] == []
    assert status["all_silent"] is False


def test_check_health_all_silent():
    db = FakeDB(
        {
            "indoor1": "2026-11-25T10:00:00+00:00",
            "outdoor1": "2026-11-25T10:05:00+00:00",
        }
    )
    status = check_health(db, 30, now=NOW)
    assert status["all_silent"] is True
    assert [n for n, _ in status["silent"]] == ["indoor1", "outdoor1"]


def _status(silent, all_silent=False):
    return {"checked_at": "2026-11-25T12:00:00+00:00", "total_nodes": 5,
            "silent": silent, "all_silent": all_silent}


def test_decide_new_episode_down():
    kind, title, message = decide_alert(
        fresh_state(), _status([("outdoor2", 45.0)]), NOW)
    assert kind == "down"
    assert "outdoor2" in message


def test_decide_new_episode_all_silent():
    kind, title, message = decide_alert(
        fresh_state(),
        _status([("indoor1", 40.0), ("outdoor1", 35.0)], all_silent=True),
        NOW,
    )
    assert kind == "down"
    assert title == "Home Climate: system down"


def test_decide_ongoing_not_due():
    state = fresh_state()
    state.update({"silent": True,
                  "silent_since": "2026-11-25T11:00:00+00:00",
                  "next_alert_at": "2026-11-25T13:00:00+00:00"})
    assert decide_alert(state, _status([("outdoor2", 60.0)]), NOW) == (
        None, None, None)


def test_decide_ongoing_due_realert():
    state = fresh_state()
    state.update({"silent": True,
                  "silent_since": "2026-11-25T11:00:00+00:00",
                  "next_alert_at": "2026-11-25T12:00:00+00:00"})
    kind, title, _ = decide_alert(state, _status([("outdoor2", 60.0)]), NOW)
    assert kind == "realert"
    assert "still" in title.lower()


def test_decide_acked_within_24h():
    state = fresh_state()
    state.update({"silent": True,
                  "acked_at": "2026-11-25T11:30:00+00:00",
                  "next_alert_at": "2026-11-26T11:30:00+00:00"})
    assert decide_alert(state, _status([("outdoor2", 90.0)]), NOW) == (
        None, None, None)


def test_decide_recovered():
    state = fresh_state()
    state.update({"silent": True,
                  "silent_since": "2026-11-25T11:00:00+00:00"})
    kind, title, _ = decide_alert(state, _status([]), NOW)
    assert kind == "recovered"


def test_decide_healthy_no_episode():
    assert decide_alert(fresh_state(), _status([]), NOW) == (
        None, None, None)


def test_acknowledge_sets_next_alert():
    state = fresh_state()
    state.update({"silent": True})
    assert acknowledge_episode(state, NOW, 24) is True
    assert state["acked_at"] == "2026-11-25T12:00:00+00:00"
    assert state["next_alert_at"] == "2026-11-26T12:00:00+00:00"


def test_acknowledge_no_episode():
    assert acknowledge_episode(fresh_state(), NOW, 24) is False


def _nan_db(streaks, retired=frozenset()):
    last_seen = {n: "2026-11-25T11:55:00+00:00" for n in streaks}
    return FakeDB(last_seen, retired=retired, nan_streaks=streaks)


def test_nan_stuck_at_threshold():
    db = _nan_db({"outdoor2": 6})
    assert check_nan_sensors(db, streak=6) == ["outdoor2"]


def test_nan_below_threshold_not_stuck():
    db = _nan_db({"outdoor2": 5})
    assert check_nan_sensors(db, streak=6) == []


def test_nan_good_reading_breaks_streak():
    # A good reading in the window drops the NULL count below the
    # threshold, so the sensor is not flagged.
    db = _nan_db({"outdoor2": 3})
    assert check_nan_sensors(db, streak=6) == []


def test_nan_retired_node_excluded():
    db = _nan_db({"indoor9": 6}, retired={"indoor9"})
    assert check_nan_sensors(db, streak=6) == []


def test_nan_multiple_stuck_sorted():
    db = _nan_db({"outdoor2": 6, "indoor1": 6, "outdoor1": 6})
    assert check_nan_sensors(db, streak=6) == [
        "indoor1", "outdoor1", "outdoor2"]


def test_nan_mixed_stuck_and_healthy():
    db = _nan_db({"outdoor2": 6, "indoor1": 0, "outdoor1": 2})
    assert check_nan_sensors(db, streak=6) == ["outdoor2"]


def test_nan_no_nodes():
    assert check_nan_sensors(FakeDB({}), streak=6) == []

def test_format_nan_duration_minutes():
    assert format_nan_duration(30) == "30 min"
    assert format_nan_duration(5) == "5 min"


def test_format_nan_duration_hours():
    assert format_nan_duration(60) == "1 hour 0 minutes"
    assert format_nan_duration(125) == "2 hours 5 minutes"
    assert format_nan_duration(61) == "1 hour 1 minute"


def test_format_nan_duration_days():
    assert format_nan_duration(1500) == "1 day 1 hour 0 minutes"
    assert format_nan_duration(2880) == "2 days 0 hours 0 minutes"


def test_format_nan_alert_stuck():
    title, message = format_nan_alert("outdoor2", 30, "stuck")
    assert "outdoor2" in message
    assert "30 min" in message
    assert "stuck" in title.lower()


def test_format_nan_alert_realert():
    title, message = format_nan_alert("outdoor2", 125, "realert")
    assert "still" in title.lower()
    assert "2 hours 5 minutes" in message


def test_format_nan_alert_recovered():
    title, message = format_nan_alert("outdoor2", 90, "recovered")
    assert "outdoor2" in message
    assert "1 hour 30 minutes" in message
    assert "recover" in title.lower()


def _nan_episode(stuck_since, last_alert_at=None, next_alert_at=None):
    return {
        "stuck_since": stuck_since,
        "last_alert_at": last_alert_at,
        "next_alert_at": next_alert_at,
    }


def test_decide_nan_new_episode():
    alerts = decide_nan_alerts(fresh_nan_state(), ["outdoor2"], NOW, 30)
    assert len(alerts) == 1
    node_id, kind, title, message = alerts[0]
    assert node_id == "outdoor2"
    assert kind == "stuck"
    assert "30 min" in message


def test_decide_nan_ongoing_not_due():
    state = {"outdoor2": _nan_episode(
        "2026-11-25T11:00:00+00:00",
        last_alert_at="2026-11-25T11:30:00+00:00",
        next_alert_at="2026-11-25T13:00:00+00:00")}
    assert decide_nan_alerts(state, ["outdoor2"], NOW, 30) == []


def test_decide_nan_ongoing_due_realert():
    state = {"outdoor2": _nan_episode(
        "2026-11-25T11:00:00+00:00",
        last_alert_at="2026-11-25T11:00:00+00:00",
        next_alert_at="2026-11-25T12:00:00+00:00")}
    alerts = decide_nan_alerts(state, ["outdoor2"], NOW, 30)
    assert len(alerts) == 1
    assert alerts[0][1] == "realert"


def test_decide_nan_never_alerted_is_stuck():
    # Episode first seen during quiet hours: never alerted, so the
    # first alert after quiet hours is "stuck", not "realert".
    state = {"outdoor2": _nan_episode("2026-11-25T11:30:00+00:00")}
    alerts = decide_nan_alerts(state, ["outdoor2"], NOW, 30)
    assert len(alerts) == 1
    assert alerts[0][1] == "stuck"


def test_decide_nan_recovered():
    state = {"outdoor2": _nan_episode(
        "2026-11-25T11:00:00+00:00",
        last_alert_at="2026-11-25T11:00:00+00:00",
        next_alert_at="2026-11-25T12:30:00+00:00")}
    alerts = decide_nan_alerts(state, [], NOW, 30)
    assert len(alerts) == 1
    node_id, kind, title, message = alerts[0]
    assert node_id == "outdoor2"
    assert kind == "recovered"
    assert "1 hour 0 minutes" in message


def test_decide_nan_healthy_no_episode():
    assert decide_nan_alerts(fresh_nan_state(), [], NOW, 30) == []


def test_load_nan_state_missing_file(tmp_path):
    assert load_nan_state(str(tmp_path / "nan_state.json")) == {}