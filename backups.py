"""
backups.py
================================================================================
VERZIO STUDIO: NIGHTLY DATABASE BACKUPS
================================================================================
Once a day, at or after BACKUP_HOUR_IST (default 3 am India time), the scheduler
saves a consistent copy of the SQLite database next to it:

    /app/data/backups/verzio-YYYY-MM-DD.db     (on the persistent volume)

and deletes the oldest so BACKUP_KEEP copies stay (default 14 = two weeks).
SQLite's online backup is used, so the copy is consistent even while the app
is writing. A failed backup is logged as an error event (shows on Overview)
and retried on the next scheduler tick.

These copies live on the same server. They protect against mistakes and a
damaged database file, NOT against losing the server: download the latest one
from Admin → System now and then (or after onboarding a batch of businesses)
and keep it off the server.
"""
import logging
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger("VERZIO_BACKUPS")

IST = timedelta(hours=5, minutes=30)
PREFIX = "verzio-"
_last_fail: datetime | None = None      # retry a failed backup at most once an hour


def _keep() -> int:
    try:
        return max(1, int(os.getenv("BACKUP_KEEP", "14")))
    except ValueError:
        return 14


def _hour() -> int:
    try:
        return min(23, max(0, int(os.getenv("BACKUP_HOUR_IST", "3"))))
    except ValueError:
        return 3


def database_file() -> Path | None:
    from database import engine
    if engine.url.get_backend_name() != "sqlite" or not engine.url.database:
        return None
    path = Path(engine.url.database)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    return path


def backup_dir() -> Path | None:
    db = database_file()
    if db is None:
        return None
    return Path(os.getenv("BACKUP_DIR") or (db.parent / "backups"))


def list_backups() -> list[Path]:
    folder = backup_dir()
    if folder is None or not folder.is_dir():
        return []
    return sorted(folder.glob(f"{PREFIX}*.db"), key=lambda p: p.name, reverse=True)


def status() -> dict:
    """For Admin → System: when the last backup ran and how many are kept."""
    files = list_backups()
    last = files[0] if files else None
    last_at = datetime.utcfromtimestamp(last.stat().st_mtime) if last else None
    stale = last_at is None or datetime.utcnow() - last_at > timedelta(hours=26)
    return {"count": len(files), "keep": _keep(), "last": last, "last_at": last_at,
            "last_ist": (last_at + IST) if last_at else None, "stale": stale,
            "size_mb": round(last.stat().st_size / 1024 / 1024, 1) if last else 0}


def make_backup(now: datetime | None = None) -> Path:
    """Write today's (India date) backup and prune old ones. Returns the new file."""
    src = database_file()
    if src is None or not src.exists():
        raise FileNotFoundError("SQLite database file not found")
    folder = backup_dir()
    folder.mkdir(parents=True, exist_ok=True)
    day = ((now or datetime.utcnow()) + IST).date().isoformat()
    target = folder / f"{PREFIX}{day}.db"
    tmp = folder / f".{PREFIX}{day}.tmp"
    source = sqlite3.connect(str(src))
    try:
        dest = sqlite3.connect(str(tmp))
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()
    os.replace(tmp, target)
    for old in list_backups()[_keep():]:
        try:
            old.unlink()
        except OSError:
            logger.warning("Could not delete old backup %s", old.name)
    return target


async def run(db) -> str:
    """Scheduler job: back up once a day after BACKUP_HOUR_IST."""
    if os.getenv("BACKUPS", "on").strip().lower() == "off" or database_file() is None:
        return "off"
    now_ist = datetime.utcnow() + IST
    if now_ist.hour < _hour():
        return "not yet"
    folder = backup_dir()
    if folder is not None and (folder / f"{PREFIX}{now_ist.date().isoformat()}.db").exists():
        return "done today"
    global _last_fail
    if _last_fail is not None and datetime.utcnow() - _last_fail < timedelta(hours=1):
        return "waiting to retry"
    from activity_log import log_event
    try:
        path = make_backup()
    except Exception as exc:
        _last_fail = datetime.utcnow()
        logger.exception("Nightly backup failed")
        log_event(db=db, event_type="backup", status="error",
                  message=f"Nightly backup failed: {type(exc).__name__}")
        return "failed"
    _last_fail = None
    kept = len(list_backups())
    log_event(db=db, event_type="backup", status="success",
              message=f"Nightly backup saved ({kept} kept, {round(path.stat().st_size / 1024 / 1024, 1)} MB)")
    return "saved"
