"""SQLite storage (issue #11): readings, events, latest_recommendation,
nws_alerts, node_status, paired_devices, hidden_nodes, locations, devices,
thermostat_status, lacrosse_identities, comparison snapshots.
WAL mode.

The database file itself is gitignored (*.db in .gitignore) — only the
schema (this file) lives in the repo. Timestamps are stamped here at
ingestion, in UTC ISO format: never trust a deep-sleep node's clock
(the nodes do not even send one).
"""

import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone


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

# CSV export columns per resolution (issue #61, D2). The dashboard
# writes these as the header row; export_rows yields tuples in this
# order.
EXPORT_COLUMNS = {
    "raw": ["ts", "node_id", "location", "temp_c", "humidity",
            "batt_v", "fw_version", "battery_percent",
            "pressure_mbar", "wind_speed_kmh", "wind_heading_deg",
            "rain_value", "rain_unit"],
    "hourly": ["hour", "location", "temp_avg", "temp_min", "temp_max",
               "humidity_avg", "sample_count"],
    "daily": ["date", "location", "temp_avg", "temp_high", "temp_low",
              "humidity_avg", "sample_count"],
}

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

# HomeKit does not report a heating/cooling zone. A remote inherits
# the zone of the thermostat it is paired with (issue #65); this is
# only the first-sight default, so a later dashboard change stands.
ECOBEE_ZONES = {"Home": "zone1", "Hall": "zone2"}

# Individual-sensor graph ranges (#68, Module 3C): hours -> bucket
# width in seconds. The counts are exact: 144, 168, and 120.
HISTORY_BUCKET_SECONDS = {24: 600, 168: 3600, 720: 21600}

# Editable system settings (issue #60 Phase 3): dotted key ->
# default. Seeded from config.yaml, stored as JSON, applied live.
SETTING_DEFAULTS = {
    "seasonal.season": "auto",
    "seasonal.use_thermostat_mode": False,
    "seasonal.overriding_thermostat": "Home",
    "seasonal.forecast_winter_high_c": (75 - 32) * 5 / 9,
    "seasonal.forecast_summer_high_c": (90 - 32) * 5 / 9,
    "seasonal.forecast_summer_low_c": (70 - 32) * 5 / 9,
    "seasonal.open_difference_c": 5 / 9,
    "seasonal.winter_heating_setpoint_c": (68 - 32) * 5 / 9,
    "seasonal.winter_comfort_high_c": (75 - 32) * 5 / 9,
    "seasonal.summer_cooling_setpoint_c": (75 - 32) * 5 / 9,
    "seasonal.summer_comfort_low_c": (72 - 32) * 5 / 9,
    "seasonal.cooling_dewpoint_difference_c": 0.0,
    "seasonal.warming_dewpoint_high_c": (60 - 32) * 5 / 9,
    "seasonal.rain_chance_limit": 50.0,
    "data_quality.suspect_indoor_c": 4.0,
    "data_quality.suspect_outdoor_c": 8.0,
    "data_quality.suspect_nws_c": 10.0,
    "data_quality.suspect_stuck_hours": 12,
    "data_quality.suspect_stuck_c": 0.2,
    "ntfy.enabled": True,
    "ntfy.quiet_start": 22,
    "ntfy.quiet_end": 7,
    "plants.enabled": True,
    "plants.sensor_slug": "back_porch",
    "plants.warn_temp_c": (40 - 32) * 5 / 9,
    "plants.urgent_temp_c": (36 - 32) * 5 / 9,
    "plants.warning_hour": 16,
    "plants.update_hour": 19,
    "plants.correction_mode": "auto",
    "plants.manual_correction_c": 0.0 * 5 / 9,
    "plants.warning_sensor_slug": "backyard",
    "plants.warning_basis": "sensor",
    "plants.starting_correction_c": 0.0,
    "recommendation.use_nodes": True,
    "recommendation.use_ecobee": True,
    "recommendation.use_lacrosse": True,
    "comparison.a_nodes": True,
    "comparison.a_ecobee": True,
    "comparison.a_lacrosse": False,
    "comparison.b_nodes": True,
    "comparison.b_ecobee": True,
    "comparison.b_lacrosse": True,
    "comparison.mode": "group",
    "comparison.a_sensors": "",
    "comparison.b_sensors": "",
}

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

def _migrate_8(conn):
    # D10 (#63): a Pi-assigned display number per device, so the
    # gateway can blink it when the device goes stale. The gateway's
    # own device gets no number — its sensor never blinks one.
    cols = [r[1] for r in conn.execute("PRAGMA table_info(devices)").fetchall()]
    if "display_number" not in cols:
        conn.execute("ALTER TABLE devices ADD COLUMN display_number INTEGER")
    # Backfill: number the non-gateway devices by location order
    # (desk=1, pantry=2, back_porch=3, backyard=4). A device with no
    # location gets its number when it is created (see
    # get_or_create_device), not here.
    rows = conn.execute(
        "SELECT mac FROM devices WHERE mac != ? AND location_id IS NOT NULL ORDER BY location_id",
        (GATEWAY_MAC,),
    ).fetchall()
    for i, (mac,) in enumerate(rows, start=1):
        conn.execute(
            "UPDATE devices SET display_number = ? WHERE mac = ? AND display_number IS NULL",
            (i, mac),
        )

def _migrate_10(conn):
    # Issue #60 Phase 3: per-device temperature offset moves from
    # config.yaml into the database so the settings modal can edit
    # it. NULL means "not seeded yet" — main.py seeds NULLs from
    # the old config calibration on startup, so a user-set 0.0 is
    # never overwritten.
    cols = [r[1] for r in conn.execute("PRAGMA table_info(devices)").fetchall()]
    if "temp_offset_c" not in cols:
        conn.execute("ALTER TABLE devices ADD COLUMN temp_offset_c REAL")

def _migrate_17(conn):
    # La Crosse weather fields (issue #68). They live on the ordinary
    # reading row so history and raw export keep one timestamped
    # record per sensor, including partial-field timestamps and rain
    # rows with no temperature. Rain keeps the cloud's raw value and
    # reported unit; its unit was still unproved when this was built.
    # A function migration, so a partial run can be repeated safely.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(readings)")}
    for name, kind in (("pressure_mbar", "REAL"),
                       ("wind_speed_kmh", "REAL"),
                       ("wind_heading_deg", "REAL"),
                       ("rain_value", "REAL"),
                       ("rain_unit", "TEXT")):
        if name not in cols:
            conn.execute(f"ALTER TABLE readings ADD COLUMN {name} {kind}")
    # Private cloud identity, deliberately apart from devices:
    # devices.mac is returned by admin getters, so La Crosse devices
    # use synthetic lacrosse:<key> IDs there. No getter, export, or
    # log selects this table.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS lacrosse_identities (
            sensor_key TEXT PRIMARY KEY,
            cloud_device_id TEXT NOT NULL UNIQUE
        )"""
    )
    # Overlapping cloud polls must not duplicate a timestamp.
    # Partial, because old ESP32 history is not promised unique.
    conn.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_readings_lacrosse_ts
            ON readings (device_id, ts)
            WHERE device_id LIKE 'lacrosse:%'"""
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

    8: _migrate_8,

    9: [
        # Data retention (issue #62): per-location aggregate tables.
        # Hourly averages and daily high/low/averages live forever;
        # raw readings are pruned after 5 years by the daily job.
        """CREATE TABLE IF NOT EXISTS readings_hourly (
            location_id INTEGER NOT NULL,
            hour TEXT NOT NULL,
            temp_avg REAL,
            temp_min REAL,
            temp_max REAL,
            humidity_avg REAL,
            sample_count INTEGER NOT NULL,
            PRIMARY KEY (location_id, hour)
        )""",
        """CREATE TABLE IF NOT EXISTS readings_daily (
            location_id INTEGER NOT NULL,
            date TEXT NOT NULL,
            temp_high REAL,
            temp_low REAL,
            temp_avg REAL,
            humidity_avg REAL,
            sample_count INTEGER NOT NULL,
            PRIMARY KEY (location_id, date)
        )""",
    ],

    10: _migrate_10,

    11: [
        """CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""",
    ],

    12: [
        # Node updates requested while the gateway itself is updating
        # (issue #57). The gateway cannot receive commands then, so
        # the Pi holds one request per node until indoor0 reports the
        # target gateway firmware.
        """CREATE TABLE IF NOT EXISTS pending_node_updates (
            node_id TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            node_version TEXT NOT NULL,
            gateway_version TEXT NOT NULL,
            requested_at TEXT NOT NULL
        )""",
    ],

    13: [
        # Seasonal display data (issue #65): season, direction,
        # predicted windows, and forecast summary as one JSON object.
        # The verdict and reasons keep their own columns because the
        # gateway and existing dashboard already use them directly.
        "ALTER TABLE latest_recommendation ADD COLUMN details TEXT NOT NULL DEFAULT '{}'",
    ],

    14: [
        # Seasonal settings replace the old cooling-only margins (#65).
        """DELETE FROM settings WHERE key IN (
            'recommendation.open_margin_c',
            'recommendation.hold_margin_c',
            'recommendation.dewpoint_margin_c'
        )""",
    ],

    15: [
        # Latest read-only ecobee status (issue #65), one row per
        # thermostat. History lives in readings like every other
        # node; this table is how the separate dashboard process
        # will see mode and setpoints. No pairing data is stored.
        """CREATE TABLE IF NOT EXISTS thermostat_status (
            alias TEXT PRIMARY KEY,
            updated_at TEXT NOT NULL,
            mode TEXT NOT NULL,
            running TEXT,
            current_temp_c REAL,
            target_temp_c REAL,
            heating_threshold_c REAL,
            cooling_threshold_c REAL,
            humidity REAL
        )""",
    ],

    16: [
        # Ecobee remotes report battery percentage, not voltage
        # (issue #65). Keep it out of batt_v so ESP32 voltage and
        # HomeKit percentage can never be averaged or displayed as
        # the same measurement.
        "ALTER TABLE readings ADD COLUMN battery_percent REAL",
    ],

    17: _migrate_17,

    18: [
        # Hybrid dashboard loading (#68, Module 3D): latest-card
        # lookups must not scan a device's or location's history
        # when it moved, was unassigned, or has no legacy rows.
        """CREATE INDEX IF NOT EXISTS
            idx_readings_device_location_ts
            ON readings (device_id, location_id, ts)""",
        """CREATE INDEX IF NOT EXISTS
            idx_readings_legacy_location_ts
            ON readings (location_id, ts)
            WHERE device_id IS NULL""",
    ],

    19: [
        # Reusable recommendation comparisons (#68, Module 4).
        # Definitions are code-owned; this table preserves their
        # labels beside history. Changed rules get a new ID, so
        # an existing ID is never redefined by a later release.
        """CREATE TABLE IF NOT EXISTS comparison_definitions (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            baseline_label TEXT NOT NULL,
            candidate_label TEXT NOT NULL,
            candidate_kind TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""",
        # One row per comparison per five-minute bucket. Reasons
        # and averages are stored, not recomputed, because the
        # Comparisons page must explain disagreements as they
        # were judged then, even after settings change.
        """CREATE TABLE IF NOT EXISTS comparison_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            comparison_id TEXT NOT NULL
                REFERENCES comparison_definitions(id),
            ts TEXT NOT NULL,
            bucket_ts TEXT NOT NULL,
            season TEXT,
            baseline_state TEXT NOT NULL,
            baseline_direction TEXT,
            baseline_reasons TEXT NOT NULL,
            candidate_state TEXT NOT NULL,
            candidate_direction TEXT,
            candidate_reasons TEXT NOT NULL,
            baseline_indoor_temp_c REAL,
            baseline_indoor_humidity REAL,
            baseline_indoor_dewpoint_c REAL,
            baseline_indoor_sensor_count INTEGER NOT NULL,
            baseline_outdoor_temp_c REAL,
            baseline_outdoor_humidity REAL,
            baseline_outdoor_dewpoint_c REAL,
            baseline_outdoor_sensor_count INTEGER NOT NULL,
            candidate_indoor_temp_c REAL,
            candidate_indoor_humidity REAL,
            candidate_indoor_dewpoint_c REAL,
            candidate_indoor_sensor_count INTEGER NOT NULL,
            candidate_outdoor_temp_c REAL,
            candidate_outdoor_humidity REAL,
            candidate_outdoor_dewpoint_c REAL,
            candidate_outdoor_sensor_count INTEGER NOT NULL,
            UNIQUE (comparison_id, bucket_ts)
        )""",
        """CREATE INDEX IF NOT EXISTS
            idx_comparison_snapshots_id_ts
            ON comparison_snapshots (comparison_id, ts)""",
    ],
    
    20: [
        # Plant freeze warnings (issue #94). One row per local
        # night and assigned sensor location. The forecast is
        # stored as judged before the night; the actual outcome
        # is filled in after the night so the yard correction
        # can be learned from forecast-versus-actual lows.
        """CREATE TABLE IF NOT EXISTS plant_nights (
            night_date TEXT NOT NULL,
            sensor_slug TEXT NOT NULL,
            forecast_fetched_at TEXT,
            forecast_low_c REAL,
            forecast_hourly_c TEXT NOT NULL DEFAULT '[]',
            predicted_low_c REAL,
            yard_correction_c REAL,
            warning_level TEXT,
            warning_sent_at TEXT,
            actual_low_c REAL,
            actual_low_at TEXT,
            hours_below_warn REAL,
            hours_below_urgent REAL,
            hours_below_freezing REAL,
            outcome_recorded_at TEXT,
            PRIMARY KEY (night_date, sensor_slug)
        )""",
        """CREATE INDEX IF NOT EXISTS idx_plant_nights_sensor_date
            ON plant_nights (sensor_slug, night_date)""",
    ],

    21: [
        # Plant tracking split: sensor_slug is the plant sensor;
        # warnings judge a non-plant sensor or outdoor average.
        "ALTER TABLE plant_nights ADD COLUMN warning_sensor_slug TEXT",
        "ALTER TABLE plant_nights ADD COLUMN warning_basis TEXT",
        "ALTER TABLE plant_nights ADD COLUMN plant_actual_low_c REAL",
        "ALTER TABLE plant_nights ADD COLUMN warning_actual_low_c REAL",
        "ALTER TABLE plant_nights ADD COLUMN average_actual_low_c REAL",
    ],

    22: [
        # NWS forecast collection: every hourly fetch kept, so
        # forecast-versus-local highs/lows can be judged later.
        """CREATE TABLE IF NOT EXISTS nws_forecast_periods (
            fetched_at TEXT NOT NULL,
            period_start TEXT NOT NULL,
            period_end TEXT NOT NULL,
            temp_c REAL NOT NULL,
            dewpoint_c REAL,
            rain_chance REAL,
            PRIMARY KEY (fetched_at, period_start)
        )""",
        """CREATE INDEX IF NOT EXISTS idx_nws_forecast_start
            ON nws_forecast_periods (period_start)""",
    ],

    23: [
        # Comparison snapshots tagged by mode, so Group and
        # Individual histories never mix.
        "ALTER TABLE comparison_snapshots ADD COLUMN mode TEXT NOT NULL DEFAULT 'group'",
    ],

}

def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def _utc_iso(value):
    """A datetime as UTC ISO seconds, the readings timestamp format."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")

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

    def insert_reading(self, node_id, temp_c, humidity, batt_v, fw_version, device_id=None, location_id=None, ts=None, battery_percent=None):
        # ts: explicit timestamp for backfilled readings (issue #82);
        # None stamps arrival time, as before.
        self.conn.execute(
            """INSERT INTO readings (node_id, ts, temp_c, humidity, batt_v, fw_version, device_id, location_id, battery_percent)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (node_id, ts or _now_iso(), temp_c, humidity, batt_v, fw_version, device_id, location_id, battery_percent),
        )
        self.conn.commit()

    def reading_exists(self, node_id, ts, device_id=None, window_s=2):
        """True if a reading is already stored at (about) this
        timestamp (issue #82 dedup). A drain interrupted after the
        broker received a reading retries it later; the recomputed
        timestamp lands within a second or two of the original, not
        exactly on it, hence the window. Real readings are 5 min
        apart, so the window cannot false-positive. Keyed by device
        when known, else node_id."""
        center = datetime.fromisoformat(ts)
        low = (center - timedelta(seconds=window_s)).isoformat(timespec="seconds")
        high = (center + timedelta(seconds=window_s)).isoformat(timespec="seconds")
        if device_id is not None:
            row = self.conn.execute(
                "SELECT 1 FROM readings WHERE device_id = ? AND ts BETWEEN ? AND ? LIMIT 1",
                (device_id, low, high),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT 1 FROM readings WHERE node_id = ? AND ts BETWEEN ? AND ? LIMIT 1",
                (node_id, low, high),
            ).fetchone()
        return row is not None

    def insert_event(self, type, detail):
        self.conn.execute(
            """INSERT INTO events (ts, type, detail) VALUES (?, ?, ?)""",
            (_now_iso(), type, detail),
        )
        self.conn.commit()

    def set_latest_recommendation(self, recommendation, reasons, details=None):
        self.conn.execute(
            """INSERT OR REPLACE INTO latest_recommendation
            (id, ts, recommendation, reasons, details)
            VALUES (1, ?, ?, ?, ?)""",
            (_now_iso(), recommendation, json.dumps(reasons),
            json.dumps(details or {})),
        )
        self.conn.commit()

    def get_latest_recommendation_details(self):
        row = self.conn.execute(
            "SELECT details FROM latest_recommendation WHERE id = 1"
        ).fetchone()
        if row is None:
            return {}
        try:
            details = json.loads(row[0])
        except (TypeError, ValueError):
            return {}
        return details if isinstance(details, dict) else {}

    def get_latest_recommendation(self):
        row = self.conn.execute(
            "SELECT recommendation, reasons FROM latest_recommendation WHERE id = 1"
        ).fetchone()
        if row is None:
            return "CLOSED", []
        return row[0], json.loads(row[1])

    def ensure_comparison_definition(self, definition):
        """Store a code-owned comparison definition once (#68).

        INSERT OR IGNORE is intentional: changing the rules or
        labels under an existing ID would rewrite history's
        meaning. Changed rules must use a new comparison ID.
        """
        self.conn.execute(
            """INSERT OR IGNORE INTO comparison_definitions
                (id, title, description, baseline_label,
                candidate_label, candidate_kind, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                definition.id,
                definition.title,
                definition.description,
                definition.baseline_label,
                definition.candidate_label,
                definition.candidate_kind,
                _now_iso(),
            ),
        )
        self.conn.commit()

    def record_comparison_snapshot(self, definition, result, ts, season, mode="group"):
        """Store one five-minute comparison snapshot (#68).

        ``ts`` is the actual judgment time; ``bucket_ts`` is its
        five-minute floor. The unique bucket makes repeated
        publishes in one bucket harmless. Returns True only when
        a row was inserted. This never writes the official
        recommendation, events, or alerts.
        """
        self.ensure_comparison_definition(definition)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        ts = ts.astimezone(timezone.utc)
        bucket = ts.replace(
            minute=(ts.minute // 5) * 5, second=0, microsecond=0)

        def zone_values(zone):
            if zone is None:
                return (None, None, None, 0)
            return (
                zone.temp_c,
                zone.humidity,
                zone.dewpoint_c,
                zone.sensor_count,
            )

        values = (
            definition.id,
            _utc_iso(ts),
            _utc_iso(bucket),
            season,
            mode,
            result.baseline.state,
            result.baseline.direction,
            json.dumps(result.baseline.reasons),
            result.candidate.state,
            result.candidate.direction,
            json.dumps(result.candidate.reasons),
            *zone_values(result.baseline_indoor),
            *zone_values(result.baseline_outdoor),
            *zone_values(result.candidate_indoor),
            *zone_values(result.candidate_outdoor),
        )
        cur = self.conn.execute(
            """INSERT OR IGNORE INTO comparison_snapshots (
                    comparison_id, ts, bucket_ts, season,
                    mode, baseline_state, baseline_direction, baseline_reasons,
                    candidate_state, candidate_direction, candidate_reasons,
                    baseline_indoor_temp_c, baseline_indoor_humidity,
                    baseline_indoor_dewpoint_c,
                    baseline_indoor_sensor_count,
                    baseline_outdoor_temp_c, baseline_outdoor_humidity,
                    baseline_outdoor_dewpoint_c,
                    baseline_outdoor_sensor_count,
                    candidate_indoor_temp_c, candidate_indoor_humidity,
                    candidate_indoor_dewpoint_c,
                    candidate_indoor_sensor_count,
                    candidate_outdoor_temp_c, candidate_outdoor_humidity,
                    candidate_outdoor_dewpoint_c,
                    candidate_outdoor_sensor_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            values,
        )
        self.conn.commit()
        return cur.rowcount == 1

    def get_comparison_definitions(self):
        """Stored comparison definitions, oldest first (#68)."""
        rows = self.conn.execute(
            """SELECT id, title, description, baseline_label,
                    candidate_label, candidate_kind, created_at
                FROM comparison_definitions
                ORDER BY created_at, id"""
        ).fetchall()
        keys = (
            "id", "title", "description", "baseline_label",
            "candidate_label", "candidate_kind", "created_at",
        )
        return [dict(zip(keys, row)) for row in rows]

    def get_comparison_snapshots(
            self, comparison_id, since=None, until=None, limit=10000):
        """Snapshots for the future Comparisons page (#68).

        Bounded by ``limit`` so a page request cannot scan years
        of five-minute rows by accident. Reasons return as lists;
        every other field keeps its column name.
        """
        clauses = ["comparison_id = ?"]
        params = [comparison_id]
        if since is not None:
            clauses.append("ts >= ?")
            params.append(_utc_iso(since))
        if until is not None:
            clauses.append("ts <= ?")
            params.append(_utc_iso(until))
        params.append(max(1, int(limit)))
        cur = self.conn.execute(
            f"""SELECT * FROM comparison_snapshots
                WHERE {' AND '.join(clauses)}
                ORDER BY ts LIMIT ?""",
            params,
        )
        keys = [column[0] for column in cur.description]
        snapshots = []
        for row in cur.fetchall():
            snapshot = dict(zip(keys, row))
            for field in ("baseline_reasons", "candidate_reasons"):
                try:
                    snapshot[field] = json.loads(snapshot[field])
                except (TypeError, ValueError):
                    snapshot[field] = []
            snapshots.append(snapshot)
        return snapshots

    def get_latest_comparison_snapshot(self, comparison_id):
        """Newest snapshot for one comparison, or None (#68)."""
        cur = self.conn.execute(
            """SELECT * FROM comparison_snapshots
                WHERE comparison_id = ?
                ORDER BY bucket_ts DESC, ts DESC LIMIT 1""",
            (comparison_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        keys = [column[0] for column in cur.description]
        snapshot = dict(zip(keys, row))
        for field in ("baseline_reasons", "candidate_reasons"):
            try:
                snapshot[field] = json.loads(snapshot[field])
            except (TypeError, ValueError):
                snapshot[field] = []
        return snapshot

    def prune_comparison_snapshots(self, years=5):
        """Delete comparison snapshots older than ``years`` (#68).

        Five-minute snapshots are small, but not free: about
        105,000 rows per comparison per year. Five years matches
        raw-reading retention; definitions stay forever.
        """
        cur = self.conn.execute(
            """DELETE FROM comparison_snapshots
                WHERE datetime(ts) < datetime('now', ?)""",
            (f"-{years} years",),
        )
        self.conn.commit()
        return cur.rowcount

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

    def queue_node_update(self, node_id, url, node_version, gateway_version):
        self.conn.execute(
            """INSERT OR REPLACE INTO pending_node_updates
            (node_id, url, node_version, gateway_version, requested_at)
            VALUES (?, ?, ?, ?, ?)""",
            (node_id, url, node_version, gateway_version, _now_iso()),
        )
        self.conn.commit()

    def get_pending_node_updates(self):
        rows = self.conn.execute(
            """SELECT node_id, url, node_version, gateway_version,
                    requested_at
            FROM pending_node_updates ORDER BY node_id"""
        ).fetchall()
        return [
            {"node_id": r[0], "url": r[1], "node_version": r[2],
            "gateway_version": r[3], "requested_at": r[4]}
            for r in rows
        ]

    def clear_pending_node_update(self, node_id):
        self.conn.execute(
            "DELETE FROM pending_node_updates WHERE node_id = ?", (node_id,))
        self.conn.commit()

    def get_last_seen(self):
        """Latest reading timestamp per health-checked node.

        La Crosse is excluded (issue #68): its only health consumer
        would otherwise turn a vendor-cloud outage, the long-stale
        desk display, or rain rows with no temperature into silence
        and Not a Number (NaN) alerts. Ecobee silence checks stay.
        """
        rows = self.conn.execute(
            """SELECT node_id, MAX(ts) FROM readings
                WHERE node_id NOT LIKE 'lacrosse-%' GROUP BY node_id"""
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
                WHERE node_id = ? AND node_id NOT LIKE 'lacrosse-%'
                ORDER BY ts DESC LIMIT ?
            ) WHERE temp_c IS NULL""",
            (node_id, streak),
        ).fetchone()
        return row[0]

    def get_location_id_for_node(self, node_id):
        """The location_id of a node's latest reading, or None if the
        node has never reported. The dashboard maps node_id -> location
        this way (aggregates are per location, not per node)."""
        row = self.conn.execute(
            "SELECT location_id FROM readings WHERE node_id = ? ORDER BY ts DESC LIMIT 1",
            (node_id,),
        ).fetchone()
        return row[0] if row else None

    def get_history_metrics(self, location_id, fields, hours=24,
                            node_prefix=None):
        """Which of `fields` have a non-null value in the window.

        The dashboard uses this to offer only graph metrics that
        actually have points, and to hide the admin graph button
        when a sensor has no graph information at all. A stale
        sensor can still have history, so latest-value freshness
        is not a substitute. Column names come only from the
        whitelist below.
        """
        return self.get_history_metrics_by_range(
            location_id, fields, node_prefix=node_prefix,
            ranges=(hours,))[str(hours)]

    def get_history_metrics_by_range(self, location_id, fields,
                                    node_prefix=None,
                                    ranges=tuple(
                                        HISTORY_BUCKET_SECONDS)):
        """Graph-metric availability for each supported range.

        Keys are strings because the dashboard sends this mapping
        as JSON. Current and La Crosse rows are source-separated:
        a cloud row can never make a Current metric available,
        and vice versa.
        """
        allowed = {
            "temp_c", "humidity", "batt_v", "battery_percent",
            "pressure_mbar", "wind_speed_kmh", "wind_heading_deg",
            "rain_value",
        }
        fields = [field for field in fields if field in allowed]
        result = {str(hours): [] for hours in ranges}
        if not fields:
            return result
        if node_prefix:
            node_clause = " AND node_id LIKE ?"
            node_params = [node_prefix + "%"]
        else:
            node_clause = " AND node_id NOT LIKE 'lacrosse-%'"
            node_params = []
        widest = max(ranges)
        now = datetime.now(timezone.utc)
        cutoffs = {
            hours: _utc_iso(now - timedelta(hours=hours))
            for hours in ranges
        }
        for field in fields:
            # One bounded index lookup per field (#68, Module 3D):
            # walk (location_id, ts) backward from now to the
            # newest non-null value, stopping at the widest graph
            # range. The old aggregate examined every reading in
            # that range for every sensor on every status poll.
            # The stored timestamp format compares correctly as
            # text, which is what lets SQLite use the index.
            row = self.conn.execute(
                f"""SELECT ts FROM readings
                    WHERE location_id = ?{node_clause}
                    AND {field} IS NOT NULL
                    AND ts >= ? AND ts <= ?
                    ORDER BY ts DESC LIMIT 1""",
                [location_id] + node_params
                + [cutoffs[widest], _utc_iso(now)],
            ).fetchone()
            if row is None:
                continue
            for hours in ranges:
                if row[0] >= cutoffs[hours]:
                    result[str(hours)].append(field)
        return result

    def _bucketed_history(self, location_id, hours, lacrosse=False):
        """Bucketed raw history for one individual sensor.

        The window is the exact last `hours`, divided into the
        fixed buckets in HISTORY_BUCKET_SECONDS. Empty buckets
        stay in the result as all-null rows when the sensor has
        any reading in the window, so the chart breaks across a
        gap and keeps the selected range's time scale. A sensor
        with no readings in the window returns [].

        Temperature, humidity, and pressure average their actual
        samples. Wind speed averages and gust is the bucket
        maximum. Direction is a circular/vector mean; opposing
        headings that cancel return null instead of an invented
        arithmetic mean. Rain and battery keep their last raw
        value in the bucket: rain semantics are unproved, so it
        is never summed or averaged.
        """
        bucket_seconds = HISTORY_BUCKET_SECONDS[hours]
        bucket_count = hours * 3600 // bucket_seconds
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=hours)
        node_clause = (
            "node_id LIKE 'lacrosse-%'" if lacrosse
            else "node_id NOT LIKE 'lacrosse-%'")
        rows = self.conn.execute(
            f"""SELECT ts, temp_c, humidity, pressure_mbar,
                    wind_speed_kmh, wind_heading_deg,
                    rain_value, rain_unit, batt_v,
                    battery_percent FROM readings
                WHERE location_id = ? AND {node_clause}
                    AND ts >= strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now', ?)
                    AND ts <= strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
                ORDER BY ts""",
            (location_id, f"-{hours} hours"),
        ).fetchall()
        if not rows:
            return []

        fields = (
            "temp_c", "humidity", "pressure_mbar", "wind_speed_kmh",
            "wind_heading_deg", "rain_value", "rain_unit", "batt_v",
            "battery_percent", "wind_speed_avg_kmh", "wind_gust_kmh",
        )
        buckets = []
        for index in range(bucket_count):
            bucket = dict.fromkeys(fields)
            bucket["ts"] = (
                start + timedelta(seconds=index * bucket_seconds)
            ).isoformat(timespec="seconds")
            bucket["_sums"] = {}
            bucket["_counts"] = {}
            bucket["_wind_total"] = 0.0
            bucket["_wind_count"] = 0
            bucket["_heading_x"] = 0.0
            bucket["_heading_y"] = 0.0
            bucket["_heading_count"] = 0
            buckets.append(bucket)

        for row in rows:
            stamp = datetime.fromisoformat(row[0])
            index = int((stamp - start).total_seconds()
                        // bucket_seconds)
            index = min(max(index, 0), bucket_count - 1)
            bucket = buckets[index]
            for field, value in zip(fields[:3], row[1:4]):
                if value is not None:
                    bucket["_sums"][field] = (
                        bucket["_sums"].get(field, 0.0) + value)
                    bucket["_counts"][field] = (
                        bucket["_counts"].get(field, 0) + 1)
            if row[4] is not None:
                bucket["wind_speed_kmh"] = row[4]
                bucket["_wind_total"] += row[4]
                bucket["_wind_count"] += 1
                if (bucket["wind_gust_kmh"] is None
                        or row[4] > bucket["wind_gust_kmh"]):
                    bucket["wind_gust_kmh"] = row[4]
            if row[5] is not None:
                radians = math.radians(row[5])
                bucket["_heading_x"] += math.cos(radians)
                bucket["_heading_y"] += math.sin(radians)
                bucket["_heading_count"] += 1
            if row[6] is not None:
                bucket["rain_value"] = row[6]
                bucket["rain_unit"] = row[7]
            if row[8] is not None:
                bucket["batt_v"] = row[8]
            if row[9] is not None:
                bucket["battery_percent"] = row[9]

        for bucket in buckets:
            for field in fields[:3]:
                if bucket["_counts"].get(field):
                    bucket[field] = (
                        bucket["_sums"][field]
                        / bucket["_counts"][field])
            if bucket["_wind_count"]:
                bucket["wind_speed_avg_kmh"] = (
                    bucket["_wind_total"] / bucket["_wind_count"])
            if bucket["_heading_count"]:
                resultant = math.hypot(
                    bucket["_heading_x"], bucket["_heading_y"])
                if resultant / bucket["_heading_count"] > 1e-9:
                    heading = (
                        math.degrees(math.atan2(
                            bucket["_heading_y"],
                            bucket["_heading_x"])) % 360)
                    bucket["wind_heading_deg"] = (
                        0.0 if heading > 360 - 1e-12 else heading)
            for key in list(bucket):
                if key.startswith("_"):
                    del bucket[key]
        return buckets

    def get_history(self, location_id, hours):
        """History for one Current location.

        The dashboard's individual-sensor ranges (24, 168, and
        720 hours, #68 Module 3C) use bucketed raw readings and
        exclude La Crosse rows. Other ranges keep the retention
        behavior from #62: raw <= 72h, hourly <= 90 days, daily
        beyond.
        """
        if hours in HISTORY_BUCKET_SECONDS:
            return self._bucketed_history(location_id, hours)
        if hours <= 72:
            rows = self.conn.execute(
                """SELECT ts, temp_c, humidity, pressure_mbar,
                    wind_speed_kmh, wind_heading_deg,
                    rain_value, rain_unit, batt_v,
                    battery_percent FROM readings
                WHERE location_id = ?
                    AND node_id NOT LIKE 'lacrosse-%'
                    AND datetime(ts) >= datetime('now', ?)
                ORDER BY ts""",
                (location_id, f"-{hours} hours"),
            ).fetchall()
            return [
                {"ts": r[0], "temp_c": r[1], "humidity": r[2],
                "pressure_mbar": r[3], "wind_speed_kmh": r[4],
                "wind_heading_deg": r[5], "rain_value": r[6],
                "rain_unit": r[7], "batt_v": r[8],
                "battery_percent": r[9]} for r in rows
            ]
        if hours <= 2160:
            rows = self.conn.execute(
                """SELECT hour || '+00:00', temp_avg, temp_min, temp_max, humidity_avg
                FROM readings_hourly
                WHERE location_id = ? AND datetime(hour) >= datetime('now', ?)
                ORDER BY hour""",
                (location_id, f"-{hours} hours"),
            ).fetchall()
            return [
                {"ts": r[0], "temp_c": r[1], "temp_min": r[2], "temp_max": r[3], "humidity": r[4]}
                for r in rows
            ]
        rows = self.conn.execute(
            """SELECT date || 'T00:00:00+00:00', temp_avg, temp_high, temp_low, humidity_avg
            FROM readings_daily
            WHERE location_id = ? AND date >= date('now', ?)
            ORDER BY date""",
            (location_id, f"-{hours} hours"),
        ).fetchall()
        return [
            {"ts": r[0], "temp_c": r[1], "temp_high": r[2], "temp_low": r[3], "humidity": r[4]}
            for r in rows
        ]

    def get_lacrosse_history(self, location_id, hours):
        """Bucketed La Crosse history for one location (#68).

        Separate from get_history() so cloud rows can never be
        mistaken for Current history. Weather fields only exist
        in raw readings, so this never falls back to the
        temperature/humidity aggregates.
        """
        return self._bucketed_history(location_id, hours, lacrosse=True)

    def get_locations(self):
        """All locations as dicts, slug order (export form, #61)."""
        rows = self.conn.execute(
            "SELECT id, slug, display_name, type FROM locations ORDER BY slug"
        ).fetchall()
        return [
            {"id": r[0], "slug": r[1], "display_name": r[2], "type": r[3]}
            for r in rows
        ]

    def export_rows(self, resolution, location_slug, from_date, to_date):
        """Yield export rows (tuples, EXPORT_COLUMNS order) for a
        resolution and inclusive date range (issue #61).
        location_slug None means all locations. Dates are
        'YYYY-MM-DD' strings; bounds compare against each table's
        own timestamp format. The caller validates inputs. This is
        a generator: rows stream from the cursor, so a year of raw
        readings never loads into memory at once."""
        # Exclusive upper bound: the day after to_date. String
        # comparison works because every stored format starts with
        # the ISO date ('2026-12-09T...' >= '2026-12-09').
        end = (datetime.strptime(to_date, "%Y-%m-%d")
            + timedelta(days=1)).strftime("%Y-%m-%d")
        if resolution == "raw":
            sql = """SELECT r.ts, r.node_id, l.slug, r.temp_c, r.humidity,
                            r.batt_v, r.fw_version, r.battery_percent,
                            r.pressure_mbar, r.wind_speed_kmh,
                            r.wind_heading_deg, r.rain_value, r.rain_unit
                    FROM readings r
                    LEFT JOIN locations l ON l.id = r.location_id
                    WHERE r.ts >= ? AND r.ts < ?"""
            params = [from_date, end]
            order = " ORDER BY r.ts, r.node_id"
        elif resolution == "hourly":
            sql = """SELECT h.hour, l.slug, h.temp_avg, h.temp_min,
                            h.temp_max, h.humidity_avg, h.sample_count
                    FROM readings_hourly h
                    JOIN locations l ON l.id = h.location_id
                    WHERE h.hour >= ? AND h.hour < ?"""
            params = [from_date, end]
            order = " ORDER BY h.hour, l.slug"
        else:  # daily
            sql = """SELECT d.date, l.slug, d.temp_avg, d.temp_high,
                            d.temp_low, d.humidity_avg, d.sample_count
                    FROM readings_daily d
                    JOIN locations l ON l.id = d.location_id
                    WHERE d.date >= ? AND d.date <= ?"""
            params = [from_date, to_date]
            order = " ORDER BY d.date, l.slug"
        if location_slug is not None:
            sql += " AND l.slug = ?"
            params.append(location_slug)
        cur = self.conn.execute(sql + order, params)
        yield from cur

    def aggregate_hourly(self, hour):
        """Aggregate one hour (ISO hour string, e.g. '2026-12-04T10:00:00')
        from readings into readings_hourly, per location.
        Idempotent: a re-run overwrites the same row (INSERT OR REPLACE
        on the (location_id, hour) key). Returns rows written; 0 when
        the hour had no valid readings (a gap stays a gap)."""
        cur = self.conn.execute(
            """INSERT OR REPLACE INTO readings_hourly
            (location_id, hour, temp_avg, temp_min, temp_max, humidity_avg, sample_count)
            SELECT location_id, strftime('%Y-%m-%dT%H:00:00', ts),
                    AVG(temp_c), MIN(temp_c), MAX(temp_c), AVG(humidity), COUNT(temp_c)
            FROM readings
            WHERE location_id IS NOT NULL
                AND strftime('%Y-%m-%dT%H:00:00', ts) = ?
            GROUP BY location_id, strftime('%Y-%m-%dT%H:00:00', ts)
            HAVING COUNT(temp_c) > 0""",
            (hour,),
        )
        self.conn.commit()
        return cur.rowcount

    def get_average_series(self, hours, bucket_minutes=15):
        """Average indoor vs outdoor temp/RH in time buckets (#58, Module 2).

        Buckets raw readings from the last `hours` hours into
        bucket_minutes-wide buckets and averages each bucket by
        location type, so the public view page can graph average
        indoor against average outdoor. NULL readings (stuck
        sensors) are excluded by AVG. A bucket with no readings of
        a type reports None for that type. Returns a list of
        {ts, indoor_temp_c, outdoor_temp_c, indoor_humidity,
        outdoor_humidity} ordered by bucket; ts is the bucket
        start, UTC ISO.

        La Crosse is excluded (issue #68): this is the Current
        sensors' graph, and storing a comparison input must not
        quietly change it. The Comparisons page will query its own
        snapshots later.
        """
        bucket_seconds = bucket_minutes * 60
        since = (datetime.now(timezone.utc)
                - timedelta(hours=hours)).isoformat(timespec="seconds")
        rows = self.conn.execute(
            """SELECT CAST(strftime('%s', r.ts) AS INTEGER) / ? * ? AS bucket,
                    l.type, AVG(r.temp_c), AVG(r.humidity)
            FROM readings r
            JOIN locations l ON l.id = r.location_id
            WHERE r.ts >= ? AND r.node_id NOT LIKE 'lacrosse-%'
            GROUP BY bucket, l.type
            ORDER BY bucket""",
            (bucket_seconds, bucket_seconds, since),
        ).fetchall()
        series = {}
        for bucket, loc_type, avg_temp, avg_humidity in rows:
            entry = series.setdefault(bucket, {
                "ts": datetime.fromtimestamp(
                    bucket, timezone.utc).isoformat(timespec="seconds"),
                "indoor_temp_c": None, "outdoor_temp_c": None,
                "indoor_humidity": None, "outdoor_humidity": None,
            })
            if loc_type in ("indoor", "outdoor"):
                entry[f"{loc_type}_temp_c"] = avg_temp
                entry[f"{loc_type}_humidity"] = avg_humidity
        return [series[b] for b in sorted(series)]

    def aggregate_daily(self, date):
        """Aggregate one day (ISO date string, e.g. '2026-12-04') from
        readings into readings_daily, per location. Idempotent, like
        aggregate_hourly. temp_high/temp_low are the exact high/low
        from the raw readings. Returns rows written."""
        cur = self.conn.execute(
            """INSERT OR REPLACE INTO readings_daily
            (location_id, date, temp_high, temp_low, temp_avg, humidity_avg, sample_count)
            SELECT location_id, strftime('%Y-%m-%d', ts),
                    MAX(temp_c), MIN(temp_c), AVG(temp_c), AVG(humidity), COUNT(temp_c)
            FROM readings
            WHERE location_id IS NOT NULL
                AND strftime('%Y-%m-%d', ts) = ?
            GROUP BY location_id, strftime('%Y-%m-%d', ts)
            HAVING COUNT(temp_c) > 0""",
            (date,),
        )
        self.conn.commit()
        return cur.rowcount

    def backfill_aggregates(self):
        """Aggregate every complete hour and day present in readings
        (hour < current hour, date < today). One statement per table —
        a re-run overwrites, never duplicates. Returns
        (hours_written, days_written)."""
        now = datetime.now(timezone.utc)
        now_hour = now.strftime("%Y-%m-%dT%H:00:00")
        today = now.strftime("%Y-%m-%d")
        cur_h = self.conn.execute(
            """INSERT OR REPLACE INTO readings_hourly
            (location_id, hour, temp_avg, temp_min, temp_max, humidity_avg, sample_count)
            SELECT location_id, strftime('%Y-%m-%dT%H:00:00', ts),
                    AVG(temp_c), MIN(temp_c), MAX(temp_c), AVG(humidity), COUNT(temp_c)
            FROM readings
            WHERE location_id IS NOT NULL
                AND strftime('%Y-%m-%dT%H:00:00', ts) < ?
            GROUP BY location_id, strftime('%Y-%m-%dT%H:00:00', ts)
            HAVING COUNT(temp_c) > 0""",
            (now_hour,),
        )
        cur_d = self.conn.execute(
            """INSERT OR REPLACE INTO readings_daily
            (location_id, date, temp_high, temp_low, temp_avg, humidity_avg, sample_count)
            SELECT location_id, strftime('%Y-%m-%d', ts),
                    MAX(temp_c), MIN(temp_c), AVG(temp_c), AVG(humidity), COUNT(temp_c)
            FROM readings
            WHERE location_id IS NOT NULL
                AND strftime('%Y-%m-%d', ts) < ?
            GROUP BY location_id, strftime('%Y-%m-%d', ts)
            HAVING COUNT(temp_c) > 0""",
            (today,),
        )
        self.conn.commit()
        return cur_h.rowcount, cur_d.rowcount

    def prune_readings(self, years=5):
        """Delete raw readings older than `years` years (default 5,
        the #62 retention). Returns the count deleted. The aggregate
        tables are untouched — hourly/daily live forever."""
        cur = self.conn.execute(
            "DELETE FROM readings WHERE datetime(ts) < datetime('now', ?)",
            (f"-{years} years",),
        )
        self.conn.commit()
        return cur.rowcount

    def get_location_by_slug(self, slug):
        """A location row as a dict, or None. (issue #63)"""
        row = self.conn.execute(
            "SELECT id, slug, display_name, type, zone_role FROM locations WHERE slug = ?",
            (slug,),
        ).fetchone()
        if row is None:
            return None
        return {"id": row[0], "slug": row[1], "display_name": row[2], "type": row[3], "zone_role": row[4]}

    def seed_temp_offsets(self, calibration):
        """Seed NULL temp offsets from the old config calibration
        (issue #60 Phase 3). Devices not in the config get 0.0.
        A user-set value (including 0.0) is never touched."""
        calibration = calibration or {}
        rows = self.conn.execute(
            "SELECT mac FROM devices WHERE temp_offset_c IS NULL").fetchall()
        for (mac,) in rows:
            self.conn.execute(
                "UPDATE devices SET temp_offset_c = ? WHERE mac = ?",
                (float(calibration.get(mac, 0.0)), mac))
        self.conn.commit()

    def get_temp_offset(self, mac):
        """The device's temp offset in °C, 0.0 if unknown/unseeded."""
        if not mac:
            return 0.0
        row = self.conn.execute(
            "SELECT temp_offset_c FROM devices WHERE mac = ?",
            (mac,)).fetchone()
        if row is None or row[0] is None:
            return 0.0
        return float(row[0])

    def set_temp_offset(self, mac, offset_c):
        """Set a device's temp offset. True if the device exists."""
        cur = self.conn.execute(
            "UPDATE devices SET temp_offset_c = ? WHERE mac = ?",
            (float(offset_c), mac))
        self.conn.commit()
        return cur.rowcount > 0

    def set_location_type(self, slug, location_type):
        """Set indoor/outdoor/other/none for a named location."""
        cur = self.conn.execute(
            "UPDATE locations SET type = ? WHERE slug = ?",
            (location_type, slug))
        self.conn.commit()
        return cur.rowcount > 0

    def set_zone(self, slug, zone_role):
        """Set a location's zone (issue #60 Phase 3)."""
        cur = self.conn.execute(
            "UPDATE locations SET zone_role = ? WHERE slug = ?",
            (zone_role or None, slug))
        self.conn.commit()
        return cur.rowcount > 0

    def set_display_number(self, mac, number):
        """Set a device's display number with a uniqueness check
        (issue #60 Phase 3). Returns (ok, error)."""
        if number is not None:
            row = self.conn.execute(
                "SELECT mac FROM devices WHERE display_number = ? AND mac != ?",
                (number, mac)).fetchone()
            if row is not None:
                return False, f"display number {number} is already in use"
        cur = self.conn.execute(
            "UPDATE devices SET display_number = ? WHERE mac = ?",
            (number, mac))
        self.conn.commit()
        return (cur.rowcount > 0, None if cur.rowcount else "unknown device")

    def forget_device(self, mac):
        """Delete a device identity entirely (issue #60 Phase 3).
        Readings stay logged; if it reports again it is a brand-new
        unassigned device."""
        cur = self.conn.execute("DELETE FROM devices WHERE mac = ?", (mac,))
        self.conn.commit()
        return cur.rowcount > 0

    def seed_settings(self, config):
        """Seed missing settings from config.yaml (issue #60 Phase 3)."""
        config = config or {}
        for key, default in SETTING_DEFAULTS.items():
            section, name = key.split(".", 1)
            value = (config.get(section) or {}).get(name, default)
            self.conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, json.dumps(value)))
        self.conn.commit()

    def get_settings(self):
        """All editable settings, defaults filling any gaps."""
        out = dict(SETTING_DEFAULTS)
        for key, value in self.conn.execute("SELECT key, value FROM settings"):
            if key in out:
                try:
                    out[key] = json.loads(value)
                except ValueError:
                    pass
        return out

    def set_settings(self, values):
        """Save known settings only. Returns the keys saved."""
        saved = []
        for key, value in (values or {}).items():
            if key not in SETTING_DEFAULTS:
                continue
            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)))
            saved.append(key)
        self.conn.commit()
        return saved

    def get_plant_sensor_choices(self):
        """Outdoor locations that can be assigned to plants (#94).

        Assignment is by location slug: renaming the location
        keeps the assignment, and moving the assignment later is
        a settings change. The default back_porch slug is outdoor2.
        """
        return [
            {"slug": slug, "display_name": display_name}
            for slug, display_name in self.conn.execute(
                """SELECT slug, display_name FROM locations
                    WHERE type = 'outdoor' ORDER BY display_name, slug""")
        ]

    def record_plant_forecast(self, night_date, sensor_slug,
                            forecast_fetched_at, forecast_low_c,
                            forecast_hourly_c, predicted_low_c,
                            yard_correction_c, warning_level=None,
                            warning_sent_at=None,
                            warning_sensor_slug=None,
                            warning_basis=None):
        """Store or refresh one night's plant forecast (#94).

        A later forecast refresh may replace the forecast fields
        before the night, but it never erases an actual outcome
        already recorded for that night.
        """
        self.conn.execute(
            """INSERT INTO plant_nights (
                    night_date, sensor_slug, forecast_fetched_at,
                    forecast_low_c, forecast_hourly_c,
                    predicted_low_c, yard_correction_c,
                    warning_level, warning_sent_at,
                    warning_sensor_slug, warning_basis)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(night_date, sensor_slug) DO UPDATE SET
                    forecast_fetched_at = excluded.forecast_fetched_at,
                    forecast_low_c = excluded.forecast_low_c,
                    forecast_hourly_c = excluded.forecast_hourly_c,
                    predicted_low_c = excluded.predicted_low_c,
                    yard_correction_c = excluded.yard_correction_c,
                    warning_level = COALESCE(
                        excluded.warning_level, plant_nights.warning_level),
                    warning_sent_at = COALESCE(
                        excluded.warning_sent_at,
                        plant_nights.warning_sent_at),
                    warning_sensor_slug = excluded.warning_sensor_slug,
                    warning_basis = excluded.warning_basis""",
            (night_date, sensor_slug, forecast_fetched_at,
            forecast_low_c, json.dumps(list(forecast_hourly_c)),
            predicted_low_c, yard_correction_c, warning_level,
            warning_sent_at, warning_sensor_slug, warning_basis))
        self.conn.commit()

    def record_plant_outcome(self, night_date, sensor_slug,
                            actual_low_c, actual_low_at,
                            hours_below_warn, hours_below_urgent,
                            hours_below_freezing, recorded_at,
                            plant_actual_low_c=None,
                            warning_actual_low_c=None,
                            average_actual_low_c=None):
        """Fill in one plant night's actual outcome (#94)."""
        cur = self.conn.execute(
            """UPDATE plant_nights SET actual_low_c = ?,
                    actual_low_at = ?, hours_below_warn = ?,
                    hours_below_urgent = ?,
                    hours_below_freezing = ?,
                    plant_actual_low_c = ?,
                    warning_actual_low_c = ?,
                    average_actual_low_c = ?,
                    outcome_recorded_at = ?
                WHERE night_date = ? AND sensor_slug = ?""",
            (actual_low_c, actual_low_at, hours_below_warn,
            hours_below_urgent, hours_below_freezing,
            plant_actual_low_c, warning_actual_low_c,
            average_actual_low_c, recorded_at,
            night_date, sensor_slug))
        self.conn.commit()
        return cur.rowcount > 0

    def get_plant_nights(self, sensor_slug, limit=30):
        """Recent plant nights for one assigned sensor (#94)."""
        rows = self.conn.execute(
            """SELECT night_date, sensor_slug, forecast_fetched_at,
                    forecast_low_c, forecast_hourly_c,
                    predicted_low_c, yard_correction_c,
                    warning_level, warning_sent_at, actual_low_c,
                    actual_low_at, hours_below_warn,
                    hours_below_urgent, hours_below_freezing,
                    outcome_recorded_at, warning_sensor_slug,
                    warning_basis, plant_actual_low_c,
                    warning_actual_low_c, average_actual_low_c
                FROM plant_nights
                WHERE sensor_slug = ?
                ORDER BY night_date DESC LIMIT ?""",
            (sensor_slug, max(1, int(limit)))).fetchall()
        keys = ("night_date", "sensor_slug", "forecast_fetched_at",
                "forecast_low_c", "forecast_hourly_c",
                "predicted_low_c", "yard_correction_c",
                "warning_level", "warning_sent_at", "actual_low_c",
                "actual_low_at", "hours_below_warn",
                "hours_below_urgent", "hours_below_freezing",
                "outcome_recorded_at", "warning_sensor_slug",
                "warning_basis", "plant_actual_low_c",
                "warning_actual_low_c", "average_actual_low_c")
        nights = []
        for row in rows:
            night = dict(zip(keys, row))
            try:
                night["forecast_hourly_c"] = json.loads(
                    night["forecast_hourly_c"])
            except ValueError:
                night["forecast_hourly_c"] = []
            nights.append(night)
        return nights

    def get_plant_readings(self, sensor_slug, start_ts, end_ts):
        """(ts, temp_c) for one location in a UTC window (#94)."""
        return self.conn.execute(
            """SELECT r.ts, r.temp_c FROM readings r
                JOIN locations l ON l.id = r.location_id
                WHERE l.slug = ? AND r.temp_c IS NOT NULL
                AND r.ts >= ? AND r.ts < ?
                ORDER BY r.ts""",
            (sensor_slug, start_ts, end_ts)).fetchall()

    def get_outdoor_lows(self, start_ts, end_ts, exclude_slug=None):
        """(slug, low_c) per outdoor location in a UTC window."""
        return self.conn.execute(
            """SELECT l.slug, MIN(r.temp_c) FROM readings r
                JOIN locations l ON l.id = r.location_id
                WHERE l.type = 'outdoor' AND r.temp_c IS NOT NULL
                AND r.ts >= ? AND r.ts < ?
                AND (? IS NULL OR l.slug != ?)
                GROUP BY l.slug ORDER BY l.slug""",
            (start_ts, end_ts, exclude_slug, exclude_slug)).fetchall()

    def record_nws_forecast(self, forecast):
        """Store one hourly forecast fetch; return rows inserted."""
        if forecast is None:
            return 0
        fetched = _utc_iso(forecast.fetched_at)
        rows = [
            (fetched, _utc_iso(period.start), _utc_iso(period.end),
            period.temp_c, period.dewpoint_c, period.rain_chance)
            for period in forecast.periods
        ]
        cur = self.conn.executemany(
            """INSERT OR IGNORE INTO nws_forecast_periods (
                    fetched_at, period_start, period_end, temp_c,
                    dewpoint_c, rain_chance)
                VALUES (?, ?, ?, ?, ?, ?)""", rows)
        self.conn.commit()
        return cur.rowcount

    def rename_location(self, slug, display_name):
        """Rename a location's display name (issue #60, Phase 2).
        Returns True if the slug exists."""
        cur = self.conn.execute(
            "UPDATE locations SET display_name = ? WHERE slug = ?",
            (display_name, slug))
        self.conn.commit()
        return cur.rowcount > 0

    def get_location(self, location_id):
        """A location row as a dict, or None. (issue #63)"""
        row = self.conn.execute(
            "SELECT id, slug, display_name, type, zone_role FROM locations WHERE id = ?",
            (location_id,),
        ).fetchone()
        if row is None:
            return None
        return {"id": row[0], "slug": row[1], "display_name": row[2], "type": row[3], "zone_role": row[4]}

    def _latest_location_sensor(self, location, devices):
        """Newest visible card candidate for one location.

        ``location`` is (id, slug, display_name, type, zone_role)
        and ``devices`` are active devices currently assigned
        there. Each device is asked for its newest reading at
        this location through the (device_id, location_id, ts)
        index; legacy no-device readings use their partial
        (location_id, ts) index. No grouped history scan.
        """
        candidates = []
        for device in devices:
            reading = self.conn.execute(
                """SELECT node_id, ts, temp_c, humidity, batt_v,
                        fw_version, battery_percent
                    FROM readings
                    WHERE device_id = ? AND location_id = ?
                    ORDER BY ts DESC LIMIT 1""",
                (device[0], location[0]),
            ).fetchone()
            if reading is None:
                continue
            candidates.append({
                "location_id": location[0], "slug": location[1],
                "display_name": location[2], "type": location[3],
                "zone_role": location[4], "node_id": reading[0],
                "device_mac": device[0], "ts": reading[1],
                "temp_c": reading[2], "humidity": reading[3],
                "batt_v": reading[4], "fw_version": reading[5],
                "device_name": device[1],
                "display_number": device[2],
                "temp_offset_c": (
                    device[3] if device[3] is not None else 0.0),
                "sensor_type": device[4],
                "battery_percent": reading[6],
            })
        reading = self.conn.execute(
            """SELECT node_id, ts, temp_c, humidity, batt_v,
                    fw_version, battery_percent
                FROM readings
                WHERE location_id = ? AND device_id IS NULL
                ORDER BY ts DESC LIMIT 1""",
            (location[0],),
        ).fetchone()
        if reading is not None:
            candidates.append({
                "location_id": location[0], "slug": location[1],
                "display_name": location[2], "type": location[3],
                "zone_role": location[4], "node_id": reading[0],
                "device_mac": None, "ts": reading[1],
                "temp_c": reading[2], "humidity": reading[3],
                "batt_v": reading[4], "fw_version": reading[5],
                "device_name": None, "display_number": None,
                "temp_offset_c": 0.0, "sensor_type": None,
                "battery_percent": reading[6],
            })
        if not candidates:
            return None
        # max() keeps the first candidate on a timestamp tie:
        # assigned devices are ordered by MAC and precede legacy.
        return max(candidates, key=lambda sensor: sensor["ts"])

    def get_location_sensor(self, slug):
        """One visible location card by slug, or None (#68).

        Availability/history validation for one sensor must not
        rebuild every card on the Pi.
        """
        location = self.conn.execute(
            """SELECT id, slug, display_name, type, zone_role
                FROM locations WHERE slug = ?""",
            (slug,),
        ).fetchone()
        if location is None:
            return None
        devices = self.conn.execute(
            """SELECT mac, display_name, display_number,
                    temp_offset_c, sensor_type
                FROM devices
                WHERE active = 1 AND location_id = ?
                ORDER BY mac""",
            (location[0],),
        ).fetchall()
        return self._latest_location_sensor(location, devices)

    def get_location_sensors(self):
        """Latest reading per location, with location + device info (issue #63, Module 5).

        One entry per location that has a reading from an active
        device. Retired devices (active = 0) are excluded — their
        location shows no card until a device is assigned to it
        again. Each entry has location_id, slug, display_name, type,
        zone_role, node_id, device_mac, device_name, ts, temp_c,
        humidity, batt_v, fw_version, sensor_type, battery_percent. A reading counts
        only while its device is still assigned to that location, so
        unassigning or moving a node cannot leave a stale card behind
        (issue #65). Legacy readings with no device still show.

        Graph availability is deliberately not calculated here
        (#68, Module 3D): status/view refreshes only need cards.
        The dashboard asks for one sensor's availability through
        get_history_metrics_by_range() when preloading/opening it.
        """
        locations = self.conn.execute(
            """SELECT id, slug, display_name, type, zone_role
                FROM locations ORDER BY type, slug"""
        ).fetchall()
        devices_by_location = {}
        for device in self.conn.execute(
            """SELECT mac, display_name, display_number,
                    temp_offset_c, sensor_type, location_id
                FROM devices
                WHERE active = 1 AND location_id IS NOT NULL
                ORDER BY mac"""
        ).fetchall():
            devices_by_location.setdefault(device[5], []).append(
                device[:5])
        sensors = []
        for location in locations:
            sensor = self._latest_location_sensor(
                location, devices_by_location.get(location[0], ()))
            if sensor is not None:
                sensors.append(sensor)
        return sensors

    def get_lacrosse_sensors(self, definitions):
        """Active assigned La Crosse cards, latest value per field (#68).

        Separate from get_location_sensors() on purpose: that getter
        requires a reading, takes one whole newest row, and feeds
        Current averages and admin health. This one includes the
        no-reading desk and rain sensors, and a fresh wind-only row
        cannot erase or falsely freshen an older temperature because
        every field keeps its own timestamp. ``definitions`` are the
        plain lacrosse.SENSORS values passed in by the dashboard, so
        database.py still does not import lacrosse.py. Only each
        sensor's expected fields are queried. The private identity
        table is never selected; device_mac is synthetic.
        """
        columns = {
            "Temperature": "temp_c", "Humidity": "humidity",
            "BarometricPressure": "pressure_mbar",
            "WindSpeed": "wind_speed_kmh",
            "WindHeading": "wind_heading_deg", "Rain": "rain_value",
        }
        sensors = []
        for definition in definitions:
            device_id = f"lacrosse:{definition.key}"
            row = self.conn.execute(
                """SELECT l.id, l.slug, l.display_name, l.type, l.zone_role,
                        d.display_name, d.sensor_type, d.temp_offset_c
                    FROM devices d
                    INNER JOIN locations l ON l.id = d.location_id
                    WHERE d.mac = ? AND d.active = 1""",
                (device_id,),
            ).fetchone()
            if row is None:
                continue
            fields = [columns[name] for name in definition.fields]
            sensor = {
                "source": "lacrosse", "sensor_key": definition.key,
                "fields": fields, "location_id": row[0], "slug": row[1],
                "display_name": row[2], "type": row[3], "zone_role": row[4],
                "node_id": f"lacrosse-{definition.key}",
                "device_mac": device_id, "device_name": row[5],
                "sensor_type": row[6],
                "temp_offset_c": row[7] if row[7] is not None else 0.0,
                "display_number": None, "batt_v": None,
                "fw_version": None, "battery_percent": None, "ts": None,
                "rain_unit": None,
            }
            for column in columns.values():
                sensor[column] = None
                sensor[column + "_ts"] = None
            for column in fields:
                # Column names come only from the whitelist above.
                extra = ", rain_unit" if column == "rain_value" else ""
                latest = self.conn.execute(
                    f"""SELECT {column}, ts{extra} FROM readings
                        WHERE device_id = ? AND location_id = ?
                            AND {column} IS NOT NULL
                        ORDER BY ts DESC LIMIT 1""",
                    (device_id, row[0]),
                ).fetchone()
                if latest:
                    sensor[column] = latest[0]
                    sensor[column + "_ts"] = latest[1]
                    if column == "rain_value":
                        sensor["rain_unit"] = latest[2]
            stamps = [sensor[c + "_ts"] for c in fields
                    if sensor[c + "_ts"]]
            sensor["ts"] = max(stamps) if stamps else None
            # No graph availability here (#68, Module 3D): cards
            # load first; availability is fetched per sensor.
            sensors.append(sensor)
        return sensors

    def get_lacrosse_recommendation_samples(
            self, definitions, now, max_age_seconds=900, window=3):
        """Fresh La Crosse ZoneSample values by zone (#68, Module 4).

        Returns ``(indoor_samples, outdoor_samples)`` using the
        same freshness and rolling-window rules as Current nodes:
        the last ``window`` temperature readings inside
        ``max_age_seconds``. Humidity averages only those rows
        that reported it, and ``humidity_temp_c`` keeps the
        matching temperature subset for dew point.

        Only active, assigned indoor/outdoor temperature/humidity
        sensors count. Backyard Rain, Other/none, retired, and
        unassigned sensors never enter a candidate. Dashboard
        location type stands, so moving a sensor in the dashboard
        moves its comparison input too. Private cloud identities
        are never selected.
        """
        from recommendation import ZoneSample

        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        cutoff = _utc_iso(now - timedelta(seconds=max_age_seconds))
        # One minute of clock skew is harmless; a far-future cloud
        # timestamp must not stay "fresh" for hours.
        latest = _utc_iso(now + timedelta(minutes=1))
        indoor, outdoor = [], []
        for definition in definitions:
            if not {"Temperature", "Humidity"}.issubset(definition.fields):
                continue
            device_id = f"lacrosse:{definition.key}"
            row = self.conn.execute(
                """SELECT l.id, l.type FROM devices d
                    INNER JOIN locations l ON l.id = d.location_id
                    WHERE d.mac = ? AND d.active = 1""",
                (device_id,),
            ).fetchone()
            if row is None or row[1] not in ("indoor", "outdoor"):
                continue
            rows = self.conn.execute(
                """SELECT temp_c, humidity FROM readings
                    WHERE device_id = ? AND location_id = ?
                        AND temp_c IS NOT NULL
                        AND ts >= ? AND ts <= ?
                    ORDER BY ts DESC LIMIT ?""",
                (device_id, row[0], cutoff, latest, max(1, int(window))),
            ).fetchall()
            if not rows:
                continue
            humid = [reading for reading in rows
                    if reading[1] is not None]
            sample = ZoneSample(
                key=f"lacrosse-{definition.key}",
                temp_c=sum(reading[0] for reading in rows) / len(rows),
                humidity=(
                    sum(reading[1] for reading in humid) / len(humid)
                    if humid else None
                ),
                humidity_temp_c=(
                    sum(reading[0] for reading in humid) / len(humid)
                    if humid else None
                ),
                source="lacrosse",
            )
            (indoor if row[1] == "indoor" else outdoor).append(sample)
        return tuple(indoor), tuple(outdoor)

    def get_unassigned_devices(self):
        """Active devices with no location, with their latest reading (issue #63, Module 5).

        D7: an unknown MAC becomes an unassigned device. D9: a
        removed device that reports again comes back active and
        unassigned. Each entry has mac, display_name, node_id, ts,
        temp_c, humidity, batt_v, fw_version (reading fields are
        None if the device never reported), sensor_type, battery_percent.
        """
        rows = self.conn.execute(
            """SELECT d.mac, d.display_name, r.node_id, r.ts, r.temp_c, r.humidity, 
                    r.batt_v, r.fw_version, d.sensor_type, r.battery_percent
            FROM devices d
            LEFT JOIN (
                SELECT device_id, MAX(ts) AS max_ts
                FROM readings
                WHERE device_id IS NOT NULL
                GROUP BY device_id
            ) m ON m.device_id = d.mac
            LEFT JOIN readings r ON r.device_id = m.device_id AND r.ts = m.max_ts
            WHERE d.active = 1 AND d.location_id IS NULL
            ORDER BY d.mac"""
        ).fetchall()
        return [
            {
                "mac": r[0], "display_name": r[1],
                "node_id": r[2], "ts": r[3],
                "temp_c": r[4], "humidity": r[5], "batt_v": r[6],
                "fw_version": r[7],
                "sensor_type": r[8],
                "battery_percent": r[9],
            }
            for r in rows
        ]

    def get_display_mapping(self):
        """Devices the gateway should blink, as a list (issue #63, D10).

        Each entry: {"mac": ..., "number": N, "type": "indoor"/"outdoor"}.
        Only active devices with a display number AND a location are
        included — the type comes from the location, and an unassigned
        device has no zone to blink in. The gateway's own device has
        no number and is never listed.
        """
        rows = self.conn.execute(
            """SELECT d.mac, d.display_number, l.type
            FROM devices d
            INNER JOIN locations l ON l.id = d.location_id
            WHERE d.active = 1 AND d.display_number IS NOT NULL
                AND COALESCE(d.sensor_type, '') NOT LIKE 'ecobee%'
                AND COALESCE(d.sensor_type, '') NOT LIKE 'lacrosse%'
            ORDER BY d.display_number"""
        ).fetchall()
        return [
            {"mac": mac, "number": num, "type": typ}
            for mac, num, typ in rows
        ]

    def retire_device(self, mac):
        """Retire + unassign a device (issue #63, D9): Remove in the
        dashboard. Its readings stay logged. If it reports again,
        get_or_create_device brings it back active and unassigned."""
        self.conn.execute(
            "UPDATE devices SET active = 0, location_id = NULL WHERE mac = ?",
            (mac,),
        )
        self.conn.commit()

    def get_retired_node_ids(self):
        """node_ids whose current device is retired (issue #63, D9).

        A node's current device is the device_id of its latest
        reading. Retired devices are excluded from the silence +
        NaN checks and from the recommendation average, the same
        way hidden nodes were — a removed device never reports
        again, so flagging it would be a permanent false alarm.
        """
        rows = self.conn.execute(
            """SELECT DISTINCT r.node_id
            FROM readings r
            INNER JOIN (
                SELECT node_id, MAX(ts) AS max_ts
                FROM readings
                GROUP BY node_id
            ) m ON r.node_id = m.node_id AND r.ts = m.max_ts
            INNER JOIN devices d ON d.mac = r.device_id
            WHERE d.active = 0"""
        ).fetchall()
        return {r[0] for r in rows}

    def get_device(self, mac):
        """A device row as a dict, or None. (issue #63)"""
        row = self.conn.execute(
            "SELECT mac, display_name, location_id, fw_version, sensor_type, active, display_number FROM devices WHERE mac = ?",
            (mac,),
        ).fetchone()
        if row is None:
            return None
        return {"mac": row[0], "display_name": row[1], "location_id": row[2], "fw_version": row[3], "sensor_type": row[4], "active": row[5], "display_number": row[6]}

    def _next_display_number(self):
        """Lowest unused display number 1..8, or None if full (issue #63, D10).

        Numbers are never reused — a retired device keeps its number,
        so if it reports again (D9) there is no collision. 8 matches
        the gateway's MAX_TRACKED_NODES. A device that gets None is
        still tracked, it just has no number to blink.
        """
        used = {r[0] for r in self.conn.execute(
            "SELECT display_number FROM devices WHERE display_number IS NOT NULL"
        ).fetchall()}
        for n in range(1, 9):
            if n not in used:
                return n
        return None

    def get_or_create_device(self, mac, display_name, sensor_type=None):
        """Look up a device by MAC; create it unassigned if new (issue #63, D7).

        A new device is active with no location until it is assigned. If the
        device exists but was retired (active = 0) and reports again, it
        comes back active and unassigned (D9).
        """
        device = self.get_device(mac)
        if device is None:
            number = None if mac == GATEWAY_MAC else self._next_display_number()
            self.conn.execute(
                """INSERT INTO devices (mac, display_name, location_id, fw_version, sensor_type, active, display_number)
                    VALUES (?, ?, NULL, NULL, ?, 1, ?)""",
                (mac, display_name, sensor_type, number),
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

    def _record_ecobee_node(self, alias, part, kind, display_name,
                            location_type, sensor_type, temp_c,
                            humidity, ts, battery_percent=None):
        """Create one ecobee node on first sight and store one reading.

        The device ID is stable and name-free (ecobee:Home:thermostat
        or ecobee:Home:<accessory id>), so renaming a room in ecobee
        does not split its history. The node ID and location slug use
        hyphens instead of colons because the dashboard puts both in
        URLs without encoding them. One location per device matters:
        get_location_sensors() returns the latest reading per
        location, so Kitchen must not share the pantry ESP32 location.

        Creation is first-sight only. An existing device keeps its
        location, active flag, display number, and temperature
        offset, and its location keeps the dashboard's name, type,
        and zone -- promoting a thermostat from Other to Indoor must
        survive every later poll. A retired (removed) device stores
        nothing: unlike an ESP32, the poller would otherwise undo
        Remove five minutes later. An active but unassigned device
        still logs with no location, like an unknown ESP32.
        """
        device_id = f"ecobee:{alias}:{part}"
        node_id = f"ecobee-{alias.lower()}-{part}"
        row = self.conn.execute(
            "SELECT location_id, active, temp_offset_c FROM devices WHERE mac = ?",
            (device_id,),
        ).fetchone()
        if row is None:
            # Adopt the deterministic slug if it is already there:
            # Forget deletes only the device, so a forgotten ecobee
            # comes back to its own location and history.
            location = self.get_location_by_slug(node_id)
            if location is None:
                cur = self.conn.execute(
                    """INSERT INTO locations (slug, display_name, type, zone_role)
                        VALUES (?, ?, ?, ?)""",
                    (node_id, display_name, location_type,
                    ECOBEE_ZONES[alias]),
                )
                location_id = cur.lastrowid
            else:
                location_id = location["id"]
            # display_number stays NULL: synthetic devices must never
            # enter get_display_mapping() or a gateway LED command.
            self.conn.execute(
                """INSERT INTO devices
                    (mac, display_name, location_id, fw_version,
                    sensor_type, active, display_number, temp_offset_c)
                    VALUES (?, ?, ?, NULL, ?, 1, NULL, 0.0)""",
                (device_id, node_id, location_id, sensor_type),
            )
            row = (location_id, 1, 0.0)
        location_id, active, offset = row
        if not active or temp_c is None:
            return None
        location = (self.get_location(location_id)
                    if location_id is not None else None)
        if location is None:
            location_id = None
        # Exact-timestamp dedup: recording the same poll twice is a
        # no-op, and the caller gets no duplicate queue item. Real
        # polls are minutes apart, so this cannot drop a real one.
        if self.conn.execute(
            "SELECT 1 FROM readings WHERE device_id = ? AND ts = ? LIMIT 1",
            (device_id, ts),
        ).fetchone():
            return None
        # The dashboard offset applies before storage, as it does for
        # ESP32 readings in main.py. Thermostat status stays raw.
        temp_c = float(temp_c) + float(offset or 0.0)
        self.conn.execute(
            """INSERT INTO readings
                (node_id, ts, temp_c, humidity, batt_v, fw_version,
                device_id, location_id, battery_percent)
                VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?)""",
            (node_id, ts, temp_c, humidity, device_id, location_id,
             battery_percent),
        )
        return {
            "alias": alias, "kind": kind, "device_id": device_id,
            "node_id": node_id, "location_id": location_id,
            "slug": location["slug"] if location else None,
            "display_name": location["display_name"] if location else None,
            "type": location["type"] if location else None,
            "zone_role": location["zone_role"] if location else None,
            "temp_c": temp_c, "humidity": humidity, "ts": ts,
            "battery_percent": battery_percent,
        }

    def record_ecobee_reading(self, reading):
        """Store one thermostat poll and return the new node readings.

        ``reading`` is ecobee.EcobeeReading; database.py does not
        import ecobee.py, it only reads the plain values. The latest
        status, thermostat history, and remote history commit or
        roll back together. Remotes start Indoor with NULL humidity.
        The thermostat starts Other with temperature and humidity:
        tracked in admin and history, but outside the recommendation
        until its history proves it is not an average of its remotes.

        Status updates even if the thermostat node was removed or its
        current temperature is missing, because season and Settings
        do not depend on the node card. The returned dicts are only
        readings actually stored, with the current dashboard type
        and zone, so the poller can queue them for the recommender
        and skip Other, None, and unassigned nodes itself.
        """
        if reading.name not in ECOBEE_ZONES:
            raise ValueError(f"unknown ecobee alias: {reading.name}")
        ts = _utc_iso(reading.updated_at)
        stored = []
        with self.conn:
            self.conn.execute(
                """INSERT INTO thermostat_status
                    (alias, updated_at, mode, running, current_temp_c,
                    target_temp_c, heating_threshold_c,
                    cooling_threshold_c, humidity)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(alias) DO UPDATE SET
                        updated_at = excluded.updated_at,
                        mode = excluded.mode,
                        running = excluded.running,
                        current_temp_c = excluded.current_temp_c,
                        target_temp_c = excluded.target_temp_c,
                        heating_threshold_c = excluded.heating_threshold_c,
                        cooling_threshold_c = excluded.cooling_threshold_c,
                        humidity = excluded.humidity""",
                (reading.name, ts, reading.mode, reading.running,
                reading.current_temp_c, reading.target_temp_c,
                reading.heating_threshold_c,
                reading.cooling_threshold_c, reading.humidity),
            )
            item = self._record_ecobee_node(
                reading.name, "thermostat", "thermostat",
                f"{reading.name} Thermostat", "other",
                "ecobee thermostat", reading.current_temp_c,
                reading.humidity, ts)
            if item is not None:
                stored.append(item)
            for remote in reading.remotes:
                item = self._record_ecobee_node(
                    reading.name, remote.accessory_id, "remote",
                    remote.name, "indoor", "ecobee remote",
                    remote.temp_c, None, ts,
                    battery_percent=remote.battery_percent)
                if item is not None:
                    stored.append(item)
        return stored

    def record_lacrosse_sensors(self, sensors):
        """Store one La Crosse poll; return new timestamps inserted.

        ``sensors`` are lacrosse.LaCrosseSensor values; database.py
        does not import lacrosse.py, it only reads the plain values.
        Every known sensor is created on first sight, even with no
        readings, so the stale desk display and offline rain sensor
        have nodes for the dashboard to show stale later. Defaults
        are first-sight only: dashboard name, type, zone, location,
        active flag, and temperature offset all stand on later polls.

        devices.mac is synthetic (lacrosse:<key>) because admin
        getters return it. The private cloud ID goes only to
        lacrosse_identities, which no getter selects. If hardware
        is replaced or moved in the app, the current known sensor
        wins the mapping and location history continues.

        A retired (removed) sensor stores nothing, so polling can
        never undo Remove. Forget deletes only the device, so the
        next poll recreates it at its deterministic location, like
        an ecobee. Display number and firmware stay NULL.

        Overlapping 15-minute polls are idempotent. A timestamp is
        inserted once; a later poll may fill fields that were NULL
        (the fence reports often, and cloud fields need not all
        arrive together), but never overwrites a stored value or
        moves an old row to a new location. Rain value and unit
        fill together. This only stores data: nothing here feeds
        the official recommendation, suspects, or alerts.
        """
        inserted = 0
        with self.conn:
            for sensor in sensors or ():
                definition = sensor.definition
                device_id = f"lacrosse:{definition.key}"
                node_id = f"lacrosse-{definition.key}"
                row = self.conn.execute(
                    """SELECT location_id, active, temp_offset_c
                        FROM devices WHERE mac = ?""",
                    (device_id,),
                ).fetchone()
                if row is None:
                    location = self.get_location_by_slug(node_id)
                    if location is None:
                        cur = self.conn.execute(
                            """INSERT INTO locations
                                (slug, display_name, type, zone_role)
                                VALUES (?, ?, ?, ?)""",
                            (node_id, definition.display_name,
                            definition.location_type, definition.zone),
                        )
                        location_id = cur.lastrowid
                    else:
                        location_id = location["id"]
                    sensor_type = (f"lacrosse {sensor.model}"
                                if sensor.model else "lacrosse")
                    self.conn.execute(
                        """INSERT INTO devices
                            (mac, display_name, location_id, fw_version,
                            sensor_type, active, display_number,
                            temp_offset_c)
                            VALUES (?, ?, ?, NULL, ?, 1, NULL, 0.0)""",
                        (device_id, node_id, location_id, sensor_type),
                    )
                    row = (location_id, 1, 0.0)
                location_id, active, offset = row
                if not active:
                    continue
                self.conn.execute(
                    """DELETE FROM lacrosse_identities
                        WHERE cloud_device_id = ? AND sensor_key != ?""",
                    (sensor.cloud_device_id, definition.key),
                )
                self.conn.execute(
                    """INSERT INTO lacrosse_identities
                        (sensor_key, cloud_device_id) VALUES (?, ?)
                        ON CONFLICT(sensor_key) DO UPDATE SET
                            cloud_device_id = excluded.cloud_device_id""",
                    (definition.key, sensor.cloud_device_id),
                )
                if (location_id is not None
                        and self.get_location(location_id) is None):
                    location_id = None
                for reading in sensor.readings:
                    ts = _utc_iso(reading.updated_at)
                    temp_c = (None if reading.temp_c is None else
                            float(reading.temp_c) + float(offset or 0.0))
                    values = (temp_c, reading.humidity,
                            reading.pressure_mbar,
                            reading.wind_speed_kmh,
                            reading.wind_heading_deg,
                            reading.rain_value, reading.rain_unit)
                    exists = self.conn.execute(
                        """SELECT 1 FROM readings
                            WHERE device_id = ? AND ts = ? LIMIT 1""",
                        (device_id, ts),
                    ).fetchone()
                    if exists:
                        self.conn.execute(
                            """UPDATE readings SET
                                temp_c = COALESCE(temp_c, ?),
                                humidity = COALESCE(humidity, ?),
                                pressure_mbar = COALESCE(pressure_mbar, ?),
                                wind_speed_kmh = COALESCE(wind_speed_kmh, ?),
                                wind_heading_deg =
                                    COALESCE(wind_heading_deg, ?),
                                rain_unit = CASE WHEN rain_value IS NULL
                                    THEN ? ELSE rain_unit END,
                                rain_value = COALESCE(rain_value, ?)
                                WHERE device_id = ? AND ts = ?""",
                            (*values[:5], values[6], values[5],
                            device_id, ts),
                        )
                        continue
                    self.conn.execute(
                        """INSERT INTO readings
                            (node_id, ts, temp_c, humidity, batt_v,
                            fw_version, device_id, location_id,
                            battery_percent, pressure_mbar,
                            wind_speed_kmh, wind_heading_deg,
                            rain_value, rain_unit)
                            VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, NULL,
                                    ?, ?, ?, ?, ?)""",
                        (node_id, ts, values[0], values[1], device_id,
                        location_id, *values[2:]),
                    )
                    inserted += 1
        return inserted

    def get_thermostat_statuses(self):
        """Latest ecobee status by alias: {alias: status dict}."""
        rows = self.conn.execute(
            """SELECT alias, updated_at, mode, running, current_temp_c,
                    target_temp_c, heating_threshold_c,
                    cooling_threshold_c, humidity
            FROM thermostat_status ORDER BY alias"""
        ).fetchall()
        return {
            r[0]: {
                "alias": r[0], "updated_at": r[1], "mode": r[2],
                "running": r[3], "current_temp_c": r[4],
                "target_temp_c": r[5], "heating_threshold_c": r[6],
                "cooling_threshold_c": r[7], "humidity": r[8],
            }
            for r in rows
        }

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

    def clear_node_status(self, node_id):
        # A node sending readings is definitively out of OTA mode.
        self.conn.execute(
            "DELETE FROM node_status WHERE node_id = ?", (node_id,)
        )
        self.conn.commit()

    def close(self):
        self.conn.close()
        