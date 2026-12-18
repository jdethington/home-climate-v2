"""Data retention jobs (issue #62): hourly + daily aggregates, raw prune.

Three modes, one script:
- --hourly: aggregate the just-completed hour (the hour before now).
- --daily: aggregate yesterday (the complete day) and prune raw
  readings older than 5 years.
- --backfill: aggregate every complete hour/day present in readings
  (first run after deploy; also repairs holes after a Pi outage).

The jobs are idempotent (INSERT OR REPLACE) and the timers are
Persistent, so a missed run fires on boot and leaves no holes.
"""

import argparse
from datetime import datetime, timedelta, timezone

import yaml

from database import Database

DEFAULT_CONFIG_PATH = "config.yaml"


def load_config(path=DEFAULT_CONFIG_PATH):
    with open(path) as f:
        return yaml.safe_load(f)


def last_completed_hour(now):
    """The ISO hour string for the hour before `now` (the last
    hour that has fully ended)."""
    hour = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    return hour.strftime("%Y-%m-%dT%H:00:00")


def yesterday(now):
    """The ISO date string for the day before `now`."""
    return (now.date() - timedelta(days=1)).isoformat()


def run_hourly(db, now=None):
    now = now or datetime.now(timezone.utc)
    hour = last_completed_hour(now)
    rows = db.aggregate_hourly(hour)
    print(f"Aggregated hour {hour}: {rows} location rows.")
    return rows


def run_daily(db, now=None):
    now = now or datetime.now(timezone.utc)
    day = yesterday(now)
    rows = db.aggregate_daily(day)
    pruned = db.prune_readings()
    snapshots = db.prune_comparison_snapshots()
    print(f"Aggregated day {day}: {rows} location rows.")
    print(f"Pruned {pruned} raw readings older than 5 years.")
    print(f"Pruned {snapshots} comparison snapshots older than 5 years.")
    return rows, pruned


def run_backfill(db):
    hours, days = db.backfill_aggregates()
    print(f"Backfilled {hours} hourly rows and {days} daily rows.")
    return hours, days


def main():
    parser = argparse.ArgumentParser(description="Aggregate readings + prune raw (#62).")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--hourly", action="store_true",
                        help="Aggregate the just-completed hour.")
    parser.add_argument("--daily", action="store_true",
                        help="Aggregate yesterday and prune raw older than 5 years.")
    parser.add_argument("--backfill", action="store_true",
                        help="Aggregate every complete hour/day in readings.")
    args = parser.parse_args()
    if not (args.hourly or args.daily or args.backfill):
        parser.error("one of --hourly, --daily, --backfill is required")
    config = load_config(args.config)
    db = Database(config.get("database", {}).get("path", "homeclimate.db"))
    try:
        if args.hourly:
            run_hourly(db)
        if args.daily:
            run_daily(db)
        if args.backfill:
            run_backfill(db)
    finally:
        db.close()


if __name__ == "__main__":
    main()
    