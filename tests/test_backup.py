"""Tests for polestar.backup: WAL-safe gzipped online backups, mode 0600, pruning, stdout streaming, and is_due."""

import gzip
import io
import os
import sqlite3
import stat
import time
from pathlib import Path

import pytest

from polestar import backup
from polestar.collect import connect, store

VIN = "TESTVIN0123456789"


def make_db(path: str | Path) -> sqlite3.Connection:
    db = connect(str(path))
    store(db, VIN, "battery", {"timestamp": {"seconds": 1000}, "metaEventId": "e1", "batteryChargeLevelPercentage": 72})
    db.commit()
    return db


def read_gzip_sqlite_count(gz_bytes: bytes, tmp_path: Path) -> int:
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(gz_bytes))
    conn = sqlite3.connect(str(restored))
    try:
        return conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    finally:
        conn.close()


def test_backup_db_creates_valid_private_gzip_and_handles_spaces(tmp_path: Path) -> None:
    db_path = tmp_path / "telemetry.db"
    db = make_db(db_path)  # keep live WAL connection open
    try:
        dest = tmp_path / "my backups"
        out, kept = backup.backup_db(db_path, dest, keep=14, now=1_700_000_000)
        assert kept == 1
        assert out.exists() and out.parent == dest and out.name.endswith(".db.gz")
        assert stat.S_IMODE(dest.stat().st_mode) == 0o700
        assert stat.S_IMODE(out.stat().st_mode) == 0o600
        assert read_gzip_sqlite_count(out.read_bytes(), tmp_path) == 1
        assert list(dest.glob(".tmp-backup-*")) == []
    finally:
        db.close()


def test_backup_db_prunes_oldest_copies_to_keep(tmp_path: Path) -> None:
    db_path = tmp_path / "telemetry.db"
    make_db(db_path).close()
    dest = tmp_path / "backups"
    dest.mkdir()
    for i in (1, 2, 3):
        p = dest / f"telemetry-2020010{i}-0000.db.gz"
        p.write_bytes(b"old")
        os.utime(p, (1000 + i, 1000 + i))

    out, kept = backup.backup_db(db_path, dest, keep=2, now=1_700_000_000)
    names = sorted(p.name for p in dest.glob("telemetry-*.db.gz"))
    assert kept == 2
    assert len(names) == 2
    assert out.name in names
    assert "telemetry-20200103-0000.db.gz" in names


def test_backup_db_collision_adds_seconds_suffix(tmp_path: Path) -> None:
    db_path = tmp_path / "telemetry.db"
    make_db(db_path).close()
    dest = tmp_path / "backups"
    out1, _ = backup.backup_db(db_path, dest, keep=14, now=1_700_000_005)
    out2, kept = backup.backup_db(db_path, dest, keep=14, now=1_700_000_005)
    assert out1 != out2 and kept == 2 and out2.exists()


def test_backup_stdout_streams_valid_gzip_and_cleans_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "telemetry.db"
    db = make_db(db_path)
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir()
    monkeypatch.setattr(backup.tempfile, "gettempdir", lambda: str(tmp_dir))
    try:
        buf = io.BytesIO()
        backup.backup_stdout(db_path, out=buf)
        assert read_gzip_sqlite_count(buf.getvalue(), tmp_path) == 1
        assert list(tmp_dir.iterdir()) == []
    finally:
        db.close()


def test_is_due(tmp_path: Path) -> None:
    dest = tmp_path / "backups"
    assert backup.is_due(dest, interval_hours=24, now=10_000) is True
    dest.mkdir()
    assert backup.is_due(dest, interval_hours=24, now=10_000) is True

    p = dest / "telemetry-20260101-0000.db.gz"
    p.write_bytes(b"ok")
    now = time.time()
    os.utime(p, (now - 3600, now - 3600))
    assert backup.is_due(dest, interval_hours=24, now=now) is False
    assert backup.is_due(dest, interval_hours=1, now=now) is True


def test_backup_main_uses_toml_and_env_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from polestar import collect

    db_path = tmp_path / "telemetry.db"
    make_db(db_path).close()
    toml_dest = tmp_path / "toml-backups"
    env_dest = tmp_path / "env-backups"
    cfg_path = tmp_path / "c.toml"
    cfg_path.write_text(f"""
db_path = "{db_path}"
[backup]
dir = "{toml_dest}"
keep = 2
""")
    monkeypatch.setattr(collect, "DB_PATH", None)
    monkeypatch.setenv("CONFIG_PATH", str(cfg_path))
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    monkeypatch.delenv("BACKUP_KEEP", raising=False)
    monkeypatch.setattr("sys.argv", ["backup"])
    backup.main()
    assert len(list(toml_dest.glob("telemetry-*.db.gz"))) == 1

    monkeypatch.setenv("BACKUP_DIR", str(env_dest))
    backup.main()
    assert len(list(env_dest.glob("telemetry-*.db.gz"))) == 1
