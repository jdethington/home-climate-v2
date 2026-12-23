"""Tests for the database schema + migrations (issue #63, Module 1)."""

import pytest
import sqlite3

from database import Database, MIGRATIONS, NODE_LOCATION
from datetime import datetime, timedelta, timezone
from ecobee import EcobeeReading, RemoteSensor
from lacrosse import SENSORS, LaCrosseReading, LaCrosseSensor


def make_v6_db(path, readings):
    """A database as it stood before migration 7: schema version 6
    with the given (node_id, temp_c) readings already stored."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER)")
    for version in sorted(MIGRATIONS):
        if version > 6:
            break
        steps = MIGRATIONS[version]
        if callable(steps):
            steps(conn)
        else:
            for sql in steps:
                conn.execute(sql)
    conn.execute("INSERT INTO schema_version (version) VALUES (6)")
    for node_id, temp_c in readings:
        conn.execute(
            """INSERT INTO readings (node_id, ts, temp_c, humidity, batt_v, fw_version)
                VALUES (?, ?, ?, ?, ?, ?)""",
            (node_id, "2026-12-02T10:00:00+00:00", temp_c, 50.0, None, "1.1.8"),
        )
    conn.commit()
    conn.close()


def make_v7_db(path, devices):
    """A database as it stood before migration 8: schema version 7
    with the given (mac, location_id) devices already stored."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER)")
    for version in sorted(MIGRATIONS):
        if version > 7:
            break
        steps = MIGRATIONS[version]
        if callable(steps):
            steps(conn)
        else:
            for sql in steps:
                conn.execute(sql)
    conn.execute("INSERT INTO schema_version (version) VALUES (7)")
    for mac, location_id in devices:
        conn.execute(
            """INSERT OR REPLACE INTO devices (mac, display_name, location_id, fw_version, sensor_type, active)
                VALUES (?, ?, ?, NULL, NULL, 1)""",
            (mac, "node", location_id),
        )
    conn.commit()
    conn.close()


def _add_reading(db, node_id, ts, temp_c, location_id, humidity=50.0):
    """Insert one reading with an explicit timestamp (tests need
    readings in specific hours/days, not 'now')."""
    db.conn.execute(
        """INSERT INTO readings (node_id, ts, temp_c, humidity, batt_v, fw_version, device_id, location_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (node_id, ts, temp_c, humidity, None, "1.1.8", None, location_id),
    )
    db.conn.commit()


def test_fresh_db_has_locations_devices_and_columns(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    assert db.version == 21
    locations = db.conn.execute(
        "SELECT slug, display_name, type, zone_role FROM locations"
    ).fetchall()
    assert {r[0] for r in locations} == {
        "backdoor", "desk", "pantry", "back_porch", "backyard",
    }
    assert {r[0]: (r[2], r[3]) for r in locations} == {
        "backdoor": ("indoor", "zone1"),
        "desk": ("indoor", "zone1"),
        "pantry": ("indoor", "zone1"),
        "back_porch": ("outdoor", None),
        "backyard": ("outdoor", None),
    }
    devices = db.conn.execute("SELECT mac, display_name FROM devices").fetchall()
    assert devices == [("04:B2:47:97:E4:34", "indoor0")]
    cols = {r[1] for r in db.conn.execute("PRAGMA table_info(readings)")}
    assert "device_id" in cols
    assert "location_id" in cols
    db.close()


def test_backfill_assigns_locations(tmp_path):
    path = str(tmp_path / "test.db")
    make_v6_db(path, [(n, 22.0) for n in NODE_LOCATION])
    db = Database(path)
    assert db.version == 21
    rows = db.conn.execute(
        """SELECT r.node_id, l.slug FROM readings r
            JOIN locations l ON r.location_id = l.id ORDER BY r.node_id"""
    ).fetchall()
    assert rows == [(n, NODE_LOCATION[n]) for n in sorted(NODE_LOCATION)]
    db.close()


def test_backfill_sets_known_device_ids(tmp_path):
    path = str(tmp_path / "test.db")
    make_v6_db(path, [(n, 22.0) for n in NODE_LOCATION])
    db = Database(path)
    rows = db.conn.execute(
        "SELECT node_id, device_id FROM readings ORDER BY node_id"
    ).fetchall()
    assert dict(rows) == {
        "indoor0": "04:B2:47:97:E4:34",
        "indoor1": "04:B2:47:82:E4:EC",
        "indoor2": None,
        "outdoor1": None,
        "outdoor2": None,
    }
    db.close()


def test_backfill_leaves_unknown_nodes_unassigned(tmp_path):
    path = str(tmp_path / "test.db")
    make_v6_db(path, [("indoor9", 22.0), ("node-B204", 22.0)])
    db = Database(path)
    rows = db.conn.execute(
        "SELECT node_id, location_id, device_id FROM readings"
    ).fetchall()
    assert rows == [("indoor9", None, None), ("node-B204", None, None)]
    db.close()


def test_migration_is_idempotent(tmp_path):
    path = str(tmp_path / "test.db")
    make_v6_db(path, [("indoor1", 22.0)])
    db = Database(path)
    db.close()
    # Second open re-runs _migrate; nothing should duplicate or fail.
    db = Database(path)
    assert db.version == 21
    assert db.conn.execute("SELECT COUNT(*) FROM locations").fetchone()[0] == 5
    assert db.conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0] == 1
    assert db.conn.execute(
        "SELECT location_id FROM readings WHERE node_id = 'indoor1'"
    ).fetchone()[0] is not None
    db.close()


def test_get_or_create_device_creates_unassigned(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    device = db.get_or_create_device("AA:BB:CC:DD:EE:FF", "node-EEFF")
    assert device["mac"] == "AA:BB:CC:DD:EE:FF"
    assert device["display_name"] == "node-EEFF"
    assert device["location_id"] is None
    assert device["active"] == 1
    db.close()


def test_get_or_create_device_reactivates_retired(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    db.get_or_create_device("AA:BB:CC:DD:EE:FF", "node-EEFF")
    db.conn.execute("UPDATE devices SET active = 0, location_id = 1 WHERE mac = ?", ("AA:BB:CC:DD:EE:FF",))
    db.conn.commit()
    device = db.get_or_create_device("AA:BB:CC:DD:EE:FF", "node-EEFF")
    assert device["active"] == 1
    assert device["location_id"] is None
    db.close()


def test_resolve_with_mac_assigns_known_node(tmp_path):
    # indoor2's MAC was never seeded (Module 1) — first report with a
    # MAC creates the device and assigns it to the pantry (D5/D7).
    db = Database(str(tmp_path / "test.db"))
    device_id, location_id = db.resolve_reading_identity("indoor2", "AA:BB:CC:DD:EE:02")
    pantry = db.get_location_by_slug("pantry")
    assert device_id == "AA:BB:CC:DD:EE:02"
    assert location_id == pantry["id"]
    device = db.get_device("AA:BB:CC:DD:EE:02")
    assert device["location_id"] == pantry["id"]
    assert device["display_name"] == "indoor2"
    db.close()


def test_resolve_with_mac_leaves_unknown_unassigned(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    device_id, location_id = db.resolve_reading_identity("node-ABCD", "AA:BB:CC:DD:AB:CD")
    assert device_id == "AA:BB:CC:DD:AB:CD"
    assert location_id is None
    assert db.get_device("AA:BB:CC:DD:AB:CD")["location_id"] is None
    db.close()


def test_resolve_without_mac_falls_back_to_node_id(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    device_id, location_id = db.resolve_reading_identity("indoor1", None)
    desk = db.get_location_by_slug("desk")
    assert device_id == "04:B2:47:82:E4:EC"
    assert location_id == desk["id"]
    # Unknown MAC during the transition: device unknown, location known.
    device_id, location_id = db.resolve_reading_identity("outdoor2", None)
    backyard = db.get_location_by_slug("backyard")
    assert device_id is None
    assert location_id == backyard["id"]
    # Unknown node entirely: both None.
    assert db.resolve_reading_identity("indoor9", None) == (None, None)
    db.close()


def test_insert_reading_stores_device_and_location(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    db.insert_reading("indoor2", 22.0, 50.0, None, "1.1.8",
                       device_id="AA:BB:CC:DD:EE:02", location_id=3)
    row = db.conn.execute(
        "SELECT node_id, device_id, location_id FROM readings"
    ).fetchone()
    assert row == ("indoor2", "AA:BB:CC:DD:EE:02", 3)
    db.close()


def test_get_location_by_id(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    loc = db.get_location(2)
    assert loc is not None
    assert loc["slug"] == "desk"
    assert loc["type"] == "indoor"
    assert loc["zone_role"] == "zone1"
    assert db.get_location(999) is None


def test_get_location_sensors(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    db.get_or_create_device("AA:BB:CC:DD:EE:01", "indoor0")
    db.assign_device("AA:BB:CC:DD:EE:01", 1)  # backdoor
    db.insert_reading("indoor0", 22.0, 50.0, None, "gateway",
                      device_id="AA:BB:CC:DD:EE:01", location_id=1)
    db.get_or_create_device("AA:BB:CC:DD:EE:02", "outdoor1")
    db.assign_device("AA:BB:CC:DD:EE:02", 4)  # back_porch
    db.insert_reading("outdoor1", 18.0, 40.0, None, "1.1.8",
                      device_id="AA:BB:CC:DD:EE:02", location_id=4)
    sensors = db.get_location_sensors()
    assert len(sensors) == 2
    backdoor = next(s for s in sensors if s["slug"] == "backdoor")
    assert backdoor["display_name"] == "Back Door"
    assert backdoor["type"] == "indoor"
    assert backdoor["device_mac"] == "AA:BB:CC:DD:EE:01"
    assert backdoor["temp_c"] == 22.0
    porch = next(s for s in sensors if s["slug"] == "back_porch")
    assert porch["type"] == "outdoor"
    assert porch["device_mac"] == "AA:BB:CC:DD:EE:02"


def test_get_location_sensors_excludes_retired(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    db.get_or_create_device("AA:BB:CC:DD:EE:01", "indoor0")
    db.assign_device("AA:BB:CC:DD:EE:01", 1)
    db.insert_reading("indoor0", 22.0, 50.0, None, "gateway",
                      device_id="AA:BB:CC:DD:EE:01", location_id=1)
    assert len(db.get_location_sensors()) == 1
    db.retire_device("AA:BB:CC:DD:EE:01")
    assert db.get_location_sensors() == []


def test_get_unassigned_devices(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    db.get_or_create_device("AA:BB:CC:DD:EE:09", "node-ABCD")
    db.insert_reading("node-ABCD", 21.0, 45.0, None, "1.1.8",
                      device_id="AA:BB:CC:DD:EE:09", location_id=None)
    unassigned = db.get_unassigned_devices()
    assert len(unassigned) == 1
    assert unassigned[0]["mac"] == "AA:BB:CC:DD:EE:09"
    assert unassigned[0]["temp_c"] == 21.0


def test_retire_device(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    db.get_or_create_device("AA:BB:CC:DD:EE:01", "indoor0")
    db.assign_device("AA:BB:CC:DD:EE:01", 1)
    db.retire_device("AA:BB:CC:DD:EE:01")
    device = db.get_device("AA:BB:CC:DD:EE:01")
    assert device["active"] == 0
    assert device["location_id"] is None


def test_get_retired_node_ids(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    db.get_or_create_device("AA:BB:CC:DD:EE:01", "indoor0")
    db.assign_device("AA:BB:CC:DD:EE:01", 1)
    db.insert_reading("indoor0", 22.0, 50.0, None, "gateway",
                      device_id="AA:BB:CC:DD:EE:01", location_id=1)
    db.get_or_create_device("AA:BB:CC:DD:EE:02", "outdoor1")
    db.assign_device("AA:BB:CC:DD:EE:02", 4)
    db.insert_reading("outdoor1", 18.0, 40.0, None, "1.1.8",
                      device_id="AA:BB:CC:DD:EE:02", location_id=4)
    assert db.get_retired_node_ids() == set()
    db.retire_device("AA:BB:CC:DD:EE:01")
    assert db.get_retired_node_ids() == {"indoor0"}


def test_display_number_backfill(tmp_path):
    # A v7 DB with the five real devices: the backfill numbers the
    # four non-gateway ones by location order, the gateway gets none.
    db = make_v7_db(str(tmp_path / "test.db"), [
        ("04:B2:47:97:E4:34", 1),  # gateway -> backdoor
        ("04:B2:47:82:E4:EC", 2),  # indoor1 -> desk
        ("AA:BB:CC:DD:EE:02", 3),  # indoor2 -> pantry
        ("04:B2:47:96:CF:CC", 4),  # outdoor1 -> back_porch
        ("B4:BF:E9:DE:0B:A8", 5),  # outdoor2 -> backyard
    ])
    db = Database(str(tmp_path / "test.db"))  # runs migration 8
    assert db.get_device("04:B2:47:97:E4:34")["display_number"] is None
    assert db.get_device("04:B2:47:82:E4:EC")["display_number"] == 1
    assert db.get_device("AA:BB:CC:DD:EE:02")["display_number"] == 2
    assert db.get_device("04:B2:47:96:CF:CC")["display_number"] == 3
    assert db.get_device("B4:BF:E9:DE:0B:A8")["display_number"] == 4


def test_display_number_assigned_on_create(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    d1 = db.get_or_create_device("AA:BB:CC:DD:EE:01", "indoor1")
    assert d1["display_number"] == 1
    d2 = db.get_or_create_device("AA:BB:CC:DD:EE:02", "outdoor1")
    assert d2["display_number"] == 2
    # The gateway's own device gets no number (D10).
    gw = db.get_or_create_device("04:B2:47:97:E4:34", "indoor0")
    assert gw["display_number"] is None


def test_display_mapping(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    db.get_or_create_device("AA:BB:CC:DD:EE:01", "indoor1")
    db.assign_device("AA:BB:CC:DD:EE:01", 2)  # desk
    db.get_or_create_device("AA:BB:CC:DD:EE:02", "outdoor1")
    db.assign_device("AA:BB:CC:DD:EE:02", 4)  # back_porch
    assert db.get_display_mapping() == [
        {"mac": "AA:BB:CC:DD:EE:01", "number": 1, "type": "indoor"},
        {"mac": "AA:BB:CC:DD:EE:02", "number": 2, "type": "outdoor"},
    ]


def test_retired_device_keeps_display_number(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    db.get_or_create_device("AA:BB:CC:DD:EE:01", "indoor1")
    db.assign_device("AA:BB:CC:DD:EE:01", 2)
    db.retire_device("AA:BB:CC:DD:EE:01")
    # A new device does NOT reuse the retired one's number (D9: the
    # retired device keeps it if it reports again).
    d2 = db.get_or_create_device("AA:BB:CC:DD:EE:02", "outdoor1")
    assert d2["display_number"] == 2
    # And the retired device is not in the mapping.
    assert db.get_display_mapping() == []


def test_migration_9_creates_aggregate_tables(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    assert db.version == 21
    hourly_cols = {
        r[1]: r[2]
        for r in db.conn.execute("PRAGMA table_info(readings_hourly)")
    }
    assert hourly_cols == {
        "location_id": "INTEGER",
        "hour": "TEXT",
        "temp_avg": "REAL",
        "temp_min": "REAL",
        "temp_max": "REAL",
        "humidity_avg": "REAL",
        "sample_count": "INTEGER",
    }
    daily_cols = {
        r[1]: r[2]
        for r in db.conn.execute("PRAGMA table_info(readings_daily)")
    }
    assert daily_cols == {
        "location_id": "INTEGER",
        "date": "TEXT",
        "temp_high": "REAL",
        "temp_low": "REAL",
        "temp_avg": "REAL",
        "humidity_avg": "REAL",
        "sample_count": "INTEGER",
    }
    hourly_sql = db.conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'readings_hourly'"
    ).fetchone()[0]
    assert "PRIMARY KEY (location_id, hour)" in hourly_sql
    daily_sql = db.conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'readings_daily'"
    ).fetchone()[0]
    assert "PRIMARY KEY (location_id, date)" in daily_sql
    db.close()


def test_migration_9_is_idempotent(tmp_path):
    path = str(tmp_path / "test.db")
    db = Database(path)
    assert db.version == 21
    db.close()
    # Second open re-runs _migrate; CREATE TABLE IF NOT EXISTS makes
    # the second pass a no-op.
    db = Database(path)
    assert db.version == 21
    db.close()


def test_aggregate_tables_enforce_pk(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    db.conn.execute(
        """INSERT INTO readings_hourly
           (location_id, hour, temp_avg, temp_min, temp_max, humidity_avg, sample_count)
           VALUES (2, '2026-12-04T10:00:00', 22.0, 21.0, 23.0, 50.0, 12)"""
    )
    db.conn.commit()
    # A plain INSERT with the same (location_id, hour) must fail —
    # the aggregation in Module 2 uses INSERT OR REPLACE against
    # this key, so the PK is what makes a re-run overwrite, not duplicate.
    with pytest.raises(sqlite3.IntegrityError):
        db.conn.execute(
            """INSERT INTO readings_hourly
               (location_id, hour, temp_avg, temp_min, temp_max, humidity_avg, sample_count)
               VALUES (2, '2026-12-04T10:00:00', 22.0, 21.0, 23.0, 50.0, 12)"""
        )
    db.close()


def test_aggregate_hourly(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    # Three valid readings in the 10:00 hour for desk (location 2),
    # plus one NaN reading (excluded), one reading in another hour,
    # and one for another location (both excluded from this hour's
    # desk row, but the other location gets its own row).
    _add_reading(db, "indoor1", "2026-12-04T10:05:00+00:00", 20.0, 2, humidity=40.0)
    _add_reading(db, "indoor1", "2026-12-04T10:10:00+00:00", 22.0, 2, humidity=50.0)
    _add_reading(db, "indoor1", "2026-12-04T10:15:00+00:00", 24.0, 2, humidity=60.0)
    _add_reading(db, "indoor1", "2026-12-04T10:20:00+00:00", None, 2, humidity=None)
    _add_reading(db, "indoor1", "2026-12-04T11:05:00+00:00", 30.0, 2)
    _add_reading(db, "outdoor2", "2026-12-04T10:05:00+00:00", 10.0, 5)
    assert db.aggregate_hourly("2026-12-04T10:00:00") == 2
    row = db.conn.execute(
        "SELECT temp_avg, temp_min, temp_max, humidity_avg, sample_count FROM readings_hourly WHERE location_id = 2 AND hour = '2026-12-04T10:00:00'"
    ).fetchone()
    assert row == (22.0, 20.0, 24.0, 50.0, 3)
    row5 = db.conn.execute(
        "SELECT temp_avg, temp_min, temp_max, humidity_avg, sample_count FROM readings_hourly WHERE location_id = 5 AND hour = '2026-12-04T10:00:00'"
    ).fetchone()
    assert row5 == (10.0, 10.0, 10.0, 50.0, 1)
    # The 11:00 hour was not aggregated.
    assert db.conn.execute(
        "SELECT COUNT(*) FROM readings_hourly WHERE hour = '2026-12-04T11:00:00'"
    ).fetchone()[0] == 0
    db.close()


def test_aggregate_hourly_skips_all_null_hour(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    _add_reading(db, "indoor1", "2026-12-04T12:05:00+00:00", None, 2, humidity=None)
    _add_reading(db, "indoor1", "2026-12-04T12:10:00+00:00", None, 2, humidity=None)
    assert db.aggregate_hourly("2026-12-04T12:00:00") == 0
    assert db.conn.execute("SELECT COUNT(*) FROM readings_hourly").fetchone()[0] == 0
    db.close()


def test_aggregate_hourly_is_idempotent(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    _add_reading(db, "indoor1", "2026-12-04T10:05:00+00:00", 20.0, 2)
    _add_reading(db, "indoor1", "2026-12-04T10:10:00+00:00", 22.0, 2)
    db.aggregate_hourly("2026-12-04T10:00:00")
    db.aggregate_hourly("2026-12-04T10:00:00")
    rows = db.conn.execute(
        "SELECT temp_avg, sample_count FROM readings_hourly WHERE location_id = 2 AND hour = '2026-12-04T10:00:00'"
    ).fetchall()
    assert rows == [(21.0, 2)]
    db.close()


def test_aggregate_daily(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    _add_reading(db, "indoor1", "2026-12-04T08:00:00+00:00", 18.0, 2)
    _add_reading(db, "indoor1", "2026-12-04T12:00:00+00:00", 24.0, 2)
    _add_reading(db, "indoor1", "2026-12-04T18:00:00+00:00", 20.0, 2)
    _add_reading(db, "indoor1", "2026-12-05T08:00:00+00:00", 30.0, 2)
    assert db.aggregate_daily("2026-12-04") == 1
    row = db.conn.execute(
        "SELECT temp_high, temp_low, temp_avg, humidity_avg, sample_count FROM readings_daily WHERE location_id = 2 AND date = '2026-12-04'"
    ).fetchone()
    assert row[0] == 24.0
    assert row[1] == 18.0
    assert row[2] == pytest.approx(20.666666666666668)
    assert row[3] == 50.0
    assert row[4] == 3
    # Dec 5 was not aggregated.
    assert db.conn.execute(
        "SELECT COUNT(*) FROM readings_daily WHERE date = '2026-12-05'"
    ).fetchone()[0] == 0
    db.close()


def test_backfill_aggregates(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    # Two days of readings for desk (location 2), a few hours each.
    _add_reading(db, "indoor1", "2026-12-02T08:05:00+00:00", 20.0, 2)
    _add_reading(db, "indoor1", "2026-12-02T08:10:00+00:00", 22.0, 2)
    _add_reading(db, "indoor1", "2026-12-02T14:05:00+00:00", 24.0, 2)
    _add_reading(db, "indoor1", "2026-12-03T09:05:00+00:00", 21.0, 2)
    hours, days = db.backfill_aggregates()
    assert hours == 3  # Dec 2 08:00, Dec 2 14:00, Dec 3 09:00
    assert days == 2   # Dec 2, Dec 3
    assert db.conn.execute("SELECT COUNT(*) FROM readings_hourly").fetchone()[0] == 3
    assert db.conn.execute("SELECT COUNT(*) FROM readings_daily").fetchone()[0] == 2
    # A second backfill overwrites, never duplicates.
    db.backfill_aggregates()
    assert db.conn.execute("SELECT COUNT(*) FROM readings_hourly").fetchone()[0] == 3
    assert db.conn.execute("SELECT COUNT(*) FROM readings_daily").fetchone()[0] == 2
    db.close()


def test_prune_readings(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    now = datetime.now(timezone.utc)
    old_ts = (now - timedelta(days=6 * 365)).isoformat(timespec="seconds")
    recent_ts = (now - timedelta(days=365)).isoformat(timespec="seconds")
    now_ts = now.isoformat(timespec="seconds")
    _add_reading(db, "indoor1", old_ts, 20.0, 2)
    _add_reading(db, "indoor1", recent_ts, 21.0, 2)
    _add_reading(db, "indoor1", now_ts, 22.0, 2)
    assert db.prune_readings() == 1
    remaining = db.conn.execute(
        "SELECT temp_c FROM readings ORDER BY ts"
    ).fetchall()
    assert [r[0] for r in remaining] == [21.0, 22.0]
    db.close()


def test_get_location_id_for_node(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    _add_reading(db, "indoor1", "2026-12-04T10:05:00+00:00", 20.0, 2)
    _add_reading(db, "indoor1", "2026-12-04T10:10:00+00:00", 22.0, 2)
    assert db.get_location_id_for_node("indoor1") == 2
    assert db.get_location_id_for_node("outdoor9") is None
    db.close()


def test_get_history_1day_buckets(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(hours=1)).isoformat(timespec="seconds")
    older = (now - timedelta(hours=25)).isoformat(timespec="seconds")
    _add_reading(db, "indoor1", recent, 20.0, 2, humidity=40.0)
    _add_reading(db, "indoor1", older, 18.0, 2)
    rows = db.get_history(2, 24)
    assert len(rows) == 144
    assert [row["temp_c"] for row in rows
            if row["temp_c"] is not None] == [20.0]
    assert [row["humidity"] for row in rows
            if row["humidity"] is not None] == [40.0]
    assert "temp_min" not in rows[0]
    db.close()


def test_get_history_hourly(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    now = datetime.now(timezone.utc)
    hour_dt = (now - timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
    hour_str = hour_dt.strftime("%Y-%m-%dT%H:00:00")
    _add_reading(db, "indoor1", (hour_dt + timedelta(minutes=5)).isoformat(timespec="seconds"), 20.0, 2)
    _add_reading(db, "indoor1", (hour_dt + timedelta(minutes=10)).isoformat(timespec="seconds"), 22.0, 2)
    db.aggregate_hourly(hour_str)
    rows = db.get_history(2, 336)  # non-graph range -> hourly aggregate
    assert len(rows) == 1
    assert rows[0]["temp_c"] == 21.0
    assert rows[0]["temp_min"] == 20.0
    assert rows[0]["temp_max"] == 22.0
    assert rows[0]["humidity"] == 50.0
    db.close()


def test_get_history_daily(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    now = datetime.now(timezone.utc)
    day = (now - timedelta(days=10)).date().isoformat()
    _add_reading(db, "indoor1", day + "T08:00:00+00:00", 18.0, 2)
    _add_reading(db, "indoor1", day + "T12:00:00+00:00", 24.0, 2)
    db.aggregate_daily(day)
    rows = db.get_history(2, 8760)  # 1 year -> daily
    assert len(rows) == 1
    assert rows[0]["temp_c"] == pytest.approx(21.0)
    assert rows[0]["temp_high"] == 24.0
    assert rows[0]["temp_low"] == 18.0
    db.close()


def test_get_history_30day_buckets_raw(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    now = datetime.now(timezone.utc)
    hour_dt = (now - timedelta(days=5)).replace(minute=0, second=0, microsecond=0)
    hour_str = hour_dt.strftime("%Y-%m-%dT%H:00:00")
    _add_reading(db, "indoor1", (hour_dt + timedelta(minutes=5)).isoformat(timespec="seconds"), 20.0, 2)
    db.aggregate_hourly(hour_str)
    # The 30-day graph buckets raw readings into 6-hour points;
    # it does not use the temperature/humidity aggregate shape.
    rows = db.get_history(2, 720)
    assert len(rows) == 120
    assert [row["temp_c"] for row in rows
            if row["temp_c"] is not None] == [20.0]
    assert "temp_min" not in rows[0]
    db.close()


def _bucket_start(dt):
    return dt.replace(minute=(dt.minute // 15) * 15, second=0, microsecond=0)


def test_average_series_buckets_by_type(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    base = _bucket_start(datetime.now(timezone.utc))
    t1 = (base + timedelta(minutes=1)).isoformat(timespec="seconds")
    t2 = (base + timedelta(minutes=2)).isoformat(timespec="seconds")
    _add_reading(db, "indoor1", t1, 20.0, 2, humidity=40.0)   # desk
    _add_reading(db, "indoor2", t2, 22.0, 3, humidity=50.0)   # pantry
    _add_reading(db, "outdoor1", t1, 30.0, 4, humidity=20.0)  # back porch
    _add_reading(db, "outdoor2", t2, 32.0, 5, humidity=30.0)  # backyard
    series = db.get_average_series(8)
    assert len(series) == 1
    row = series[0]
    assert row["indoor_temp_c"] == pytest.approx(21.0)
    assert row["outdoor_temp_c"] == pytest.approx(31.0)
    assert row["indoor_humidity"] == pytest.approx(45.0)
    assert row["outdoor_humidity"] == pytest.approx(25.0)
    db.close()


def test_average_series_excludes_null_and_old(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    base = _bucket_start(datetime.now(timezone.utc))
    t1 = (base + timedelta(minutes=1)).isoformat(timespec="seconds")
    _add_reading(db, "indoor1", t1, 20.0, 2, humidity=40.0)
    _add_reading(db, "indoor2", t1, None, 3, humidity=None)  # stuck sensor
    old = (base - timedelta(hours=30)).isoformat(timespec="seconds")
    _add_reading(db, "indoor1", old, 5.0, 2, humidity=90.0)
    series = db.get_average_series(24)
    assert len(series) == 1
    assert series[0]["indoor_temp_c"] == pytest.approx(20.0)
    assert series[0]["outdoor_temp_c"] is None
    db.close()


def test_average_series_empty(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    assert db.get_average_series(24) == []
    db.close()


def test_insert_reading_with_explicit_ts(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    db.insert_reading("indoor1", 21.5, 40.0, None, "1.1.13",
                      ts="2026-12-05T03:00:00+00:00")
    row = db.conn.execute("SELECT ts, temp_c FROM readings").fetchone()
    assert row == ("2026-12-05T03:00:00+00:00", 21.5)


def test_reading_exists_window(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    db.insert_reading("indoor1", 21.5, 40.0, None, "1.1.13",
                      ts="2026-12-05T03:00:00+00:00")
    # Exact and within the +-2 s window count as duplicates;
    # a real next reading 5 min later does not.
    assert db.reading_exists("indoor1", "2026-12-05T03:00:00+00:00")
    assert db.reading_exists("indoor1", "2026-12-05T03:00:02+00:00")
    assert not db.reading_exists("indoor1", "2026-12-05T03:05:00+00:00")
    assert not db.reading_exists("outdoor1", "2026-12-05T03:00:00+00:00")


def _seed_export_db(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    desk = db.get_location_by_slug("desk")["id"]
    porch = db.get_location_by_slug("back_porch")["id"]
    _add_reading(db, "indoor1", "2026-12-01T10:00:00+00:00", 20.0, desk)
    _add_reading(db, "indoor1", "2026-12-02T10:00:00+00:00", 21.0, desk)
    _add_reading(db, "outdoor1", "2026-12-02T10:05:00+00:00", 10.0, porch)
    _add_reading(db, "indoor1", "2026-12-05T10:00:00+00:00", 22.0, desk)
    db.conn.execute(
        "INSERT INTO readings_hourly VALUES (?, ?, ?, ?, ?, ?, ?)",
        (desk, "2026-12-02T10:00:00", 21.0, 20.5, 21.5, 40.0, 12))
    db.conn.execute(
        "INSERT INTO readings_daily VALUES (?, ?, ?, ?, ?, ?, ?)",
        (desk, "2026-12-02", 23.0, 18.0, 20.5, 41.0, 288))
    db.conn.commit()
    return db


def test_export_raw_all_locations(tmp_path):
    db = _seed_export_db(tmp_path)
    rows = list(db.export_rows("raw", None, "2026-12-01", "2026-12-02"))
    assert [r[1] for r in rows] == ["indoor1", "indoor1", "outdoor1"]
    assert rows[0][2] == "desk"
    assert rows[2][2] == "back_porch"
    assert rows[0][3] == 20.0


def test_export_raw_location_filter_and_bounds(tmp_path):
    db = _seed_export_db(tmp_path)
    rows = list(db.export_rows("raw", "desk", "2026-12-02", "2026-12-02"))
    assert len(rows) == 1
    assert rows[0][0] == "2026-12-02T10:00:00+00:00"
    # Inclusive to_date: the Dec 5 reading is in when to is Dec 5,
    # out when to is Dec 4.
    assert len(list(db.export_rows("raw", "desk",
                                   "2026-12-01", "2026-12-05"))) == 3
    assert len(list(db.export_rows("raw", "desk",
                                   "2026-12-01", "2026-12-04"))) == 2


def test_export_hourly_and_daily(tmp_path):
    db = _seed_export_db(tmp_path)
    hourly = list(db.export_rows("hourly", None,
                                 "2026-12-01", "2026-12-31"))
    assert hourly == [("2026-12-02T10:00:00", "desk", 21.0, 20.5,
                       21.5, 40.0, 12)]
    daily = list(db.export_rows("daily", "desk",
                                "2026-12-01", "2026-12-31"))
    assert daily == [("2026-12-02", "desk", 20.5, 23.0, 18.0,
                      41.0, 288)]
    assert list(db.export_rows("daily", "backyard",
                               "2026-12-01", "2026-12-31")) == []


def test_get_locations(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    slugs = [loc["slug"] for loc in db.get_locations()]
    assert slugs == ["back_porch", "backdoor", "backyard", "desk",
                     "pantry"]

# --- Temperature offset in the database (issue #60 Phase 3) ---

def test_temp_offset_seed_and_set(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    gw = "04:B2:47:97:E4:34"
    assert db.get_temp_offset(gw) == 0.0  # unseeded NULL reads 0
    db.seed_temp_offsets({gw: -4.6})
    assert db.get_temp_offset(gw) == -4.6
    assert db.set_temp_offset(gw, 0.0) is True
    db.seed_temp_offsets({gw: -4.6})  # user-set 0.0 survives
    assert db.get_temp_offset(gw) == 0.0
    assert db.set_temp_offset("AA:BB:CC:DD:EE:FF", 1.0) is False
    assert db.get_temp_offset(None) == 0.0
    db.close()


def test_settings_seed_get_set(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.seed_settings({"seasonal": {"rain_chance_limit": 40.0},
                      "ntfy": {"quiet_start": 21}})
    s = db.get_settings()
    assert s["seasonal.rain_chance_limit"] == 40.0
    assert s["ntfy.quiet_start"] == 21
    assert s["ntfy.quiet_end"] == 7
    assert db.set_settings({"seasonal.rain_chance_limit": 60.0,
                            "bogus.key": 1}) == ["seasonal.rain_chance_limit"]
    db.seed_settings({"seasonal": {"rain_chance_limit": 10.0}})
    assert db.get_settings()["seasonal.rain_chance_limit"] == 60.0
    db.close()

def test_plant_settings_choices_and_nights(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    assert db.version == 21
    settings = db.get_settings()
    assert settings["plants.enabled"] is True
    assert settings["plants.sensor_slug"] == "back_porch"
    assert settings["plants.warning_hour"] == 16
    assert settings["plants.update_hour"] == 19
    assert db.get_plant_sensor_choices() == [
        {"slug": "back_porch", "display_name": "Back Porch"},
        {"slug": "backyard", "display_name": "Backyard"},
    ]
    db.record_plant_forecast(
        "2026-12-23", "backyard", "2026-12-23T23:00:00+00:00",
        0.0, [2.0, 1.0, 0.0], -1.1, -1.1,
        warning_level="urgent",
        warning_sent_at="2026-12-23T23:00:00+00:00")
    assert db.record_plant_outcome(
        "2026-12-23", "backyard", -1.7,
        "2026-12-24T13:00:00+00:00", 5.0, 3.0, 2.0,
        "2026-12-24T15:00:00+00:00") is True
    # A forecast refresh never erases the recorded outcome.
    db.record_plant_forecast(
        "2026-12-23", "backyard", "2026-12-24T00:00:00+00:00",
        0.6, [2.2, 1.1, 0.6], -0.5, -1.1)
    nights = db.get_plant_nights("backyard")
    assert len(nights) == 1
    assert nights[0]["forecast_low_c"] == 0.6
    assert nights[0]["forecast_hourly_c"] == [2.2, 1.1, 0.6]
    assert nights[0]["warning_level"] == "urgent"
    assert nights[0]["actual_low_c"] == -1.7
    assert nights[0]["hours_below_freezing"] == 2.0
    assert db.record_plant_outcome(
        "2026-12-24", "backyard", 0.0, None, 0, 0, 0,
        "2026-12-25T15:00:00+00:00") is False
    db.close()

# --- Ecobee nodes, history, and status (issue #65, Module 5D) ---

def _ecobee(name="Home", minutes=0, current=19.6, remotes=None,
            mode="heat"):
    if remotes is None:
        remotes = (RemoteSensor(10, "Kitchen", 19.7, 100.0),
                   RemoteSensor(11, "Aprtment", 20.7))
    return EcobeeReading(
        name=name, mode=mode, running="idle", current_temp_c=current,
        target_temp_c=17.2, heating_threshold_c=17.2,
        cooling_threshold_c=26.7, humidity=38.0, remotes=remotes,
        updated_at=datetime(2026, 12, 15, 21, 23, tzinfo=timezone.utc)
        + timedelta(minutes=minutes),
    )


def test_ecobee_first_sight_nodes_zones_and_nulls(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    stored = db.record_ecobee_reading(_ecobee())
    db.record_ecobee_reading(_ecobee(
        "Hall", current=23.3,
        remotes=(RemoteSensor(12, "My Room", 23.3),)))
    assert [x["node_id"] for x in stored] == [
        "ecobee-home-thermostat", "ecobee-home-10", "ecobee-home-11"]
    sensors = {s["slug"]: s for s in db.get_location_sensors()}
    assert (sensors["ecobee-home-thermostat"]["display_name"],
            sensors["ecobee-home-thermostat"]["type"],
            sensors["ecobee-home-thermostat"]["zone_role"]) == (
                "Home Thermostat", "other", "zone1")
    assert (sensors["ecobee-home-11"]["display_name"],
            sensors["ecobee-home-11"]["type"],
            sensors["ecobee-home-11"]["zone_role"]) == (
                "Aprtment", "indoor", "zone1")
    assert (sensors["ecobee-hall-12"]["display_name"],
            sensors["ecobee-hall-12"]["zone_role"]) == ("My Room", "zone2")
    assert db.get_device("ecobee:Home:10")["sensor_type"] == "ecobee remote"
    assert db.get_device("ecobee:Home:10")["display_number"] is None
    assert db.get_display_mapping() == []
    rows = db.conn.execute(
        """SELECT humidity, batt_v, fw_version, battery_percent FROM readings
            WHERE device_id IN ('ecobee:Home:thermostat', 'ecobee:Home:10')
            ORDER BY device_id DESC""").fetchall()
    assert rows == [(38.0, None, None, None),
                    (None, None, None, 100.0)]
    assert sensors["ecobee-home-10"]["battery_percent"] == 100.0
    # Ordinary readings need no special history, aggregate, or export.
    assert db.aggregate_hourly("2026-12-15T21:00:00") == 5
    kitchen = sensors["ecobee-home-10"]["location_id"]
    assert db.conn.execute(
        "SELECT humidity_avg FROM readings_hourly WHERE location_id = ?",
        (kitchen,)).fetchone() == (None,)
    exported = list(db.export_rows(
        "raw", "ecobee-home-10", "2026-12-15", "2026-12-15"))[0]
    assert (exported[1], exported[5], exported[7]) == (
        "ecobee-home-10", None, 100.0)
    db.close()


def test_ecobee_history_status_and_duplicate_poll(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    assert len(db.record_ecobee_reading(_ecobee())) == 3
    assert db.record_ecobee_reading(_ecobee()) == []
    assert db.conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 3
    db.record_ecobee_reading(_ecobee(minutes=5, current=20.0, mode="cool"))
    assert db.conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 6
    status = db.get_thermostat_statuses()["Home"]
    assert status["updated_at"] == "2026-12-15T21:28:00+00:00"
    assert (status["mode"], status["current_temp_c"],
            status["target_temp_c"], status["heating_threshold_c"]) == (
                "cool", 20.0, 17.2, 17.2)
    assert db.get_last_seen()["ecobee-home-10"] == status["updated_at"]
    assert db.get_nan_streak("ecobee-home-10", 6) == 0
    db.close()


def test_ecobee_polls_preserve_dashboard_edits(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.record_ecobee_reading(_ecobee())
    db.rename_location("ecobee-home-thermostat", "Living Room")
    db.set_location_type("ecobee-home-thermostat", "indoor")
    db.set_zone("ecobee-home-thermostat", "zone2")
    db.set_temp_offset("ecobee:Home:thermostat", 0.5)
    stored = db.record_ecobee_reading(_ecobee(
        minutes=5, current=20.0,
        remotes=(RemoteSensor(10, "Renamed In Ecobee", 19.7),)))
    thermostat = stored[0]
    assert (thermostat["display_name"], thermostat["type"],
            thermostat["zone_role"], thermostat["temp_c"]) == (
                "Living Room", "indoor", "zone2", 20.5)
    assert stored[1]["display_name"] == "Kitchen"
    # Status is what the ecobee reported, without the node offset.
    assert db.get_thermostat_statuses()["Home"]["current_temp_c"] == 20.0
    db.close()


def test_ecobee_missing_current_keeps_status_and_remotes(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    stored = db.record_ecobee_reading(_ecobee(current=None))
    assert [x["kind"] for x in stored] == ["remote", "remote"]
    assert db.get_device("ecobee:Home:thermostat") is not None
    assert db.get_thermostat_statuses()["Home"]["current_temp_c"] is None
    assert "ecobee-home-thermostat" not in db.get_last_seen()
    db.close()


def test_ecobee_retired_and_unassigned_are_not_reset(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.record_ecobee_reading(_ecobee())
    db.retire_device("ecobee:Home:10")
    db.assign_device("ecobee:Home:thermostat", None)
    stored = db.record_ecobee_reading(_ecobee(minutes=5))
    assert [x["node_id"] for x in stored] == [
        "ecobee-home-thermostat", "ecobee-home-11"]
    assert (stored[0]["location_id"], stored[0]["type"]) == (None, None)
    assert db.get_device("ecobee:Home:10")["active"] == 0
    assert db.get_retired_node_ids() == {"ecobee-home-10"}
    assert db.conn.execute(
        "SELECT COUNT(*) FROM readings WHERE device_id = 'ecobee:Home:10'"
    ).fetchone()[0] == 1
    # Removing the node card never stops season/Settings status.
    db.retire_device("ecobee:Home:thermostat")
    db.record_ecobee_reading(_ecobee(minutes=10, mode="off"))
    assert db.get_thermostat_statuses()["Home"]["mode"] == "off"
    db.close()


def test_ecobee_sensor_type_and_no_stale_location_card(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.record_ecobee_reading(_ecobee())
    sensors = {s["slug"]: s for s in db.get_location_sensors()}
    assert sensors["ecobee-home-10"]["sensor_type"] == "ecobee remote"
    assert sensors["ecobee-home-thermostat"]["sensor_type"] == (
        "ecobee thermostat")
    db.assign_device("ecobee:Home:10", None)
    assert "ecobee-home-10" not in {
        s["slug"] for s in db.get_location_sensors()}
    unassigned = {d["mac"]: d for d in db.get_unassigned_devices()}
    assert unassigned["ecobee:Home:10"]["sensor_type"] == "ecobee remote"
    # Forget deletes the device; its old reading must not become a
    # legacy card while waiting for the next poll to recreate it.
    db.forget_device("ecobee:Home:11")
    assert "ecobee-home-11" not in {
        s["slug"] for s in db.get_location_sensors()}
    db.close()


def test_location_card_falls_back_after_newer_node_moves(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    for mac, node in (("AA:BB:CC:DD:EE:01", "indoor1"),
                      ("AA:BB:CC:DD:EE:02", "indoor2")):
        db.get_or_create_device(mac, node)
        db.assign_device(mac, 1)
    db.insert_reading("indoor1", 20.0, 40.0, None, "1.1.13",
                      device_id="AA:BB:CC:DD:EE:01", location_id=1,
                      ts="2026-12-15T21:00:00+00:00")
    db.insert_reading("indoor2", 25.0, 40.0, None, "1.1.13",
                      device_id="AA:BB:CC:DD:EE:02", location_id=1,
                      ts="2026-12-15T21:05:00+00:00")
    db.assign_device("AA:BB:CC:DD:EE:02", None)
    card = next(s for s in db.get_location_sensors()
                if s["slug"] == "backdoor")
    assert (card["node_id"], card["temp_c"]) == ("indoor1", 20.0)
    db.close()

# --- La Crosse nodes and weather storage (issue #68, Module 2A) ---

def _lacrosse(key, readings=(), cloud_id=None, model="Fake Model"):
    definition = next(x for x in SENSORS if x.key == key)
    return LaCrosseSensor(definition, cloud_id or f"fake-private-{key}",
                          model, tuple(readings))


def _lc_time(minutes=0):
    return (datetime.now(timezone.utc).replace(second=0, microsecond=0)
            + timedelta(minutes=minutes))


def test_lacrosse_first_sight_stale_nodes_and_private_identity(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    assert db.record_lacrosse_sensors(
        [_lacrosse(x.key) for x in SENSORS]) == 0
    rows = db.conn.execute(
        """SELECT l.display_name, l.type, l.zone_role, d.mac,
                d.display_number, d.fw_version
            FROM devices d JOIN locations l ON l.id = d.location_id
            WHERE d.mac LIKE 'lacrosse:%' ORDER BY d.mac""").fetchall()
    assert {(r[0], r[1], r[2]) for r in rows} == {
        ("Jacob Desk", "indoor", "zone1"),
        ("Back Porch Weather", "outdoor", None),
        ("Kitchen Weather", "indoor", "zone1"),
        ("Backyard Fence", "outdoor", None),
        ("Backyard Rain", "other", None)}
    assert all(r[3].startswith("lacrosse:") and r[4] is None
               and r[5] is None for r in rows)
    assert db.get_display_mapping() == []
    assert "fake-private" not in str((
        db.get_locations(), db.get_unassigned_devices(),
        [db.get_device(f"lacrosse:{x.key}") for x in SENSORS]))
    db.close()


def test_lacrosse_overlap_merges_partial_fields_once(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    base = _lc_time(-10)
    first = [LaCrosseReading(base + timedelta(seconds=40 * i),
                             wind_speed_kmh=float(i)) for i in range(22)]
    assert db.record_lacrosse_sensors(
        [_lacrosse("backyard-fence", first)]) == 22
    overlap = [
        LaCrosseReading(base, temp_c=20.0, humidity=27.0,
                        wind_speed_kmh=99.0, wind_heading_deg=321.0),
        LaCrosseReading(base + timedelta(minutes=15), temp_c=21.0),
    ]
    assert db.record_lacrosse_sensors(
        [_lacrosse("backyard-fence", overlap)]) == 1
    assert db.record_lacrosse_sensors(
        [_lacrosse("backyard-fence", overlap)]) == 0
    rows = db.conn.execute(
        """SELECT temp_c, humidity, wind_speed_kmh, wind_heading_deg
            FROM readings WHERE node_id = 'lacrosse-backyard-fence'
            ORDER BY ts""").fetchall()
    assert len(rows) == 23
    # Missing fields filled; the stored wind speed was not overwritten.
    assert rows[0] == (20.0, 27.0, 0.0, 321.0)
    db.close()


def test_lacrosse_weather_rain_history_export_and_aggregate(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    now = _lc_time()
    db.record_lacrosse_sensors([
        _lacrosse("kitchen-weather", [LaCrosseReading(
            now, temp_c=18.4, humidity=33.0, pressure_mbar=978.0)]),
        _lacrosse("backyard-rain", [LaCrosseReading(
            now, rain_value=2.54, rain_unit="millimeters")]),
    ])
    kitchen = db.get_location_by_slug("lacrosse-kitchen-weather")
    # Current history never includes La Crosse rows, even at a
    # La Crosse location; the source-separated getter does.
    assert db.get_history(kitchen["id"], 24) == []
    assert db.get_lacrosse_history(
        kitchen["id"], 24)[-1]["pressure_mbar"] == 978.0
    rain = db.get_location_by_slug("lacrosse-backyard-rain")
    row = db.get_lacrosse_history(rain["id"], 24)[-1]
    assert (row["temp_c"], row["rain_value"], row["rain_unit"]) == (
        None, 2.54, "millimeters")
    exported = list(db.export_rows(
        "raw", "lacrosse-backyard-rain",
        now.date().isoformat(), now.date().isoformat()))
    assert exported[0][-2:] == (2.54, "millimeters")
    assert "fake-private" not in str(exported)
    assert db.aggregate_hourly(now.strftime("%Y-%m-%dT%H:00:00")) == 1
    db.close()


def test_lacrosse_stays_out_of_current_average_and_health(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    base = _bucket_start(datetime.now(timezone.utc))
    _add_reading(db, "indoor1",
                 (base + timedelta(minutes=1)).isoformat(timespec="seconds"),
                 20.0, 2, humidity=40.0)
    db.record_lacrosse_sensors([
        _lacrosse("kitchen-weather", [LaCrosseReading(
            base + timedelta(minutes=2), temp_c=30.0, humidity=90.0)]),
        _lacrosse("backyard-rain", [LaCrosseReading(
            base + timedelta(minutes=2), rain_value=1.0,
            rain_unit="millimeters")]),
    ])
    series = db.get_average_series(8)
    assert len(series) == 1
    assert (series[0]["indoor_temp_c"], series[0]["indoor_humidity"]) == (
        20.0, 40.0)
    assert set(db.get_last_seen()) == {"indoor1"}
    db.close()


def test_lacrosse_dashboard_edits_offset_and_unassigned_stand(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.record_lacrosse_sensors([_lacrosse("kitchen-weather")])
    db.rename_location("lacrosse-kitchen-weather", "Kitchen Display")
    db.set_location_type("lacrosse-kitchen-weather", "other")
    db.set_zone("lacrosse-kitchen-weather", "zone2")
    db.set_temp_offset("lacrosse:kitchen-weather", 0.5)
    db.record_lacrosse_sensors([_lacrosse(
        "kitchen-weather", [LaCrosseReading(_lc_time(), temp_c=20.0)],
        cloud_id="fake-private-replacement")])
    loc = db.get_location_by_slug("lacrosse-kitchen-weather")
    assert (loc["display_name"], loc["type"], loc["zone_role"]) == (
        "Kitchen Display", "other", "zone2")
    assert db.conn.execute("SELECT temp_c FROM readings").fetchone() == (20.5,)
    db.assign_device("lacrosse:kitchen-weather", None)
    db.record_lacrosse_sensors([_lacrosse(
        "kitchen-weather",
        [LaCrosseReading(_lc_time(5), temp_c=21.0)])])
    assert db.get_device("lacrosse:kitchen-weather")["location_id"] is None
    assert db.conn.execute(
        "SELECT location_id FROM readings ORDER BY ts DESC LIMIT 1"
    ).fetchone() == (None,)
    db.close()


def test_lacrosse_remove_is_durable_and_forget_recreates(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.record_lacrosse_sensors([_lacrosse(
        "backyard-fence", [LaCrosseReading(_lc_time(), temp_c=20.0)])])
    db.retire_device("lacrosse:backyard-fence")
    assert db.record_lacrosse_sensors([_lacrosse(
        "backyard-fence",
        [LaCrosseReading(_lc_time(5), temp_c=21.0)])]) == 0
    assert db.get_device("lacrosse:backyard-fence")["active"] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 1
    db.forget_device("lacrosse:backyard-fence")
    db.record_lacrosse_sensors([_lacrosse("backyard-fence")])
    device = db.get_device("lacrosse:backyard-fence")
    assert device["active"] == 1
    assert device["location_id"] == db.get_location_by_slug(
        "lacrosse-backyard-fence")["id"]
    db.close()


def test_lacrosse_migration_17_keeps_existing_history(tmp_path):
    path = str(tmp_path / "t.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE schema_version (version INTEGER)")
    for version in sorted(MIGRATIONS):
        if version > 16:
            break
        steps = MIGRATIONS[version]
        if callable(steps):
            steps(conn)
        else:
            for sql in steps:
                conn.execute(sql)
    conn.execute("INSERT INTO schema_version (version) VALUES (16)")
    conn.execute(
        """INSERT INTO readings
            (node_id, ts, temp_c, humidity, location_id)
            VALUES ('indoor1', '2026-12-16T20:00:00+00:00',
                    20.0, 40.0, 2)""")
    conn.commit()
    conn.close()
    db = Database(path)
    assert db.version == 21
    assert db.conn.execute(
        """SELECT node_id, temp_c, pressure_mbar, rain_unit
            FROM readings""").fetchall() == [
                ("indoor1", 20.0, None, None)]
    assert db.conn.execute(
        "SELECT COUNT(*) FROM lacrosse_identities").fetchone()[0] == 0
    db.close()


def test_lacrosse_cards_per_field_latest_and_no_readings(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    old = _lc_time(-60)
    now = _lc_time()
    db.record_lacrosse_sensors([
        _lacrosse(x.key) for x in SENSORS
        if x.key not in ("backyard-fence", "kitchen-weather",
                         "backyard-rain")])
    db.record_lacrosse_sensors([
        _lacrosse("backyard-fence", [
            LaCrosseReading(old, temp_c=20.0, humidity=27.0),
            LaCrosseReading(now, wind_speed_kmh=6.6,
                            wind_heading_deg=321.0)]),
        _lacrosse("kitchen-weather", [LaCrosseReading(
            now, temp_c=18.4, humidity=33.0, pressure_mbar=978.0)]),
        _lacrosse("backyard-rain", [LaCrosseReading(
            now, rain_value=2.54, rain_unit="millimeters")]),
    ])
    cards = {x["sensor_key"]: x for x in db.get_lacrosse_sensors(SENSORS)}
    assert set(cards) == {x.key for x in SENSORS}
    assert cards["jacob-desk"]["ts"] is None
    fence = cards["backyard-fence"]
    assert fence["temp_c"] == 20.0
    assert fence["temp_c_ts"] < fence["wind_speed_kmh_ts"]
    assert fence["ts"] == fence["wind_speed_kmh_ts"]
    assert cards["kitchen-weather"]["pressure_mbar"] == 978.0
    rain = cards["backyard-rain"]
    assert (rain["rain_value"], rain["rain_unit"], rain["temp_c"]) == (
        2.54, "millimeters", None)
    assert "fake-private" not in str(cards)
    db.retire_device("lacrosse:backyard-fence")
    assert "backyard-fence" not in {
        x["sensor_key"] for x in db.get_lacrosse_sensors(SENSORS)}
    db.close()


def test_lacrosse_history_partial_rows_gap_and_empty(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    now = _lc_time()
    db.record_lacrosse_sensors([
        _lacrosse("jacob-desk"),
        _lacrosse("backyard-fence", [
            LaCrosseReading(now - timedelta(hours=3), temp_c=20.0,
                            humidity=27.0),
            LaCrosseReading(now, wind_speed_kmh=6.6,
                            wind_heading_deg=321.0),
        ]),
    ])
    desk = db.get_location_by_slug("lacrosse-jacob-desk")
    assert db.get_lacrosse_history(desk["id"], 24) == []
    fence = db.get_location_by_slug("lacrosse-backyard-fence")
    rows = db.get_lacrosse_history(fence["id"], 24)
    assert len(rows) == 144
    assert [row["temp_c"] for row in rows
            if row["temp_c"] is not None] == [20.0]
    # Empty buckets between the readings stay all-null, so the
    # chart breaks instead of connecting across the gap.
    assert any(all(row[field] is None for field in (
        "temp_c", "humidity", "pressure_mbar", "wind_speed_kmh",
        "wind_speed_avg_kmh", "wind_gust_kmh",
        "wind_heading_deg", "rain_value", "rain_unit"))
        for row in rows)
    assert rows[-1]["temp_c"] is None
    assert rows[-1]["wind_heading_deg"] == 321.0
    assert rows[-1]["wind_speed_avg_kmh"] == 6.6
    assert rows[-1]["wind_gust_kmh"] == 6.6
    db.close()


def test_sensor_history_bucket_rules(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    base = _lc_time(-2)
    db.record_lacrosse_sensors([
        _lacrosse("backyard-fence", [
            LaCrosseReading(
                base, temp_c=20.0, humidity=40.0,
                pressure_mbar=970.0, wind_speed_kmh=5.0,
                wind_heading_deg=350.0, rain_value=1.0,
                rain_unit="millimeters"),
            LaCrosseReading(
                base + timedelta(seconds=60), temp_c=22.0,
                humidity=50.0, pressure_mbar=980.0,
                wind_speed_kmh=15.0, wind_heading_deg=10.0,
                rain_value=2.0, rain_unit="millimeters"),
        ]),
        _lacrosse("kitchen-weather", [
            LaCrosseReading(base, wind_heading_deg=0.0),
            LaCrosseReading(base + timedelta(seconds=60),
                            wind_heading_deg=180.0),
        ]),
    ])
    fence = db.get_location_by_slug("lacrosse-backyard-fence")
    row = db.get_lacrosse_history(fence["id"], 24)[-1]
    # Actual-sample averages; wind gust is the maximum and raw
    # wind/rain keep the last value. Direction wraps through
    # north instead of arithmetic-averaging to 180 degrees.
    assert row["temp_c"] == 21.0
    assert row["humidity"] == 45.0
    assert row["pressure_mbar"] == 975.0
    assert row["wind_speed_kmh"] == 15.0
    assert row["wind_speed_avg_kmh"] == 10.0
    assert row["wind_gust_kmh"] == 15.0
    assert row["wind_heading_deg"] == pytest.approx(0.0, abs=1e-9)
    assert (row["rain_value"], row["rain_unit"]) == (
        2.0, "millimeters")
    kitchen = db.get_location_by_slug("lacrosse-kitchen-weather")
    row = db.get_lacrosse_history(kitchen["id"], 24)[-1]
    # Opposing headings cancel: no invented direction.
    assert row["wind_heading_deg"] is None
    db.close()


def test_sensor_history_ranges_counts_and_wind_scaling(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    now = _lc_time()
    db.record_lacrosse_sensors([_lacrosse("backyard-fence", [
        LaCrosseReading(now - timedelta(days=10), temp_c=10.0),
        LaCrosseReading(now - timedelta(days=2), temp_c=15.0),
        LaCrosseReading(now - timedelta(minutes=2),
                        wind_speed_kmh=4.0),
        LaCrosseReading(now - timedelta(minutes=1),
                        wind_speed_kmh=8.0),
    ])])
    fence = db.get_location_by_slug("lacrosse-backyard-fence")
    expected = {24: 144, 168: 168, 720: 120}
    for hours, count in expected.items():
        rows = db.get_lacrosse_history(fence["id"], hours)
        assert len(rows) == count
        assert rows[-1]["wind_speed_avg_kmh"] == 6.0
        assert rows[-1]["wind_gust_kmh"] == 8.0
    assert [row["temp_c"] for row in
            db.get_lacrosse_history(fence["id"], 24)
            if row["temp_c"] is not None] == []
    assert [row["temp_c"] for row in
            db.get_lacrosse_history(fence["id"], 168)
            if row["temp_c"] is not None] == [15.0]
    assert [row["temp_c"] for row in
            db.get_lacrosse_history(fence["id"], 720)
            if row["temp_c"] is not None] == [10.0, 15.0]
    db.close()


def test_history_metrics_availability_and_battery_history(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    now = datetime.now(timezone.utc)
    recent = now.isoformat(timespec="seconds")
    older = (now - timedelta(hours=25)).isoformat(timespec="seconds")
    db.conn.execute(
        """INSERT INTO readings
           (node_id, ts, temp_c, humidity, batt_v, battery_percent,
            location_id)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        ("indoor1", recent, 20.0, None, 3.7, None, 2))
    db.conn.execute(
        """INSERT INTO readings
           (node_id, ts, temp_c, humidity, batt_v, battery_percent,
            location_id)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        ("indoor1", older, 19.0, 40.0, None, 90.0, 2))
    db.conn.commit()
    # Humidity and battery percent exist, but only outside the
    # 24-hour graph window, so they are not offered.
    assert db.get_history_metrics(
        2, ("temp_c", "humidity", "batt_v", "battery_percent")) == [
            "temp_c", "batt_v"]
    by_range = db.get_history_metrics_by_range(
        2, ("temp_c", "humidity", "batt_v", "battery_percent"))
    assert by_range["24"] == ["temp_c", "batt_v"]
    assert by_range["168"] == [
        "temp_c", "humidity", "batt_v", "battery_percent"]
    assert by_range["720"] == by_range["168"]
    rows = db.get_history(2, 24)
    assert rows[-1]["batt_v"] == 3.7
    db.record_lacrosse_sensors([
        _lacrosse("jacob-desk"),
        _lacrosse("kitchen-weather", [
            LaCrosseReading(_lc_time(), pressure_mbar=978.0)]),
    ])
    cards = {x["sensor_key"]: x
            for x in db.get_lacrosse_sensors(SENSORS)}
    # Cards load first (#68, Module 3D): availability is a
    # separate one-sensor lookup, never part of a card getter.
    assert "history_metrics" not in cards["jacob-desk"]
    assert "history_metrics_by_range" not in cards["jacob-desk"]
    desk_metrics = db.get_history_metrics_by_range(
        cards["jacob-desk"]["location_id"],
        cards["jacob-desk"]["fields"], node_prefix="lacrosse-")
    assert desk_metrics == {"24": [], "168": [], "720": []}
    kitchen_metrics = db.get_history_metrics_by_range(
        cards["kitchen-weather"]["location_id"],
        cards["kitchen-weather"]["fields"], node_prefix="lacrosse-")
    assert kitchen_metrics["24"] == ["pressure_mbar"]
    assert kitchen_metrics["720"] == ["pressure_mbar"]
    db.close()


def test_history_ranges_older_only_and_battery_last(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    now = datetime.now(timezone.utc)
    for age, batt_v, percent in ((timedelta(days=10), 3.5, 80.0),
                                 (timedelta(days=2), 3.7, 90.0)):
        db.conn.execute(
            """INSERT INTO readings
               (node_id, ts, temp_c, humidity, batt_v,
                battery_percent, location_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            ("indoor1", (now - age).isoformat(timespec="seconds"),
             20.0, 40.0, batt_v, percent, 2))
    db.conn.commit()
    fields = ("temp_c", "humidity", "batt_v", "battery_percent")
    by_range = db.get_history_metrics_by_range(2, fields)
    assert by_range["24"] == []
    assert by_range["168"] == list(fields)
    assert by_range["720"] == list(fields)
    assert db.get_history(2, 24) == []
    rows = db.get_history(2, 168)
    assert len(rows) == 168
    assert [row["batt_v"] for row in rows
            if row["batt_v"] is not None] == [3.7]
    assert [row["battery_percent"] for row in rows
            if row["battery_percent"] is not None] == [90.0]
    db.close()


def test_hybrid_loading_indexes_and_single_location_sensor(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    assert db.version == 21
    indexes = {
        row[1] for row in db.conn.execute(
            "PRAGMA index_list(readings)").fetchall()
    }
    assert "idx_readings_device_location_ts" in indexes
    assert "idx_readings_legacy_location_ts" in indexes
    assert db.get_location_sensor("desk") is None
    db.insert_reading(
        "indoor1", 21.0, 45.0, None, "1.1.13", location_id=2)
    sensor = db.get_location_sensor("desk")
    assert sensor["slug"] == "desk"
    assert sensor["temp_c"] == 21.0
    assert "history_metrics" not in sensor
    assert "history_metrics_by_range" not in sensor
    db.close()


def test_comparison_snapshot_bucket_definition_and_prune(tmp_path):
    from comparisons import COMPARISONS, ComparisonResult
    from recommendation import ZoneAverage
    from seasonal import Decision

    db = Database(str(tmp_path / "t.db"))
    assert db.version == 21
    definition = COMPARISONS[0]
    result = ComparisonResult(
        definition=definition,
        baseline=Decision("CLOSED", None, ["baseline reason"]),
        candidate=Decision("OPEN", "warming", ["candidate reason"]),
        baseline_indoor=ZoneAverage(20.0, 40.0, 6.0, 2, 1),
        baseline_outdoor=ZoneAverage(22.0, 30.0, 4.0, 2, 2),
        candidate_indoor=ZoneAverage(19.0, 45.0, 7.0, 3, 2),
        candidate_outdoor=None,
    )
    ts = datetime(2026, 12, 18, 20, 7, 30, tzinfo=timezone.utc)
    assert db.record_comparison_snapshot(
        definition, result, ts, "winter")
    # Same five-minute bucket: no duplicate snapshot.
    assert not db.record_comparison_snapshot(
        definition, result, ts + timedelta(minutes=2), "winter")
    definitions = db.get_comparison_definitions()
    assert [row["id"] for row in definitions] == [definition.id]
    snapshots = db.get_comparison_snapshots(definition.id)
    assert len(snapshots) == 1
    snapshot = snapshots[0]
    assert snapshot["bucket_ts"] == "2026-12-18T20:05:00+00:00"
    assert snapshot["baseline_reasons"] == ["baseline reason"]
    assert snapshot["candidate_state"] == "OPEN"
    assert snapshot["candidate_indoor_sensor_count"] == 3
    assert snapshot["candidate_outdoor_temp_c"] is None
    assert "fake-private" not in str(snapshot)

    old = datetime.now(timezone.utc) - timedelta(days=366 * 6)
    db.conn.execute(
        "UPDATE comparison_snapshots SET ts = ?, bucket_ts = ?",
        (old.isoformat(timespec="seconds"),
         old.isoformat(timespec="seconds")))
    db.conn.commit()
    assert db.prune_comparison_snapshots() == 1
    assert db.get_comparison_snapshots(definition.id) == []
    assert len(db.get_comparison_definitions()) == 1
    db.close()


def test_lacrosse_recommendation_samples_fresh_window_and_exclusions(
        tmp_path):
    db = Database(str(tmp_path / "t.db"))
    now = _lc_time()
    db.record_lacrosse_sensors([
        _lacrosse("jacob-desk"),  # no data: excluded
        _lacrosse("kitchen-weather", [
            LaCrosseReading(now - timedelta(minutes=10),
                            temp_c=18.0, humidity=30.0),
            LaCrosseReading(now - timedelta(minutes=5),
                            temp_c=20.0, humidity=40.0),
            LaCrosseReading(now, temp_c=22.0, humidity=None),
            # Fourth-newest is outside the rolling window.
            LaCrosseReading(now - timedelta(minutes=14),
                            temp_c=0.0, humidity=100.0),
        ]),
        _lacrosse("back-porch-weather", [
            LaCrosseReading(now - timedelta(minutes=16),
                            temp_c=10.0, humidity=50.0),
        ]),
        _lacrosse("backyard-fence", [
            LaCrosseReading(now, temp_c=24.0, humidity=20.0,
                            wind_speed_kmh=30.0),
        ]),
        _lacrosse("backyard-rain", [
            LaCrosseReading(now, rain_value=3.0, rain_unit="millimeters"),
        ]),
    ])
    indoor, outdoor = db.get_lacrosse_recommendation_samples(
        SENSORS, now, max_age_seconds=900, window=3)
    assert [sample.key for sample in indoor] == [
        "lacrosse-kitchen-weather"]
    assert indoor[0].temp_c == 20.0
    assert indoor[0].humidity == 35.0
    assert indoor[0].humidity_temp_c == 19.0
    assert [sample.key for sample in outdoor] == [
        "lacrosse-backyard-fence"]
    assert outdoor[0].temp_c == 24.0

    # Retired and Other/none sensors never enter the candidate.
    db.retire_device("lacrosse:backyard-fence")
    db.set_location_type("lacrosse-kitchen-weather", "other")
    assert db.get_lacrosse_recommendation_samples(
        SENSORS, now) == ((), ())
    db.close()

