# #62 Data retention — design (LOCKED Dec 4, 2026, Jacob)

Issue: raw 5-min readings kept **5 years** (Jacob, Dec 4, 2026 — the
issue text says 2 years; Jacob changed it to 5), then pruned.
Hourly averages forever, daily high/low/averages. Aggregates per
location (builds after #63). /api/history picks the table by range.

## Decisions

### D1 — Aggregate tables (migration 9)

- `readings_hourly`: location_id INTEGER, hour TEXT, temp_avg REAL,
  temp_min REAL, temp_max REAL, humidity_avg REAL, sample_count INTEGER,
  PRIMARY KEY (location_id, hour).
  Hour key: ISO hour "2026-12-04T10:00:00"
  (strftime('%Y-%m-%dT%H:00:00', ts)).
- `readings_daily`: location_id INTEGER, date TEXT, temp_high REAL,
  temp_low REAL, temp_avg REAL, humidity_avg REAL, sample_count INTEGER,
  PRIMARY KEY (location_id, date).
  Date key: "2026-12-04" (strftime('%Y-%m-%d', ts)).
- All UTC — readings are stored in UTC.

### D2 — What counts in an aggregate

- Temp avg/min/max use non-NULL temp_c only. humidity_avg uses
  non-NULL humidity only. sample_count = COUNT(temp_c).
- NULL temp and NULL humidity always coincide (the node sends both as
  Not a Number (NaN) together — see get_nan_streak), so COUNT(temp_c) is the honest
  count of readings that contributed.
- An hour/day with zero valid readings produces NO row (not a row of
  NULLs). A gap stays a gap; the backfill can fill it later if data
  arrives.

### D3 — Aggregation is pure SQL, idempotent

- aggregate_hourly(hour) and aggregate_daily(date) are single
  INSERT OR REPLACE ... SELECT statements grouping readings by
  location + hour/date. Running twice gives the same row.
- A Pi outage leaves no holes: the next run re-aggregates any
  hour/day in the backfill window.

### D4 — When jobs run

- Hourly job: aggregates the just-completed hour. Timer at :05 past
  each hour, Persistent=true (a missed run fires on boot).
- Daily job: aggregates yesterday (the complete day) + prunes raw
  readings older than 2 years. Timer daily at 00:10, Persistent=true.
- One script pi/aggregate.py with --hourly / --daily / --backfill
  modes. --backfill aggregates every complete hour/day from Nov 2026
  to now (first run after deploy).

### D5 — Prune

- DELETE FROM readings WHERE datetime(ts) < datetime('now', '-5 years').
  Rides with the daily job. No VACUUM — freed pages get reused, DB
  size stabilizes after the first prune cycle (per the issue).
  At 1,440 rows/day, 5 years is ~2.6M rows (~400 MB) at full size.

### D6 — /api/history picks the table by range

- hours <= 72 (3 days) -> raw readings.
- 72 < hours <= 2160 (90 days) -> readings_hourly.
- hours > 2160 -> readings_daily.
- Raw is capped at 72h by the table choice (a longer request gets
  hourly/daily, never a giant raw dump).
- /api/history takes node_id; aggregates are per location_id, so the
  endpoint maps node_id -> location_id from the node's latest reading
  (same lookup the Remove endpoint already uses).
- Response shape stays {ts, temp_c, humidity}; hourly rows add
  temp_min/temp_max, daily rows add temp_high/temp_low (extra fields
  the charts ignore, available for #60).

## Modules

1. Schema + migration 9 (readings_hourly + readings_daily).
2. Aggregation functions + backfill + prune (database.py).
3. Job script + systemd timers (pi/aggregate.py, two timers).
4. /api/history picks the table by range (dashboard.py + a
   get_history(location_id, hours) database method, testable).
5. README + Pull Request (PR).
