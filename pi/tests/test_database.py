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