"""Tests for the backup script (issue #53)."""

import gzip
import os
import pytest
import sqlite3
from datetime import datetime, timezone

from backup import (
    timestamp_now, backup_database, gzip_file, backup_config,
    upload_to_destination, run_backup,
    parse_backup_timestamp, prune_local_dir, prune_remote, restore_backup
)

NOW = datetime(2026, 11, 26, 2, 0, tzinfo=timezone.utc)


def make_test_db(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE readings (node_id TEXT, temp_c REAL, ts TEXT)")
    conn.execute("INSERT INTO readings VALUES ('indoor1', 21.5, '2026-11-26T02:00:00+00:00')")
    conn.execute("INSERT INTO readings VALUES ('outdoor1', 15.0, '2026-11-26T02:05:00+00:00')")
    conn.commit()
    conn.close()


def test_timestamp_now():
    assert timestamp_now(NOW) == "2026-11-26T020000Z"


def test_backup_database_copies_rows(tmp_path):
    src = tmp_path / "src.db"
    make_test_db(str(src))
    dst = tmp_path / "dst.db"
    backup_database(str(src), str(dst))
    conn = sqlite3.connect(str(dst))
    rows = conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
    conn.close()
    assert rows == 2


def test_gzip_file_round_trip(tmp_path):
    src = tmp_path / "a.db"
    src.write_bytes(b"hello backup")
    dst = tmp_path / "a.db.gz"
    gzip_file(str(src), str(dst))
    assert not src.exists()
    with gzip.open(str(dst), "rb") as f:
        assert f.read() == b"hello backup"


def test_backup_config(tmp_path):
    src = tmp_path / "config.yaml"
    src.write_text("database:\n  path: homeclimate.db\n")
    dst = tmp_path / "config-2026.yaml"
    backup_config(str(src), str(dst))
    assert dst.read_text() == src.read_text()


def test_upload_to_local_destination(tmp_path):
    src = tmp_path / "homeclimate-2026.db.gz"
    src.write_bytes(b"x")
    dest = tmp_path / "usb"
    dest.mkdir()
    assert upload_to_destination(str(src), str(dest)) is True
    assert (dest / "homeclimate-2026.db.gz").exists()


def test_upload_to_missing_local_destination_skips(tmp_path):
    src = tmp_path / "homeclimate-2026.db.gz"
    src.write_bytes(b"x")
    missing = tmp_path / "not-mounted"
    assert upload_to_destination(str(src), str(missing)) is False
    assert not missing.exists()


def test_upload_to_rclone_without_remote_fails_cleanly(tmp_path):
    src = tmp_path / "homeclimate-2026.db.gz"
    src.write_bytes(b"x")
    assert upload_to_destination(str(src), "rclone:nosuchremote:backups") is False


def test_run_backup_full_cycle(tmp_path):
    db = tmp_path / "homeclimate.db"
    make_test_db(str(db))
    cfg = tmp_path / "config.yaml"
    cfg.write_text("database:\n  path: homeclimate.db\n")
    dest = tmp_path / "usb"
    dest.mkdir()
    config = {
        "database": {"path": str(db)},
        "backup": {
            "local_dir": str(tmp_path / "backups"),
            "destinations": [str(dest)],
        },
    }
    uploaded = run_backup(config, config_path=str(cfg), now=NOW)
    staging = tmp_path / "backups"
    assert (staging / "homeclimate-2026-11-26T020000Z.db.gz").exists()
    assert (staging / "config-2026-11-26T020000Z.yaml").exists()
    assert (dest / "homeclimate-2026-11-26T020000Z.db.gz").exists()
    assert (dest / "config-2026-11-26T020000Z.yaml").exists()
    assert len(uploaded) == 2


def test_parse_backup_timestamp():
    assert parse_backup_timestamp("homeclimate-2026-11-28T014209Z.db.gz") == datetime(2026, 11, 28, 1, 42, 9, tzinfo=timezone.utc)
    assert parse_backup_timestamp("config-2026-11-28T235435Z.yaml") == datetime(2026, 11, 28, 23, 54, 35, tzinfo=timezone.utc)
    assert parse_backup_timestamp("notes.txt") is None
    assert parse_backup_timestamp("homeclimate.db") is None


def test_prune_local_dir_deletes_old_keeps_new(tmp_path):
    old_db = tmp_path / "homeclimate-2026-10-01T000000Z.db.gz"
    old_cfg = tmp_path / "config-2026-10-15T000000Z.yaml"
    new_db = tmp_path / "homeclimate-2026-11-26T020000Z.db.gz"
    new_cfg = tmp_path / "config-2026-11-26T020000Z.yaml"
    notes = tmp_path / "notes.txt"
    for p in (old_db, old_cfg, new_db, new_cfg, notes):
        p.write_bytes(b"x")
    deleted = prune_local_dir(str(tmp_path), 7, now=NOW)
    assert sorted(deleted) == ["config-2026-10-15T000000Z.yaml",
                               "homeclimate-2026-10-01T000000Z.db.gz"]
    assert not old_db.exists() and not old_cfg.exists()
    assert new_db.exists() and new_cfg.exists() and notes.exists()


def test_prune_local_dir_dry_run_deletes_nothing(tmp_path):
    old = tmp_path / "homeclimate-2026-10-01T000000Z.db.gz"
    old.write_bytes(b"x")
    deleted = prune_local_dir(str(tmp_path), 7, now=NOW, dry_run=True)
    assert deleted == ["homeclimate-2026-10-01T000000Z.db.gz"]
    assert old.exists()


def test_prune_remote_uses_min_age(monkeypatch):
    calls = []

    class Result:
        returncode = 0
        stderr = ""

    def fake_run(cmd, capture_output=None, text=None):
        calls.append(cmd)
        return Result()

    monkeypatch.setattr("backup.subprocess.run", fake_run)
    assert prune_remote("drive:homeclimate-backups", 30) is True
    assert calls == [["rclone", "delete", "--min-age", "30d",
                      "drive:homeclimate-backups"]]


def test_backup_config_mtime_is_backup_time(tmp_path):
    src = tmp_path / "config.yaml"
    src.write_text("database:\n  path: homeclimate.db\n")
    old = 1_700_000_000  # Nov 2023, long before any backup
    os.utime(str(src), (old, old))
    dst = tmp_path / "config-2026.yaml"
    backup_config(str(src), str(dst))
    assert dst.read_text() == src.read_text()
    assert dst.stat().st_mtime > src.stat().st_mtime


def test_run_backup_prunes_staging(tmp_path):
    db = tmp_path / "homeclimate.db"
    make_test_db(str(db))
    cfg = tmp_path / "config.yaml"
    cfg.write_text("database:\n  path: homeclimate.db\n")
    dest = tmp_path / "usb"
    dest.mkdir()
    staging = tmp_path / "backups"
    staging.mkdir()
    old = staging / "homeclimate-2026-10-01T000000Z.db.gz"
    old.write_bytes(b"x")
    config = {
        "database": {"path": str(db)},
        "backup": {
            "local_dir": str(staging),
            "keep_local_days": 7,
            "keep_cloud_days": 30,
            "destinations": [str(dest)],
        },
    }
    uploaded = run_backup(config, config_path=str(cfg), now=NOW)
    assert not old.exists()
    assert (staging / "homeclimate-2026-11-26T020000Z.db.gz").exists()
    assert (staging / "config-2026-11-26T020000Z.yaml").exists()
    assert len(uploaded) == 2


def test_restore_backup_round_trip(tmp_path):
    db = tmp_path / "homeclimate.db"
    make_test_db(str(db))
    gz = tmp_path / "homeclimate-2026-11-26T020000Z.db.gz"
    gzip_file(str(db), str(gz))
    dest = tmp_path / "restored.db"
    rows, latest = restore_backup(str(gz), str(dest))
    assert rows == 2
    assert latest == "2026-11-26T02:05:00+00:00"
    conn = sqlite3.connect(str(dest))
    assert conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 2
    conn.close()


def test_restore_backup_rejects_invalid_db(tmp_path):
    bad_gz = tmp_path / "bad.db.gz"
    with gzip.open(str(bad_gz), "wb") as f:
        f.write(b"this is not a sqlite database")
    dest = tmp_path / "restored.db"
    with pytest.raises(sqlite3.DatabaseError):
        restore_backup(str(bad_gz), str(dest))
    assert not dest.exists()


def test_restore_backup_rejects_corrupt_gzip(tmp_path):
    bad_gz = tmp_path / "bad.db.gz"
    bad_gz.write_bytes(b"not gzip at all")
    dest = tmp_path / "restored.db"
    with pytest.raises(gzip.BadGzipFile):
        restore_backup(str(bad_gz), str(dest))
    assert not dest.exists()
