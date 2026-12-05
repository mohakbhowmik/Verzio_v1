"""
staff_access.py: admin staff accounts and what each role may open.

Roles
    founder     the ADMIN_USERNAME login from .env (or Admin -> Password). Sees everything.
    technician  a staff account made in Admin -> Staff. Can add a business, set it up
                (connect link, set-password link, checklist) and see ONLY the businesses
                they added. No revenue, subscriptions, pilots, products, messages,
                system pages, owner log-in or delete.

How it is enforced
    admin_auth.admin_auth_middleware checks the staff session cookie and then
    technician_may_open(path). Anything not on the list gets a 403 page, so a new
    admin page added later is founder-only until it is added here on purpose.
    Routes that take a business id also call business_for(), which answers 404 when a
    technician asks for a business they didn't add.

New tables only (admin_staff, staff_businesses, setup_checklists, business_plans):
safe on a live database.
"""
import hashlib
import hmac
import os
import re
import time
from datetime import datetime

from fastapi import HTTPException, Request
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, JSON, String

from database import Base, Business, SessionLocal, engine
from settings import SECRET_KEY

STAFF_COOKIE = "verzio_staff_session"
STAFF_SESSION_HOURS = float(os.getenv("STAFF_SESSION_HOURS", "12"))
MIN_STAFF_PASSWORD = 10
ROLES = {"technician": "Technician"}


class StaffAccount(Base):
    __tablename__ = "admin_staff"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    phone = Column(String, unique=True, nullable=False, index=True)     # login, digits with country code
    password_hash = Column(String, nullable=False)
    role = Column(String, default="technician", nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_login_at = Column(DateTime, nullable=True)


class StaffBusiness(Base):
    """Which technician added a business. Businesses the founder adds have no row."""
    __tablename__ = "staff_businesses"
    business_id = Column(Integer, ForeignKey("businesses.id"), primary_key=True)
    staff_id = Column(Integer, ForeignKey("admin_staff.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class SetupChecklist(Base):
    __tablename__ = "setup_checklists"
    business_id = Column(Integer, ForeignKey("businesses.id"), primary_key=True)
    done = Column(JSON, default=list, nullable=False)                    # keys from CHECKLIST
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class BusinessPlan(Base):
    """What the business signed up for when it was added (feeds Pilots / Subscriptions later)."""
    __tablename__ = "business_plans"
    business_id = Column(Integer, ForeignKey("businesses.id"), primary_key=True)
    kind = Column(String, nullable=False)                                # pilot | monthly | yearly | test
    products = Column(String, nullable=False)                            # loyalty | book | both
    business_type = Column(String, nullable=True)                        # cafe | salon | clinic | other
    price = Column(Integer, default=0, nullable=False)                   # ₹
    start_date = Column(String, nullable=True)                           # YYYY-MM-DD
    end_date = Column(String, nullable=True)                             # pilots: start + 90 days
    avg_bill = Column(Integer, nullable=True)                            # ₹, locked for the pilot guarantee
    created_by = Column(String, nullable=True)                           # "Founder" or the staff member's name
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    pay_method = Column(String, nullable=True)                           # see PAY_METHODS; None = not recorded


CHECKLIST = [
    ("connected", "WhatsApp shows ✅ Connected"),
    ("billing", "Meta billing set to INR and ₹500 UPI added"),
    ("test_scan", "Test scan done: points arrived on your phone"),
    ("qr_stand", "QR stand on the counter"),
    ("staff_shown", "Staff shown how to confirm a reward"),
]

Base.metadata.create_all(bind=engine, tables=[StaffAccount.__table__, StaffBusiness.__table__,
                                              SetupChecklist.__table__, BusinessPlan.__table__])

# How a paying business pays. "autopay" = Razorpay AutoPay / UPI AutoPay mandate (money arrives by itself).
PAY_METHODS = [("upi", "Manual UPI"), ("autopay", "AutoPay (Razorpay / UPI mandate)"),
               ("bank", "Bank transfer"), ("cash", "Cash / cheque")]


def _add_pay_method_column() -> None:
    """business_plans.pay_method was added on 5 Dec 2026; add it to older databases."""
    from sqlalchemy import inspect
    if "pay_method" not in {c["name"] for c in inspect(engine).get_columns("business_plans")}:
        with engine.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE business_plans ADD COLUMN pay_method VARCHAR")


_add_pay_method_column()


# ------------------------------------------------------------------------
# Who is signed in
# ------------------------------------------------------------------------

FOUNDER = {"role": "founder", "name": "Founder", "staff_id": None}


def identity(request: Request) -> dict:
    """Set by the admin middleware. Basic-auth scripts and tests count as the founder."""
    return getattr(request.state, "admin", None) or FOUNDER


def is_founder(request: Request) -> bool:
    return identity(request)["role"] == "founder"


# ------------------------------------------------------------------------
# Staff session cookie: staff:<id>:<exp>:<sig>. The signature includes the
# account's password hash, so a new password signs that person out everywhere.
# ------------------------------------------------------------------------

def _fingerprint(password_hash: str) -> str:
    return hashlib.sha256((password_hash or "").encode("utf-8")).hexdigest()[:16]


def _sign(staff_id: int, exp: int, password_hash: str) -> str:
    payload = f"staff:{staff_id}:{exp}:{_fingerprint(password_hash)}"
    return hmac.new(SECRET_KEY.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def new_staff_token(staff: StaffAccount) -> str:
    exp = int(time.time() + STAFF_SESSION_HOURS * 3600)
    return f"staff:{staff.id}:{exp}:{_sign(staff.id, exp, staff.password_hash)}"


def staff_from_token(token: str | None) -> dict | None:
    """The signed-in staff member as a plain dict, or None. Reads the database so a
    switched-off account or a changed password takes effect on the next click."""
    try:
        kind, id_s, exp_s, sig = (token or "").split(":")
        staff_id, exp = int(id_s), int(exp_s)
    except ValueError:
        return None
    if kind != "staff" or time.time() >= exp:
        return None
    db = SessionLocal()
    try:
        staff = db.get(StaffAccount, staff_id)
        if staff is None or not staff.is_active:
            return None
        if not hmac.compare_digest(sig, _sign(staff.id, exp, staff.password_hash)):
            return None
        return {"role": staff.role, "name": staff.name, "staff_id": staff.id}
    finally:
        db.close()


# ------------------------------------------------------------------------
# What a technician may open. Everything else is founder-only.
# ------------------------------------------------------------------------

_TECHNICIAN_PATHS = [
    re.compile(r"^/admin/my$"),
    re.compile(r"^/admin/new-business$"),
    re.compile(r"^/admin/new-business/\d+$"),
    re.compile(r"^/admin/new-business/\d+/(connect-link|password-link|checklist|check)$"),
    re.compile(r"^/admin/me/password$"),
    # Sales (sales/routes.py): their own calls, demos and week. Each page checks the lead is theirs.
    re.compile(r"^/admin/sales$"),
    re.compile(r"^/admin/sales/(today|demos|me|add|badge)$"),
    re.compile(r"^/admin/sales/lead/\d+/(call|book|notfit|skip)$"),
    re.compile(r"^/admin/sales/lead/\d+/booked/\d+$"),
    re.compile(r"^/admin/sales/demo/\d+$"),
]


def technician_may_open(path: str) -> bool:
    return any(p.match(path) for p in _TECHNICIAN_PATHS)


def business_for(request: Request, db, business_id: int) -> Business:
    """The business, if this person may see it. 404 otherwise (a technician isn't told
    that someone else's business exists)."""
    biz = db.get(Business, business_id)
    if biz is None:
        raise HTTPException(status_code=404, detail="Business not found.")
    who = identity(request)
    if who["role"] != "founder":
        row = db.get(StaffBusiness, business_id)
        if row is None or row.staff_id != who["staff_id"]:
            raise HTTPException(status_code=404, detail="Business not found.")
    return biz


def visible_business_ids(request: Request, db) -> list[int] | None:
    """None = all (founder); otherwise the ids this technician added."""
    who = identity(request)
    if who["role"] == "founder":
        return None
    return [r.business_id for r in db.query(StaffBusiness).filter(StaffBusiness.staff_id == who["staff_id"]).all()]


def find_staff_login(db, login: str, password: str) -> StaffAccount | None:
    """A staff member signs in with their phone number (any format) and password."""
    from owner.owner_auth import verify_password
    from whatsapp_client import canonical_phone
    phone = canonical_phone(login, "Asia/Kolkata")
    if not phone:
        return None
    staff = db.query(StaffAccount).filter(StaffAccount.phone == phone).first()
    if staff is None or not staff.is_active or not verify_password(password or "", staff.password_hash):
        return None
    return staff
