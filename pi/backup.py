"""Nightly backup (issue #53): snapshot the database + config, upload
to each configured destination.

The database is snapshotted with SQLite's online backup API, so the
copy is consistent even while the logging service is writing (WAL).
The snapshot is gzipped, the config is copied alongside, and both are
timestamped. Destinations are a config list: rclone remotes
("rclone:drive:homeclimate-backups") for cloud, plain paths
("/media/piadmin/USB/backups") for a local drive. A failed upload
never deletes the local staging copy.
Old backups are pruned on every run: local staging and local destinations
keep keep_local_days (7), cloud remotes keep keep_cloud_days (30) via
`rclone delete --min-age`. `--prune-only` runs just the prune.
`--restore FILE --to PATH` restores a gzipped backup after verifying it
(gzip + PRAGMA integrity_check); it works even without config.yaml.
"""

import argparse
import gzip
import os
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone

import yaml

DEFAULT_CONFIG_PATH = "config.yaml"


def timestamp_now(now=None):
    """UTC timestamp for backup filenames: 2026-11-26T020000Z."""
    now = now or datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H%M%SZ")


def backup_database(db_path, dest_path):
    """Consistent snapshot of a live SQLite DB (online backup API).

    The source is opened read-only, so a wrong path fails loudly
    instead of creating an empty DB. Works while the logging service
    is writing — no need to stop anything.
    """
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        if os.path.exists(dest_path):
            os.remove(dest_path)
        dst = sqlite3.connect(dest_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def gzip_file(src_path, dest_path):
    """Compress src_path to dest_path (.gz), removing the original."""
    with open(src_path, "rb") as f_in, gzip.open(dest_path, "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)
    os.remove(src_path)


def backup_config(config_path, dest_path):
    """Copy the config file (tiny, plain copy).

    Plain copy, not copy2: the staged file's mtime must be the backup time,
    not config.yaml's last-edit time — rclone's --min-age prune compares
    against the remote file's modified time.
    """
    shutil.copy(config_path, dest_path)


def upload_to_destination(local_path, destination):
    """Upload one file to a destination. Returns True on success.

    A destination starting with "rclone:" is a cloud remote — uploaded
    with `rclone copy` (never deletes on the remote). Anything else is
    a local directory path — plain copy, but only if the directory
    exists: a missing USB mount must skip, not silently copy onto the
    Pi's SD card.
    """
    if destination.startswith("rclone:"):
        remote = destination[len("rclone:"):]
        try:
            result = subprocess.run(
                ["rclone", "copy", local_path, remote],
                capture_output=True, text=True,
            )
        except FileNotFoundError:
            print("backup: rclone not installed — skipping cloud upload")
            return False
        if result.returncode != 0:
            print(f"backup: rclone copy to {remote} failed: "
                  f"{result.stderr.strip()}")
            return False
        return True
    if not os.path.isdir(destination):
        print(f"backup: local destination {destination} not present — skipping")
        return False
    shutil.copy2(local_path, destination)
    return True

_STAMP_RE = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{6}Z)")


def parse_backup_timestamp(filename):
    """UTC datetime from a backup filename's stamp, or None if it has none."""
    m = _STAMP_RE.search(os.path.basename(filename))
    if not m:
        return None
    return datetime.strptime(m.group(1), "%Y-%m-%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def prune_local_dir(directory, keep_days, now=None, dry_run=False):
    """Delete backup files in directory older than keep_days (by filename stamp).

    Files without a backup timestamp are never touched. Returns the names deleted.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=keep_days)
    deleted = []
    if not os.path.isdir(directory):
        return deleted
    for name in sorted(os.listdir(directory)):
        ts = parse_backup_timestamp(name)
        if ts is None or ts >= cutoff:
            continue
        path = os.path.join(directory, name)
        if dry_run:
            print(f"[dry run] would delete {path}")
        else:
            os.remove(path)
            print(f"backup: deleted old local backup {path}")
        deleted.append(name)
    return deleted


def prune_remote(remote, keep_days, dry_run=False):
    """Delete files on an rclone remote older than keep_days. Returns True on success.

    Uses `rclone delete --min-age`, which compares against the remote file's
    modified time — set from the staged file's mtime at upload, which is the
    backup time (see backup_config).
    """
    if dry_run:
        print(f"[dry run] would delete files older than {keep_days}d from {remote}")
        return True
    try:
        result = subprocess.run(
            ["rclone", "delete", "--min-age", f"{keep_days}d", remote],
            capture_output=True, text=True,
        )
    except FileNotFoundError:
        print("backup: rclone not installed — skipping cloud prune")
        return False
    if result.returncode != 0:
        print(f"backup: rclone delete on {remote} failed: {result.stderr.strip()}")
        return False
    print(f"backup: pruned files older than {keep_days}d from {remote}")
    return True


def prune_backups(config, now=None, dry_run=False):
    """Prune old backups everywhere: staging + local destinations (keep_local_days),
    rclone destinations (keep_cloud_days). Returns (deleted_local, pruned_remotes)."""
    backup_cfg = config.get("backup", {})
    keep_local = backup_cfg.get("keep_local_days", 7)
    keep_cloud = backup_cfg.get("keep_cloud_days", 30)
    local_dir = backup_cfg.get("local_dir", "backups")
    deleted = prune_local_dir(local_dir, keep_local, now=now, dry_run=dry_run)
    pruned = []
    for dest in backup_cfg.get("destinations", []):
        if dest.startswith("rclone:"):
            if prune_remote(dest[len("rclone:"):], keep_cloud, dry_run=dry_run):
                pruned.append(dest)
        else:
            deleted.extend(prune_local_dir(dest, keep_local, now=now, dry_run=dry_run))
    return deleted, pruned


def run_backup(config, config_path=DEFAULT_CONFIG_PATH, now=None, dry_run=False):
    """One backup cycle: snapshot, gzip, config copy, upload each file, prune old backups."""
    backup_cfg = config.get("backup", {})
    local_dir = backup_cfg.get("local_dir", "backups")
    db_path = config.get("database", {}).get("path", "homeclimate.db")
    stamp = timestamp_now(now)
    os.makedirs(local_dir, exist_ok=True)
    db_tmp = os.path.join(local_dir, f"homeclimate-{stamp}.db")
    db_gz = db_tmp + ".gz"
    cfg_dest = os.path.join(local_dir, f"config-{stamp}.yaml")
    if dry_run:
        print(f"[dry run] would back up {db_path} -> {db_gz}")
        print(f"[dry run] would copy {config_path} -> {cfg_dest}")
        for dest in backup_cfg.get("destinations", []):
            print(f"[dry run] would upload to {dest}")
        prune_backups(config, now=now, dry_run=True)
        return []
    backup_database(db_path, db_tmp)
    gzip_file(db_tmp, db_gz)
    backup_config(config_path, cfg_dest)
    print(f"backup: {db_gz} + {cfg_dest} staged in {local_dir}")
    uploaded = []
    for dest in backup_cfg.get("destinations", []):
        for path in (db_gz, cfg_dest):
            if upload_to_destination(path, dest):
                uploaded.append((path, dest))
                print(f"backup: uploaded {os.path.basename(path)} -> {dest}")
    prune_backups(config, now=now)
    return uploaded

def restore_backup(backup_gz_path, dest_path):
    """Restore a gzipped backup to dest_path. Returns (rows, latest_ts).

    Decompresses to a temp file, verifies it opens as SQLite and passes
    PRAGMA integrity_check, then moves it into place. A failed restore
    never leaves a partial file at dest_path. The live database is never
    touched unless dest_path IS the live path — stop the homeclimate
    service first in that case.
    """
    tmp_path = dest_path + ".tmp"
    try:
        with gzip.open(backup_gz_path, "rb") as f_in, open(tmp_path, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
        conn = sqlite3.connect(tmp_path)
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise ValueError(f"integrity check failed: {integrity}")
            rows = conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
            latest = conn.execute("SELECT MAX(ts) FROM readings").fetchone()[0]
        finally:
            conn.close()
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise
    os.replace(tmp_path, dest_path)
    print(f"backup: restored {backup_gz_path} -> {dest_path} "
          f"({rows} readings, latest {latest})")
    return rows, latest

def load_config(path=DEFAULT_CONFIG_PATH):
    with open(path) as f:
        return yaml.safe_load(f)


def main():
    parser = argparse.ArgumentParser(description="Nightly backup (#53).")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--dry-run", action="store_true",
                        help="Print what would be backed up; write and upload nothing.")
    parser.add_argument("--prune-only", action="store_true",
                        help="Only prune old backups; stage and upload nothing.")
    parser.add_argument("--restore", metavar="FILE",
                        help="Restore a gzipped backup FILE to the path given by --to.")
    parser.add_argument("--to", metavar="PATH", default=None,
                        help="Destination path for --restore.")
    args = parser.parse_args()
    if args.restore:
        if not args.to:
            parser.error("--restore requires --to")
        restore_backup(args.restore, args.to)
        return
    config = load_config(args.config)
    if args.prune_only:
        prune_backups(config, dry_run=args.dry_run)
    else:
        run_backup(config, config_path=args.config, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
