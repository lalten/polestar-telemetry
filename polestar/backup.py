"""WAL-safe online SQLite backup, gzipped with mode 0600 and retention pruning.

Usage:
  python -m polestar.backup                    # writes telemetry-YYYYMMDD-HHMM.db.gz into BACKUP_DIR / [backup] dir (or <db dir>/backups)
  python -m polestar.backup --dest DIR --keep 14
  python -m polestar.backup --stdout           # stream gzipped backup to stdout (for host-side copies via docker compose exec)
"""

import argparse
import gzip
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

StrPath = str | os.PathLike[str]


def _backup_to_temp(db_path: StrPath, directory: StrPath) -> Path:
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-backup-", suffix=".db", dir=directory)
    os.close(fd)
    os.chmod(tmp_path, 0o600)
    src = sqlite3.connect(str(db_path), timeout=30)
    dst = sqlite3.connect(tmp_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return Path(tmp_path)


def _list_backups(dest_dir: StrPath) -> list[Path]:
    dest = Path(dest_dir)
    if not dest.is_dir():
        return []
    files = [p for p in dest.glob("telemetry-*.db.gz") if p.is_file()]
    return sorted(files, key=lambda p: (p.stat().st_mtime, p.name), reverse=True)


def is_due(dest_dir: StrPath, interval_hours: float = 24, now: float | None = None) -> bool:
    """True when no backup exists in `dest_dir` or the newest is at least `interval_hours` old."""
    backups = _list_backups(dest_dir)
    if not backups:
        return True
    current = time.time() if now is None else now
    return (current - backups[0].stat().st_mtime) >= interval_hours * 3600


def backup_db(db_path: StrPath, dest_dir: StrPath, keep: int = 14, now: float | None = None) -> tuple[Path, int]:
    """Create a gzipped online backup in `dest_dir` (0700, file 0600) and prune beyond `keep`.

    Returns `(out_path, kept_count)`."""
    dest = Path(dest_dir)
    os.makedirs(dest, mode=0o700, exist_ok=True)
    ts = datetime.now(UTC) if now is None else datetime.fromtimestamp(now, UTC)
    out = dest / f"telemetry-{ts.strftime('%Y%m%d-%H%M')}.db.gz"
    if out.exists():
        out = dest / f"telemetry-{ts.strftime('%Y%m%d-%H%M-%S')}.db.gz"

    tmp_db = None
    tmp_gz = None
    try:
        tmp_db = _backup_to_temp(db_path, dest)
        fd, tmp_gz_str = tempfile.mkstemp(prefix=".tmp-backup-", suffix=".db.gz", dir=dest)
        tmp_gz = Path(tmp_gz_str)
        os.chmod(tmp_gz, 0o600)
        with (
            os.fdopen(fd, "wb") as raw_out,
            gzip.GzipFile(fileobj=raw_out, mode="wb") as gz_out,
            open(tmp_db, "rb") as src,
        ):
            shutil.copyfileobj(src, gz_out)
        os.replace(tmp_gz, out)
        os.chmod(out, 0o600)
        tmp_gz = None
    finally:
        for p in (tmp_db, tmp_gz):
            if p is not None:
                try:
                    os.unlink(p)
                except OSError:
                    pass

    backups = _list_backups(dest)
    if keep > 0:
        for old in backups[keep:]:
            old.unlink()
        backups = backups[:keep]
    return out, len(backups)


def backup_stdout(db_path: StrPath, out: BinaryIO | None = None) -> None:
    """Create an online SQLite backup in a private temp file and stream gzip bytes to `out` (default stdout)."""
    target = sys.stdout.buffer if out is None else out
    tmp_db = _backup_to_temp(db_path, tempfile.gettempdir())
    try:
        with open(tmp_db, "rb") as src, gzip.GzipFile(fileobj=target, mode="wb") as gz_out:
            shutil.copyfileobj(src, gz_out)
    finally:
        try:
            os.unlink(tmp_db)
        except OSError:
            pass


def main() -> None:
    from . import collect, config

    cfg = config.load()
    path = collect.db_path(cfg)
    bcfg = cfg["backup"]
    default_dest = bcfg["dir"] or os.path.join(os.path.dirname(path) or ".", "backups")
    ap = argparse.ArgumentParser(description="Create a gzipped online SQLite backup.")
    ap.add_argument("--dest", default=default_dest, help="destination directory")
    ap.add_argument("--keep", type=int, default=bcfg["keep"], help="number of backups to keep (0 disables pruning)")
    ap.add_argument("--stdout", action="store_true", help="stream gzipped backup to stdout")
    args = ap.parse_args()

    if args.stdout:
        backup_stdout(path)
    else:
        out, kept = backup_db(path, args.dest, keep=args.keep)
        print(f"backup written: {out} ({kept} kept)")


if __name__ == "__main__":
    main()
