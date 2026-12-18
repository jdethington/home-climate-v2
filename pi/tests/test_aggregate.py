"""Tests for the aggregation jobs (issue #62, Module 3)."""

from datetime import datetime, timezone

from aggregate import last_completed_hour, run_backfill, run_daily, run_hourly, yesterday
from database import Database


def _add_reading(db, node_id, ts, temp_c, location_id, humidity=50.0):
    db.conn.execute(
        """INSERT INTO readings (node_id, ts, temp_c, humidity, batt_v, fw_version, device_id, location_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (node_id, ts, temp_c, humidity, None, "1.1.8", None, location_id),
    )
    db.conn.commit()


def test_last_completed_hour():
    assert last_completed_hour(datetime(2026, 12, 4, 10, 5, tzinfo=timezone.utc)) == "2026-12-04T09:00:00"
    # Just after midnight: the last completed hour is yesterday 23:00.
    assert last_completed_hour(datetime(2026, 12, 4, 0, 5, tzinfo=timezone.utc)) == "2026-12-03T23:00:00"
    # Seconds past the hour: still the previous hour.
    assert last_completed_hour(datetime(2026, 12, 4, 10, 0, 30, tzinfo=timezone.utc)) == "2026-12-04T09:00:00"


def test_yesterday():
    assert yesterday(datetime(2026, 12, 4, 10, 5, tzinfo=timezone.utc)) == "2026-12-03"
    # New Year's Day: yesterday is Dec 31 of the previous year.
    assert yesterday(datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc)) == "2025-12-31"


def test_run_hourly_aggregates_last_completed_hour(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    _add_reading(db, "indoor1", "2026-12-04T09:05:00+00:00", 20.0, 2)
    _add_reading(db, "indoor1", "2026-12-04T09:10:00+00:00", 22.0, 2)
    # A reading in the current (incomplete) hour must NOT be aggregated.
    _add_reading(db, "indoor1", "2026-12-04T10:02:00+00:00", 30.0, 2)
    now = datetime(2026, 12, 4, 10, 5, tzinfo=timezone.utc)
    assert run_hourly(db, now=now) == 1
    row = db.conn.execute(
        "SELECT temp_avg, sample_count FROM readings_hourly WHERE location_id = 2 AND hour = '2026-12-04T09:00:00'"
    ).fetchone()
    assert row == (21.0, 2)
    assert db.conn.execute(
        "SELECT COUNT(*) FROM readings_hourly WHERE hour = '2026-12-04T10:00:00'"
    ).fetchone()[0] == 0
    db.close()


def test_run_daily_aggregates_yesterday_and_prunes(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    _add_reading(db, "indoor1", "2026-12-03T08:00:00+00:00", 18.0, 2)
    _add_reading(db, "indoor1", "2026-12-03T12:00:00+00:00", 24.0, 2)
    # A reading from today (incomplete day) must NOT be aggregated.
    _add_reading(db, "indoor1", "2026-12-04T08:00:00+00:00", 30.0, 2)
    # A reading older than 5 years must be pruned.
    _add_reading(db, "indoor1", "2020-12-01T08:00:00+00:00", 10.0, 2)
    now = datetime(2026, 12, 4, 0, 10, tzinfo=timezone.utc)
    rows, pruned = run_daily(db, now=now)
    assert rows == 1
    assert pruned == 1
    row = db.conn.execute(
        "SELECT temp_high, temp_low, sample_count FROM readings_daily WHERE location_id = 2 AND date = '2026-12-03'"
    ).fetchone()
    assert row == (24.0, 18.0, 2)
    assert db.conn.execute(
        "SELECT COUNT(*) FROM readings_daily WHERE date = '2026-12-04'"
    ).fetchone()[0] == 0
    assert db.conn.execute(
        "SELECT COUNT(*) FROM readings WHERE ts LIKE '2020-%'"
    ).fetchone()[0] == 0
    db.close()


def test_run_backfill(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    _add_reading(db, "indoor1", "2026-12-02T08:05:00+00:00", 20.0, 2)
    _add_reading(db, "indoor1", "2026-12-03T09:05:00+00:00", 21.0, 2)
    hours, days = run_backfill(db)
    assert hours == 2
    assert days == 2
    db.close()
 

def test_run_daily_prunes_old_comparison_snapshots(tmp_path):
    from comparisons import COMPARISONS, ComparisonResult
    from seasonal import Decision

    db = Database(str(tmp_path / "test.db"))
    definition = COMPARISONS[0]
    result = ComparisonResult(
        definition=definition,
        baseline=Decision("CLOSED", None, []),
        candidate=Decision("CLOSED", None, []),
        baseline_indoor=None,
        baseline_outdoor=None,
        candidate_indoor=None,
        candidate_outdoor=None,
    )
    old = datetime(2020, 12, 1, 8, 0, tzinfo=timezone.utc)
    assert db.record_comparison_snapshot(
        definition, result, old, "winter")
    run_daily(db, now=datetime(2026, 12, 4, 0, 10, tzinfo=timezone.utc))
    assert db.get_comparison_snapshots(definition.id) == []
    assert len(db.get_comparison_definitions()) == 1
    db.close()

