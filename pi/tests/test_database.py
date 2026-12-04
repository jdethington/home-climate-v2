"""Tests for the database schema + migrations (issue #63, Module 1)."""

import sqlite3

from database import Database, MIGRATIONS, NODE_LOCATION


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


def test_fresh_db_has_locations_devices_and_columns(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    assert db.version == 7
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
    assert db.version == 7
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
    assert db.version == 7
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
