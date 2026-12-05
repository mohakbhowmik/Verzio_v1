from datetime import date
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.templating import Jinja2Templates

from database import (
    engine,
    SessionLocal,
    Business,
    Appointment,
    ActivityEvent,
)

router = APIRouter(
    prefix="/admin/system",
    tags=["Admin System"],
)

templates = Jinja2Templates(directory="templates")


def _resolve_database_file() -> Path:
    db_url = engine.url.database or "verzio_saas.db"
    db_path = Path(db_url)

    if not db_path.is_absolute():
        db_path = Path(__file__).resolve().parents[1] / db_path

    return db_path


@router.get("")
def system_page(request: Request):
    import os
    import shutil
    from datetime import datetime, timedelta

    import backups
    db = SessionLocal()

    try:
        businesses = db.query(Business).count()
        recent_events = (
            db.query(ActivityEvent)
            .order_by(ActivityEvent.created_at.desc())
            .limit(50)
            .all()
        )
        errors_24h = (db.query(ActivityEvent)
                      .filter(ActivityEvent.status == "error",
                              ActivityEvent.created_at >= datetime.utcnow() - timedelta(hours=24)).count())
        try:
            usage = shutil.disk_usage(str(_resolve_database_file().parent))
            disk_free = round(usage.free / 1024 ** 3, 1)
        except OSError:
            disk_free = None
        db_file = _resolve_database_file()
        db_mb = round(db_file.stat().st_size / 1024 / 1024, 1) if db_file.exists() else None
        credit = None
        raw = (os.getenv("AZURE_CREDIT_ENDS") or "").strip()
        if raw:
            try:
                credit = date.fromisoformat(raw)
            except ValueError:
                credit = None

        return templates.TemplateResponse(
            request=request,
            name="system.html",
            context={
                "active_page": "system",
                "businesses": businesses,
                "recent_events": recent_events,
                "errors_24h": errors_24h,
                "disk_free": disk_free, "db_mb": db_mb,
                "backup": backups.status(), "credit": credit,
                "ist": timedelta(hours=5, minutes=30),
                "api_status": "Healthy",
                "database_status": "Connected",
            },
        )

    finally:
        db.close()


@router.get("/backup-latest")
def latest_backup():
    import backups
    files = backups.list_backups()
    if not files:
        raise HTTPException(status_code=404, detail="No nightly backup yet.")
    return FileResponse(path=str(files[0]), filename=files[0].name, media_type="application/x-sqlite3")


@router.get("/backup-db")
def backup_database():
    db_path = _resolve_database_file()

    if not db_path.exists():
        raise HTTPException(status_code=404, detail="Database file not found.")

    return FileResponse(
        path=str(db_path),
        filename=db_path.name,
        media_type="application/x-sqlite3",
    )