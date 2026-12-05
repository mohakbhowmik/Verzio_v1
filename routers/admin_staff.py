"""
admin_staff.py: staff accounts (founder only) and a staff member's own password.

    GET  /admin/staff                     staff list, add form, recent activity
    POST /admin/staff                     add a technician (name, phone, first password)
    POST /admin/staff/{id}/toggle         switch an account off / on (off = signed out at once)
    POST /admin/staff/{id}/password       set a new password (signs them out everywhere)
    GET  /admin/me/password               a staff member changes their own password
    POST /admin/me/password

/admin/staff is founder-only: technicians are stopped by the middleware (staff_access.py).
"""
import logging

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.orm import Session

from activity_log import log_event
from database import ActivityEvent, Business, get_db
from owner.owner_auth import _cookie_secure, hash_password, verify_password
from staff_access import (MIN_STAFF_PASSWORD, ROLES, STAFF_COOKIE, STAFF_SESSION_HOURS, StaffAccount,
                          StaffBusiness, identity, is_founder, new_staff_token)
from whatsapp_client import canonical_phone, is_real_phone

logger = logging.getLogger("VERZIO_ADMIN_STAFF")
router = APIRouter(prefix="/admin", tags=["admin-staff"])
templates = Jinja2Templates(directory="templates")
STAFF_EVENTS = ("business_created", "onboarding_link_created", "owner_password_reset_link", "setup_checklist",
                "staff_signin", "staff_added", "staff_switched", "staff_password")


def _staff_page(request: Request, db: Session, error: str | None = None, notice: str | None = None,
                form: dict | None = None, status: int = 200):
    counts = dict(db.query(StaffBusiness.staff_id, func.count(StaffBusiness.business_id))
                  .group_by(StaffBusiness.staff_id).all())
    staff = db.query(StaffAccount).order_by(StaffAccount.is_active.desc(), StaffAccount.name.asc()).all()
    names = dict(db.query(Business.id, Business.name).all())
    events = (db.query(ActivityEvent).filter(ActivityEvent.event_type.in_(STAFF_EVENTS))
              .order_by(ActivityEvent.created_at.desc()).limit(40).all())
    return templates.TemplateResponse(
        request=request, name="admin2/staff.html",
        context={"who": identity(request), "active": "staff", "staff": staff, "counts": counts, "roles": ROLES,
                 "events": events, "names": names, "error": error, "notice": notice,
                 "form": form or {"name": "", "phone": ""}, "minimum": MIN_STAFF_PASSWORD},
        status_code=status)


@router.get("/staff", response_class=HTMLResponse)
def staff_page(request: Request, db: Session = Depends(get_db)):
    return _staff_page(request, db, notice=request.query_params.get("notice"))


@router.post("/staff", response_class=HTMLResponse)
def add_staff(request: Request, db: Session = Depends(get_db), name: str = Form(""), phone: str = Form(""),
              password: str = Form("")):
    form = {"name": name.strip(), "phone": phone.strip()}
    digits = canonical_phone(phone, "Asia/Kolkata")
    if not form["name"]:
        return _staff_page(request, db, error="Type their name.", form=form, status=400)
    if not is_real_phone(digits):
        return _staff_page(request, db, error="Type their mobile number, e.g. 98765 43210. They log in with it.",
                           form=form, status=400)
    if len(password) < MIN_STAFF_PASSWORD:
        return _staff_page(request, db, error=f"Give them a first password of at least {MIN_STAFF_PASSWORD} characters.",
                           form=form, status=400)
    if db.query(StaffAccount).filter(StaffAccount.phone == digits).first():
        return _staff_page(request, db, error="Someone on your staff already logs in with that number.",
                           form=form, status=400)
    db.add(StaffAccount(name=form["name"], phone=digits, password_hash=hash_password(password), role="technician"))
    db.commit()
    log_event(db=db, event_type="staff_added", status="info", message=f"Founder added {form['name']} as a technician")
    return RedirectResponse(url="/admin/staff?notice=" + f"{form['name']} can now log in with {digits}.",
                            status_code=303)


@router.post("/staff/{staff_id}/toggle")
def toggle_staff(staff_id: int, db: Session = Depends(get_db)):
    staff = db.get(StaffAccount, staff_id)
    if staff is not None:
        staff.is_active = not staff.is_active
        db.commit()
        log_event(db=db, event_type="staff_switched", status="warning",
                  message=f"Founder switched {staff.name}'s account {'on' if staff.is_active else 'off'}")
    return RedirectResponse(url="/admin/staff", status_code=303)


@router.post("/staff/{staff_id}/password", response_class=HTMLResponse)
def set_staff_password(staff_id: int, request: Request, db: Session = Depends(get_db), password: str = Form("")):
    staff = db.get(StaffAccount, staff_id)
    if staff is None:
        return RedirectResponse(url="/admin/staff", status_code=303)
    if len(password) < MIN_STAFF_PASSWORD:
        return _staff_page(request, db, error=f"New password: at least {MIN_STAFF_PASSWORD} characters.", status=400)
    staff.password_hash = hash_password(password)
    db.commit()
    log_event(db=db, event_type="staff_password", status="warning", message=f"Founder set a new password for {staff.name}")
    return RedirectResponse(url="/admin/staff?notice=" + f"New password set for {staff.name}. They've been signed out.",
                            status_code=303)


# ------------------------------------------------------------------------
# A staff member's own password
# ------------------------------------------------------------------------

def _me_page(request: Request, **extra):
    return templates.TemplateResponse(request=request, name="admin2/me_password.html",
                                      context={"who": identity(request), "active": "password",
                                               "minimum": MIN_STAFF_PASSWORD, **extra})


@router.get("/me/password", response_class=HTMLResponse)
def me_password_page(request: Request):
    if is_founder(request):
        return RedirectResponse(url="/admin/password", status_code=303)
    return _me_page(request, done=request.query_params.get("done") == "1")


@router.post("/me/password", response_class=HTMLResponse)
def me_change_password(request: Request, db: Session = Depends(get_db), current_password: str = Form(""),
                       new_password: str = Form(""), confirm_password: str = Form("")):
    if is_founder(request):
        return RedirectResponse(url="/admin/password", status_code=303)
    staff = db.get(StaffAccount, identity(request)["staff_id"])
    if staff is None or not verify_password(current_password, staff.password_hash):
        return _me_page(request, error="Your current password isn't right.")
    if len(new_password) < MIN_STAFF_PASSWORD:
        return _me_page(request, error=f"Use at least {MIN_STAFF_PASSWORD} characters.")
    if new_password != confirm_password:
        return _me_page(request, error="The two new passwords don't match.")
    staff.password_hash = hash_password(new_password)
    db.commit()
    log_event(db=db, event_type="staff_password", status="info", message=f"{staff.name} changed their password")
    response = RedirectResponse(url="/admin/me/password?done=1", status_code=303)
    # Other devices are signed out; keep this one signed in.
    response.set_cookie(STAFF_COOKIE, new_staff_token(staff), max_age=int(STAFF_SESSION_HOURS * 3600),
                        httponly=True, samesite="strict", secure=_cookie_secure(request), path="/admin")
    return response
