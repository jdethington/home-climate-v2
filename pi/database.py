"""SQLite storage (issue #11): readings, events, latest_recommendation,
nws_alerts, node_status, paired_devices, hidden_nodes, locations, devices. WAL mode.

The database file itself is gitignored (*.db in .gitignore) — only the
schema (this file) lives in the repo. Timestamps are stamped here at
ingestion, in UTC ISO format: never trust a deep-sleep node's clock
(the nodes do not even send one).
"""

import sqlite3
from datetime import datetime, timezone

import json

# Seed data for migration 7 (#63). The five locations (D5) and the
# gateway device. The three ESP-NOW node devices are NOT seeded here —
# their MACs are not recorded anywhere the migration can read, so they
# are created on first report (Module 2, ingestion) from the gateway's
# D6 MAC payload and assigned via NODE_LOCATION below.
LOCATIONS_SEED = [
    # (slug, display_name, type, zone_role)
    ("backdoor", "Back Door", "indoor", "zone1"),
    ("desk", "Desk", "indoor", "zone1"),
    ("pantry", "Pantry", "indoor", "zone1"),
    ("back_porch", "Back Porch", "outdoor", None),
    ("backyard", "Backyard", "outdoor", None),
]

# node_id -> location slug, for backfilling old readings (D5). The
# assumption is named in #63: each node was always where it is now.
NODE_LOCATION = {
    "indoor0": "backdoor",
    "indoor1": "desk",
    "indoor2": "pantry",
    "outdoor1": "back_porch",
    "outdoor2": "backyard",
}

# node_id -> MAC, for the devices whose MAC is known (D1). The other
# three nodes' MACs are not recorded anywhere; their devices are
# created on first report (Module 2).
NODE_MAC = {
    "indoor0": "04:B2:47:97:E4:34",  # gateway
    "indoor1": "04:B2:47:82:E4:EC",
}

GATEWAY_MAC = "04:B2:47:97:E4:34"


def _migrate_7(conn):
    """Issue #63: locations + devices tables, readings gain device_id
    and location_id, seed the five locations + the gateway device, and
    backfill old readings with the location each node has today (D5).
    Idempotent: safe to re-run (the version bump is what marks it done,
    and every step here tolerates a previous partial run).
    """
    conn.execute(
        """CREATE TABLE IF NOT EXISTS locations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL,
            type TEXT NOT NULL,
            zone_role TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS devices (
            mac TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            location_id INTEGER REFERENCES locations(id),
            fw_version TEXT,
            sensor_type TEXT,
            active INTEGER NOT NULL DEFAULT 1
        )"""
    )
    # ALTER TABLE ... ADD COLUMN has no IF NOT EXISTS in SQLite, so
    # check first — otherwise a re-run after a partial failure dies
    # on "duplicate column name".
    cols = {r[1] for r in conn.execute("PRAGMA table_info(readings)")}
    if "device_id" not in cols:
        conn.execute("ALTER TABLE readings ADD COLUMN device_id TEXT")
    if "location_id" not in cols:
        conn.execute("ALTER TABLE readings ADD COLUMN location_id INTEGER")
    # Seed the five locations (D5). INSERT OR IGNORE so a re-run is safe.
    conn.executemany(
        """INSERT OR IGNORE INTO locations (slug, display_name, type, zone_role)
            VALUES (?, ?, ?, ?)""",
        LOCATIONS_SEED,
    )
    # Seed the gateway device (its MAC is known). The other three node
    # devices are created on first report (Module 2).
    conn.execute(
        """INSERT OR IGNORE INTO devices (mac, display_name, location_id, fw_version, sensor_type, active)
            VALUES (?, ?, (SELECT id FROM locations WHERE slug = 'backdoor'), ?, ?, 1)""",
        (GATEWAY_MAC, "indoor0", None, "DHT11"),
    )
    # Backfill old readings with the location each node has today (D5).
    # Only rows not yet stamped, so a re-run is safe. device_id is set
    # where the MAC is known; the other three stay NULL until the node
    # reports with the D6 MAC payload (Module 2).
    for node_id, slug in NODE_LOCATION.items():
        conn.execute(
            """UPDATE readings SET location_id = (SELECT id FROM locations WHERE slug = ?)
                WHERE node_id = ? AND location_id IS NULL""",
            (slug, node_id),
        )
    for node_id, mac in NODE_MAC.items():
        conn.execute(
            "UPDATE readings SET device_id = ? WHERE node_id = ? AND device_id IS NULL",
            (mac, node_id),
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_readings_location_ts ON readings (location_id, ts)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_readings_device_ts ON readings (device_id, ts)"
    )

# Migrations run in order on every startup; each one only runs if the
# stored version is below its number, so re-running is safe.
MIGRATIONS = {
    1: [
        """CREATE TABLE IF NOT EXISTS readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            node_id TEXT NOT NULL,
            ts TEXT NOT NULL,
            temp_c REAL,
            humidity REAL,
            batt_v REAL,
            fw_version TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            type TEXT NOT NULL,
            detail TEXT
        )""",
        # Per-sensor history is the dashboard's main query, so index it.
        "CREATE INDEX IF NOT EXISTS idx_readings_node_ts ON readings (node_id, ts)",
        "CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts)",
    ],

    2: [
        # One row, id = 1: the latest verdict + reasons, rewritten every
        # cycle. The dashboard reads this; the events table keeps only flips.
        """CREATE TABLE IF NOT EXISTS latest_recommendation (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            ts TEXT NOT NULL,
            recommendation TEXT NOT NULL,
            reasons TEXT NOT NULL
        )""",
    ],

    3: [
        # The current active dust-storm alerts, replaced whole on every
        # poll. Empty table = no active alerts. fetched_at shows staleness
        # when a poll fails and the old rows are kept.
        """CREATE TABLE IF NOT EXISTS nws_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event TEXT NOT NULL,
            headline TEXT,
            severity TEXT,
            onset TEXT,
            expires TEXT,
            fetched_at TEXT NOT NULL
        )""",
    ],

    4: [
        # Latest status per node (issue #18): ota_ready + IP for the
        # dashboard's upload link. One row per node, replaced on every
        # status message. ts shows staleness — an ota_ready older than
        # the node's 10-min OTA window is dead.
        """CREATE TABLE IF NOT EXISTS node_status (
            node_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            ip TEXT,
            ts TEXT NOT NULL
        )""",
    ],

    5: [
        # Paired devices awaiting a name (issue #21): one row per device
        # MAC. node_id is empty or provisional ("node-XXXX") until the
        # user names it from the dashboard; the row is deleted once the
        # rename is issued. A re-pair re-creates it.
        """CREATE TABLE IF NOT EXISTS paired_devices (
            mac TEXT PRIMARY KEY,
            node_id TEXT NOT NULL,
            first_seen TEXT NOT NULL
        )""",
    ],

    6: [
        # Nodes the user removed from the dashboard + LED tracking.
        # Their readings are still logged (history intact); a reading
        # from a hidden node un-hides it automatically (re-add).
        """CREATE TABLE IF NOT EXISTS hidden_nodes (
            node_id TEXT PRIMARY KEY,
            hidden_at TEXT NOT NULL
        )""",
    ],

    7: _migrate_7,
}

def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

class Database:
    def __init__(self, path):
        self.conn = sqlite3.connect(path)
        # WAL: readers never block the writer, and a crash mid-write
        # cannot corrupt the file the way a rollback journal can.
        # NORMAL synchronous is the recommended companion to WAL.
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._migrate()

    def _migrate(self):
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER)"
        )
        row = self.conn.execute("SELECT version FROM schema_version").fetchone()
        current = row[0] if row else 0
        for version in sorted(MIGRATIONS):
            if version <= current:
                continue
            steps = MIGRATIONS[version]
            if callable(steps):
                # A function migration (issue #63): it does its own
                # defensive checks, so a re-run after a partial
                # failure is safe.
                steps(self.conn)
            else:
                for sql in steps:
                    self.conn.execute(sql)            
            if row is None:
                self.conn.execute(
                    "INSERT INTO schema_version (version) VALUES (?)", (version,)
                )
                row = (version,)
            else:
                self.conn.execute(
                    "UPDATE schema_version SET version = ?", (version,)
                )
            self.conn.commit()
            current = version

    @property
    def version(self):
        row = self.conn.execute("SELECT version FROM schema_version").fetchone()
        return row[0] if row else 0

    def insert_reading(self, node_id, temp_c, humidity, batt_v, fw_version, device_id=None, location_id=None):
        self.conn.execute(
            """INSERT INTO readings (node_id, ts, temp_c, humidity, batt_v, fw_version, device_id, location_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (node_id, _now_iso(), temp_c, humidity, batt_v, fw_version, device_id, location_id),
        )
        self.conn.commit()

    def insert_event(self, type, detail):
        self.conn.execute(
            """INSERT INTO events (ts, type, detail) VALUES (?, ?, ?)""",
            (_now_iso(), type, detail),
        )
        self.conn.commit()

    def set_latest_recommendation(self, recommendation, reasons):
        self.conn.execute(
            """INSERT OR REPLACE INTO latest_recommendation
            (id, ts, recommendation, reasons) VALUES (1, ?, ?, ?)""",
            (_now_iso(), recommendation, json.dumps(reasons)),
        )
        self.conn.commit()

    def get_latest_recommendation(self):
        row = self.conn.execute(
            "SELECT recommendation, reasons FROM latest_recommendation WHERE id = 1"
        ).fetchone()
        if row is None:
            return "CLOSED", []
        return row[0], json.loads(row[1])

    def set_nws_alerts(self, alerts):
        self.conn.execute("DELETE FROM nws_alerts")
        self.conn.executemany(
            """INSERT INTO nws_alerts (event, headline, severity, onset, expires, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?)""",
            [(a["event"], a["headline"], a["severity"], a["onset"], a["expires"], _now_iso()) for a in alerts],
        )
        self.conn.commit()

    def get_nws_alerts(self):
        rows = self.conn.execute(
            "SELECT event, headline, severity, onset, expires FROM nws_alerts ORDER BY onset"
        ).fetchall()
        return [
            {"event": r[0], "headline": r[1], "severity": r[2], "onset": r[3], "expires": r[4]}
            for r in rows
        ]

    def set_node_status(self, node_id, status, ip):
        self.conn.execute(
            """INSERT OR REPLACE INTO node_status
            (node_id, status, ip, ts) VALUES (?, ?, ?, ?)""",
            (node_id, status, ip, _now_iso()),
        )
        self.conn.commit()

    def get_node_status(self):
        rows = self.conn.execute(
            "SELECT node_id, status, ip, ts FROM node_status ORDER BY node_id"
        ).fetchall()
        return [
            {"node_id": r[0], "status": r[1], "ip": r[2], "ts": r[3]}
            for r in rows
        ]

    def get_last_seen(self):
        """Latest reading timestamp per node: {node_id: ts}."""
        rows = self.conn.execute(
            "SELECT node_id, MAX(ts) FROM readings GROUP BY node_id"
        ).fetchall()
        return {node_id: ts for node_id, ts in rows}

    def get_nan_streak(self, node_id, streak):
        """NULL temp_c readings among the node's last `streak` readings.

        A count equal to `streak` means the sensor has sent NaN for the
        whole streak window (6 readings = 30 min at the 5-min cycle).
        Humidity is NULL whenever temp is (the node sends both as NaN
        together), so checking temp alone is enough.
        """
        row = self.conn.execute(
            """SELECT COUNT(*) FROM (
                SELECT temp_c FROM readings
                WHERE node_id = ? ORDER BY ts DESC LIMIT ?
            ) WHERE temp_c IS NULL""",
            (node_id, streak),
        ).fetchone()
        return row[0]

    def get_location_by_slug(self, slug):
        """A location row as a dict, or None. (issue #63)"""
        row = self.conn.execute(
            "SELECT id, slug, display_name, type, zone_role FROM locations WHERE slug = ?",
            (slug,),
        ).fetchone()
        if row is None:
            return None
        return {"id": row[0], "slug": row[1], "display_name": row[2], "type": row[3], "zone_role": row[4]}

    def get_location(self, location_id):
        """A location row as a dict, or None. (issue #63)"""
        row = self.conn.execute(
            "SELECT id, slug, display_name, type, zone_role FROM locations WHERE id = ?",
            (location_id,),
        ).fetchone()
        if row is None:
            return None
        return {"id": row[0], "slug": row[1], "display_name": row[2], "type": row[3], "zone_role": row[4]}

    def get_device(self, mac):
        """A device row as a dict, or None. (issue #63)"""
        row = self.conn.execute(
            "SELECT mac, display_name, location_id, fw_version, sensor_type, active FROM devices WHERE mac = ?",
            (mac,),
        ).fetchone()
        if row is None:
            return None
        return {"mac": row[0], "display_name": row[1], "location_id": row[2], "fw_version": row[3], "sensor_type": row[4], "active": row[5]}

    def get_or_create_device(self, mac, display_name, sensor_type=None):
        """Look up a device by MAC; create it unassigned if new (issue #63, D7).

        A new device is active with no location until it is assigned. If the
        device exists but was retired (active = 0) and reports again, it
        comes back active and unassigned (D9).
        """
        device = self.get_device(mac)
        if device is None:
            self.conn.execute(
                """INSERT INTO devices (mac, display_name, location_id, fw_version, sensor_type, active)
                    VALUES (?, ?, NULL, NULL, ?, 1)""",
                (mac, display_name, sensor_type),
            )
            self.conn.commit()
            return self.get_device(mac)
        if not device["active"]:
            self.conn.execute(
                "UPDATE devices SET active = 1, location_id = NULL WHERE mac = ?",
                (mac,),
            )
            self.conn.commit()
            return self.get_device(mac)
        return device

    def assign_device(self, mac, location_id):
        """Assign a device to a location (issue #63). location_id may be
        None to unassign it."""
        self.conn.execute(
            "UPDATE devices SET location_id = ? WHERE mac = ?",
            (location_id, mac),
        )
        self.conn.commit()

    def resolve_reading_identity(self, node_id, mac):
        """Resolve a reading to (device_id, location_id) (issue #63).

        device_id is the MAC; location_id is the location's integer id.
        - mac present (gateway flashed with D6, Module 3): the device is
        looked up or created (D7). If it is unassigned and the node_id
        is one of the five known nodes, it is assigned to that node's
        location from the D5 map — this is how the three nodes whose
        MACs were never seeded get their locations on first report.
        - mac absent (gateway not yet flashed): fall back to the node_id.
        device_id is the known MAC or None; location_id comes from the
        D5 map, or None for an unknown node.
        """
        if mac:
            device = self.get_or_create_device(mac, node_id)
            location_id = device["location_id"]
            if location_id is None and node_id in NODE_LOCATION:
                loc = self.get_location_by_slug(NODE_LOCATION[node_id])
                if loc is not None:
                    self.assign_device(mac, loc["id"])
                    location_id = loc["id"]
            return mac, location_id
        location_id = None
        if node_id in NODE_LOCATION:
            loc = self.get_location_by_slug(NODE_LOCATION[node_id])
            if loc is not None:
                location_id = loc["id"]
        return NODE_MAC.get(node_id), location_id

    def record_pairing(self, mac, node_id):
        self.conn.execute(
            """INSERT INTO paired_devices (mac, node_id, first_seen)
            VALUES (?, ?, ?)
            ON CONFLICT(mac) DO UPDATE SET node_id = excluded.node_id""",
            (mac, node_id, _now_iso()),
        )
        self.conn.commit()

    def get_unnamed_devices(self):
        # Un-named = empty node_id, or a provisional "node-XXXX" id
        # (generated from the MAC — module 4). Named nodes never appear.
        rows = self.conn.execute(
            """SELECT mac, node_id, first_seen FROM paired_devices
            WHERE node_id = '' OR node_id LIKE 'node-%' ORDER BY first_seen"""
        ).fetchall()
        return [
            {"mac": r[0], "node_id": r[1], "first_seen": r[2]}
            for r in rows
        ]

    def mark_device_named(self, mac):
        self.conn.execute("DELETE FROM paired_devices WHERE mac = ?", (mac,))
        self.conn.commit()

    def hide_node(self, node_id):
        self.conn.execute(
            "INSERT OR REPLACE INTO hidden_nodes (node_id, hidden_at) VALUES (?, ?)",
            (node_id, _now_iso()),
        )
        self.conn.commit()

    def unhide_node(self, node_id):
        self.conn.execute("DELETE FROM hidden_nodes WHERE node_id = ?", (node_id,))
        self.conn.commit()

    def is_hidden(self, node_id):
        row = self.conn.execute(
            "SELECT 1 FROM hidden_nodes WHERE node_id = ?", (node_id,)
        ).fetchone()
        return row is not None

    def get_hidden_nodes(self):
        rows = self.conn.execute("SELECT node_id FROM hidden_nodes").fetchall()
        return {r[0] for r in rows}

    def clear_node_status(self, node_id):
        # A node sending readings is definitively out of OTA mode.
        self.conn.execute(
            "DELETE FROM node_status WHERE node_id = ?", (node_id,)
        )
        self.conn.commit()

    def close(self):
        self.conn.close()
        