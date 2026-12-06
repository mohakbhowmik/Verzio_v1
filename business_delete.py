"""
business_delete.py: Admin -> Business -> "Delete for good" (founder only, password protected).

Removes a business and everything it owns (members, points, bookings, messages, WhatsApp
connection, owner logins, plans, settings), so its WhatsApp number is free to onboard again.

Safety:
- founder only (counter staff and technicians get 403 from admin_auth before reaching here)
- the founder types the business name AND the delete password
- delete password = DELETE_PASSWORD in .env if set, otherwise the admin password
- 5 wrong passwords lock deleting for 15 minutes
- a full database backup is written just before ("before-delete-<id>-<time>.db" in the backups folder)
- sales leads linked to the business are kept and unlinked, not deleted
"""
from __future__ import annotations

import hmac
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from activity_log import log_event
from database import Base, Business, engine, get_db

logger = logging.getLogger("VERZIO_DELETE")
router = APIRouter(prefix="/admin/businesses")
templates = Jinja2Templates(directory="templates")

KEEP_AND_UNLINK = {"sales_leads"}          # rows kept, business_id set to NULL
MAX_TRIES, LOCK_MINUTES = 5, 15
_fails: list[float] = []


def _founder(request: Request) -> None:
    from staff_access import is_founder
    if not is_founder(request):
        raise HTTPException(status_code=403, detail="Founder only")


def password_ok(password: str) -> bool:
    own = os.getenv("DELETE_PASSWORD", "").strip()
    if own:
        return hmac.compare_digest((password or "").encode("utf-8"), own.encode("utf-8"))
    from admin_auth import password_matches
    return password_matches(password or "")


def _locked() -> int:
    """Minutes left on the lock (0 = not locked)."""
    now = time.time()
    _fails[:] = [t for t in _fails if now - t < LOCK_MINUTES * 60]
    if len(_fails) >= MAX_TRIES:
        return max(1, int((LOCK_MINUTES * 60 - (now - _fails[0])) // 60) + 1)
    return 0


def _tables_with_business_id() -> list[str]:
    """Every table in the live database that has a business_id column, children first."""
    insp = inspect(engine)
    live = set(insp.get_table_names())
    ordered = [t.name for t in reversed(Base.metadata.sorted_tables) if t.name in live]
    ordered += sorted(live - set(ordered))
    out = []
    for name in ordered:
        if name == "businesses":
            continue
        try:
            cols = {c["name"] for c in insp.get_columns(name)}
        except Exception:
            continue
        if "business_id" in cols:
            out.append(name)
    return out


def what_goes(db: Session, business_id: int) -> list[tuple[str, int]]:
    counts = []
    for name in _tables_with_business_id():
        n = db.execute(text(f'SELECT COUNT(*) FROM "{name}" WHERE business_id = :b'), {"b": business_id}).scalar()
        if n:
            counts.append((name, int(n)))
    return counts


LABELS = {
    "loyalty_members": "loyalty members", "loyalty_entries": "points history entries", "appointments": "bookings",
    "customer_messages": "WhatsApp messages", "loyalty_claims": "reward claims", "loyalty_rewards": "rewards",
    "services": "services", "staff": "staff", "owners": "owner logins", "whatsapp_accounts": "WhatsApp connection",
    "activity_events": "activity log lines", "subscriptions": "subscriptions", "business_plans": "plans",
    "sales_leads": "sales leads (kept, unlinked)",
}


def _backup(business_id: int) -> str | None:
    try:
        from backups import backup_dir, database_file
        src, folder = database_file(), backup_dir()
        if src is None or folder is None or not src.exists():
            return None
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"before-delete-{business_id}-{datetime.utcnow():%Y%m%d-%H%M%S}.db"
        a = sqlite3.connect(str(src))
        try:
            b = sqlite3.connect(str(target))
            try:
                a.backup(b)
            finally:
                b.close()
        finally:
            a.close()
        return target.name
    except Exception:
        logger.exception("Pre-delete backup failed")
        return None


def delete_everything(db: Session, business_id: int) -> int:
    removed = 0
    for name in _tables_with_business_id():
        if name in KEEP_AND_UNLINK:
            db.execute(text(f'UPDATE "{name}" SET business_id = NULL WHERE business_id = :b'), {"b": business_id})
            continue
        res = db.execute(text(f'DELETE FROM "{name}" WHERE business_id = :b'), {"b": business_id})
        removed += res.rowcount or 0
    db.execute(text("DELETE FROM businesses WHERE id = :b"), {"b": business_id})
    db.commit()
    for forget in ("whatsapp_accounts.forget_cached",):
        try:
            mod, fn = forget.rsplit(".", 1)
            getattr(__import__(mod), fn)(business_id)
        except Exception:
            pass
    return removed


@router.get("/{business_id}/delete-forever", response_class=HTMLResponse)
def confirm_page(business_id: int, request: Request, db: Session = Depends(get_db)):
    _founder(request)
    biz = db.get(Business, business_id)
    if biz is None:
        return RedirectResponse(url="/admin/businesses", status_code=303)
    counts = [(LABELS.get(n, n.replace("_", " ")), c) for n, c in what_goes(db, business_id)]
    return templates.TemplateResponse(request=request, name="admin_delete_business.html", context={
        "biz": biz, "counts": counts, "error": request.query_params.get("error", "")[:200],
        "locked": _locked(), "own_password": bool(os.getenv("DELETE_PASSWORD", "").strip())})


@router.post("/{business_id}/delete-forever")
def delete_forever(business_id: int, request: Request, db: Session = Depends(get_db),
                   confirm_name: str = Form(""), password: str = Form("")):
    _founder(request)
    biz = db.get(Business, business_id)
    back = f"/admin/businesses/{business_id}/delete-forever"
    if biz is None:
        return RedirectResponse(url="/admin/businesses", status_code=303)
    from urllib.parse import quote
    if _locked():
        return RedirectResponse(url=back + "?error=" + quote(f"Too many wrong passwords. Try again in {_locked()} minutes."),
                                status_code=303)
    if confirm_name.strip().lower() != (biz.name or "").strip().lower():
        return RedirectResponse(url=back + "?error=" + quote("The name doesn't match. Type it exactly as shown."),
                                status_code=303)
    if not password_ok(password):
        _fails.append(time.time())
        logger.warning("Wrong delete password for business_id=%s", business_id)
        left = MAX_TRIES - len(_fails)
        msg = "Wrong password." + (f" {left} tries left." if left > 0 else f" Locked for {LOCK_MINUTES} minutes.")
        return RedirectResponse(url=back + "?error=" + quote(msg), status_code=303)
    _fails.clear()
    name = biz.name
    backup = _backup(business_id)
    try:
        removed = delete_everything(db, business_id)
    except Exception:
        db.rollback()
        logger.exception("Delete failed for business_id=%s", business_id)
        return RedirectResponse(url=back + "?error=" + quote("Couldn't delete it. Nothing was changed."), status_code=303)
    log_event(db=db, event_type="business_deleted", status="warning",
              message=f"Founder deleted {name} (#{business_id}) for good: {removed} rows removed"
                      + (f"; backup {backup}" if backup else ""), business_id=None)
    logger.info("Deleted business %s (#%s), %s rows, backup %s", name, business_id, removed, backup)
    note = f"{name} was deleted for good." + (" A backup was saved first." if backup else "")
    return RedirectResponse(url="/admin/businesses?notice=" + quote(note), status_code=303)
