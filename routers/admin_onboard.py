"""
admin_onboard.py: the 4-step "Add a business" flow and "My businesses".

    GET  /admin/my                               businesses this person may see (technician: only theirs)
    GET  /admin/new-business                     steps 1-3: café & owner, what they bought, hours
    POST /admin/new-business                     saves, then opens step 4
    GET  /admin/new-business/{id}                step 4: connect WhatsApp, set-password link, checklist
    POST /admin/new-business/{id}/connect-link   new WhatsApp connect link (+ Send on WhatsApp)
    POST /admin/new-business/{id}/password-link  new set-password link for the owner (+ Send on WhatsApp)
    POST /admin/new-business/{id}/checklist      save the "before you leave the café" boxes
    POST /admin/new-business/{id}/check          ask Meta now whether the number is live

Open to the founder and to technicians (staff_access.py). A technician only ever
sees the businesses they added. Prices are shown as plan names, never totals.
"""
import logging
import os
import secrets
from datetime import date, timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from activity_log import log_event
from database import Business, Owner, get_db
from owner.owner_auth import hash_password
from staff_access import (CHECKLIST, BusinessPlan, SetupChecklist, StaffBusiness, business_for,
                          identity, is_founder, visible_business_ids)
from whatsapp_client import canonical_phone, is_real_phone, normalize_phone

logger = logging.getLogger("VERZIO_ADMIN_ONBOARD")
router = APIRouter(prefix="/admin", tags=["admin-onboard"])
templates = Jinja2Templates(directory="templates")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://verzio.codes").rstrip("/")
TZ = "Asia/Kolkata"
DAYS = [("mon", "Mon"), ("tue", "Tue"), ("wed", "Wed"), ("thu", "Thu"), ("fri", "Fri"), ("sat", "Sat"), ("sun", "Sun")]

TYPES = [("cafe", "Café"), ("salon", "Salon / spa"), ("clinic", "Clinic"), ("other", "Other")]
PRODUCTS = [("loyalty", "Loyalty", "Points and rewards on WhatsApp"),
            ("book", "Book", "Appointments on WhatsApp"),
            ("both", "Book + Loyalty", "Both on one number")]
# From the price list (claude/verzio-price-list.md). Pilot: one product ₹5,000, two ₹7,500.
PRICES = {
    "pilot":   {"loyalty": 5000, "book": 5000, "both": 7500},
    "monthly": {"loyalty": 1299, "book": 1499, "both": 2499},
    "yearly":  {"loyalty": 12999, "book": 14999, "both": 24999},
    "test":    {"loyalty": 0, "book": 0, "both": 0},
}
PLANS = [("pilot", "Pilot", "90 days, money-back guarantee"), ("monthly", "Monthly", "Billed every month"),
         ("yearly", "Yearly", "12 months for the price of 10"), ("test", "Test", "No charge")]
FIRST_REWARD = {"cafe": "Free coffee", "salon": "₹100 off your next visit", "clinic": "Thank-you gift",
                "other": "Thank-you gift"}
TIPS = {
    1: "Ask for the WhatsApp number the business already uses with customers. That is the number we connect.",
    2: "Pilot: 90 days, money back if Verzio brings in less than the pilot price. Agree the average bill out loud before you type it.",
    3: "Use the hours on their board. Loyalty points aren't given outside these hours, so get them right.",
    4: "Do the connect step on their laptop with their phone beside you. Don't leave until every box is ticked.",
}


def _first(name: str) -> str:
    return (name or "").split()[0] if (name or "").strip() else ""


def _hhmm(raw: str, default: str) -> str:
    raw = (raw or "").strip()
    try:
        h, m = raw.split(":")
        h, m = int(h), int(m)
        if 0 <= h < 24 and 0 <= m < 60:
            return f"{h:02d}:{m:02d}"
    except ValueError:
        pass
    return default


def _ctx(request: Request, **extra) -> dict:
    return {"who": identity(request), "types": TYPES, "products": PRODUCTS, "plans": PLANS,
            "days": DAYS, "tips": TIPS, "prices": PRICES, **extra}


# ------------------------------------------------------------------------
# My businesses
# ------------------------------------------------------------------------

def _status(db: Session, biz: Business) -> dict:
    from whatsapp_accounts import WhatsAppAccount
    from whatsapp_health import WhatsAppHealth
    acct = db.query(WhatsAppAccount).filter(WhatsAppAccount.business_id == biz.id).first()
    health = db.get(WhatsAppHealth, biz.id)
    if health is not None and health.state == "offline":
        return {"key": "offline", "label": "Offline"}
    if acct is not None and acct.status == "connected":
        return {"key": "live", "label": "Live"}
    return {"key": "waiting", "label": "Not connected yet"}


@router.get("/my", response_class=HTMLResponse)
def my_businesses(request: Request, db: Session = Depends(get_db)):
    ids = visible_business_ids(request, db)
    query = db.query(Business)
    if ids is not None:
        query = query.filter(Business.id.in_(ids or [-1]))
    rows = []
    for biz in query.order_by(Business.id.desc()).all():
        plan = db.get(BusinessPlan, biz.id)
        checklist = db.get(SetupChecklist, biz.id)
        rows.append({"biz": biz, "plan": plan, "status": _status(db, biz),
                     "done": len(checklist.done or []) if checklist else 0})
    return templates.TemplateResponse(request=request, name="admin2/my_businesses.html",
                                      context=_ctx(request, rows=rows, total=len(CHECKLIST), active="my"))


# ------------------------------------------------------------------------
# Steps 1-3
# ------------------------------------------------------------------------

def _blank_form() -> dict:
    return {"name": "", "kind": "cafe", "owner_name": "", "owner_phone": "", "owner_email": "",
            "product": "loyalty", "plan": "pilot", "avg_bill": "", "start_date": date.today().isoformat(),
            "open": "09:00", "close": "21:00", "closed": [], "custom_price": ""}


@router.get("/new-business", response_class=HTMLResponse)
def new_business_page(request: Request):
    f = _blank_form()
    # Sales -> Demo day -> "Add this business" opens this page filled in from the lead.
    q = request.query_params
    for k in ("name", "owner_name", "owner_phone", "avg_bill", "start_date", "sales_lead"):
        if q.get(k):
            f[k] = q.get(k)[:120]
    if q.get("kind") in dict(TYPES):
        f["kind"] = q.get("kind")
    if q.get("product") in PRICES["pilot"]:
        f["product"] = q.get("product")
    return templates.TemplateResponse(request=request, name="admin2/new_business.html",
                                      context=_ctx(request, f=f, error=None, step=1, active="new"))


@router.post("/new-business", response_class=HTMLResponse)
async def create_business(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    f = {k: (form.get(k) or "").strip() for k in ("name", "kind", "owner_name", "owner_phone", "owner_email",
                                                  "product", "plan", "avg_bill", "start_date", "open", "close",
                                                  "custom_price")}
    f["closed"] = [d for d, _ in DAYS if form.get(f"closed_{d}") == "on"]
    f["sales_lead"] = (form.get("sales_lead") or "").strip()
    f["kind"] = f["kind"] if f["kind"] in dict(TYPES) else "other"
    f["product"] = f["product"] if f["product"] in PRICES["pilot"] else "loyalty"
    f["plan"] = f["plan"] if f["plan"] in PRICES else "pilot"
    f["owner_email"] = f["owner_email"].lower()

    def fail(message: str, step: int):
        return templates.TemplateResponse(request=request, name="admin2/new_business.html",
                                          context=_ctx(request, f=f, error=message, step=step, active="new"),
                                          status_code=400)

    if not f["name"]:
        return fail("Type the business name.", 1)
    if not f["owner_name"]:
        return fail("Type the owner's name.", 1)
    phone = canonical_phone(f["owner_phone"], TZ)
    if not is_real_phone(phone):
        return fail("Type the owner's WhatsApp number, e.g. 98765 43210.", 1)
    if f["owner_email"] and ("@" not in f["owner_email"] or "." not in f["owner_email"].split("@")[-1]):
        return fail("That email doesn't look right. Leave it empty if they don't have one.", 1)
    if f["owner_email"] and db.query(Owner).filter(Owner.email.ilike(f["owner_email"])).first():
        return fail("That email already logs in to another business. Use a different one, or leave it empty.", 1)
    phone_taken = db.query(Owner).filter(Owner.phone_number == phone).first() is not None
    if phone_taken and not f["owner_email"]:
        return fail("This WhatsApp number already logs in to another business. Add the owner's email "
                    "so they can log in to this one with it.", 1)

    price = PRICES[f["plan"]][f["product"]]
    if f["custom_price"] and is_founder(request):        # technicians always get the list price
        try:
            price = int(f["custom_price"].replace("₹", "").replace(",", ""))
        except ValueError:
            price = -1
        if not 0 <= price <= 1000000:
            return fail("Type the agreed price in rupees (e.g. 7000), or leave it empty for the list price.", 2)

    loyalty = f["product"] in ("loyalty", "both")
    avg_bill = None
    start = date.today()
    if f["plan"] == "pilot":
        if loyalty:
            try:
                avg_bill = int(f["avg_bill"].replace("₹", "").replace(",", ""))
            except ValueError:
                avg_bill = 0
            if not 20 <= avg_bill <= 100000:
                return fail("Type the average bill you agreed with the owner, in rupees (e.g. 450).", 2)
        try:
            start = date.fromisoformat(f["start_date"]) if f["start_date"] else date.today()
        except ValueError:
            return fail("Pick the pilot start date.", 2)

    open_t, close_t = _hhmm(f["open"], "09:00"), _hhmm(f["close"], "21:00")
    if open_t >= close_t:
        return fail("Closing time must be after opening time.", 3)
    if len(f["closed"]) == 7:
        return fail("The business can't be closed every day. Untick at least one day.", 3)

    email = f["owner_email"] or f"{phone}@login.verzio.codes"
    if db.query(Owner).filter(Owner.email.ilike(email)).first():
        email = f"{phone}.{secrets.token_hex(2)}@login.verzio.codes"
    who = identity(request)

    biz = Business(
        name=f["name"], whatsapp_business_phone_number_id=f"pending-{secrets.token_hex(4)}",
        manager_phone_number=phone, timezone=TZ, is_active=True, accepting_bookings=True,
        max_parallel_bookings=1, slot_interval=30, advance_booking_days=14, enable_service_selection=True,
        approval_mode="manual", holidays=[],
        operational_hours={d: [open_t, close_t] for d, _ in DAYS if d not in f["closed"]},
        notification_preferences={"whatsapp_owner": True, "whatsapp_customer": True},
    )
    try:
        db.add(biz)
        db.flush()
        db.add(Owner(business_id=biz.id, full_name=f["owner_name"], email=email,
                     phone_number=None if phone_taken else phone,
                     # Nobody knows this password: the owner sets their own with the set-password link.
                     password_hash=hash_password(secrets.token_urlsafe(24)), is_active=True))
        end = start + timedelta(days=90) if f["plan"] == "pilot" else None
        db.add(BusinessPlan(business_id=biz.id, kind=f["plan"], products=f["product"], business_type=f["kind"],
                            price=price, start_date=start.isoformat(),
                            end_date=end.isoformat() if end else None, avg_bill=avg_bill, created_by=who["name"]))
        if who["staff_id"]:
            db.add(StaffBusiness(business_id=biz.id, staff_id=who["staff_id"]))
        db.add(SetupChecklist(business_id=biz.id, done=[]))
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Could not add business '%s'", f["name"])
        return fail("That business couldn't be saved. Check the number and email, then try again.", 1)

    if loyalty:
        _switch_on_loyalty(db, biz, f, start, avg_bill, price)
    if f["sales_lead"].isdigit():
        from sales.models import SalesLead
        lead = db.get(SalesLead, int(f["sales_lead"]))
        if lead is not None and lead.business_id is None:
            from sales.engine import link_business
            link_business(db, lead, biz.id)

    products = dict((k, l) for k, l, _ in PRODUCTS)[f["product"]]
    log_event(db=db, event_type="business_created", status="info",
              message=f"{who['name']} added {biz.name} ({products}, {dict((k, l) for k, l, _ in PLANS)[f['plan']]})",
              business_id=biz.id)
    logger.info("Business '%s' (id=%s) added by %s", biz.name, biz.id, who["name"])
    return RedirectResponse(url=f"/admin/new-business/{biz.id}", status_code=303)


def _switch_on_loyalty(db: Session, biz: Business, f: dict, start: date, avg_bill: int | None,
                       price: int | None = None) -> None:
    """Loyalty with ready-made rewards for the business type (owners can change them later)."""
    from loyalty import engine as L
    from loyalty.models import LoyaltyReward
    row = L.ensure_settings(db, biz)
    row.enabled = True
    row.mode = "with_booking" if f["product"] == "both" else "only"
    row.points_per_visit = 10
    row.welcome_bonus = 10
    if avg_bill:
        row.avg_bill = avg_bill
    days = {"pilot": 90, "monthly": 30, "yearly": 365}.get(f["plan"])
    row.plan = "active" if days else "trial"
    row.paid_until = (start + timedelta(days=days)).isoformat() if days else None
    # What the owner's Results page compares against: the real monthly price (a yearly plan ÷ 12);
    # pilots show the list monthly price they will move to after day 90.
    if f["plan"] == "monthly" and price is not None:
        row.monthly_amount = price
    elif f["plan"] == "yearly" and price is not None:
        row.monthly_amount = round(price / 12)
    else:
        row.monthly_amount = PRICES["monthly"]["loyalty"]
    if not db.query(LoyaltyReward).filter(LoyaltyReward.business_id == biz.id).first():
        # Welcome 10 + 10 a visit: the first reward arrives on the 3rd visit.
        db.add(LoyaltyReward(business_id=biz.id, name=FIRST_REWARD[f["kind"]], points=40))
    db.commit()


# ------------------------------------------------------------------------
# Step 4: connect & check
# ------------------------------------------------------------------------

def _setup_page(request: Request, db: Session, biz: Business, **extra):
    owner = db.query(Owner).filter(Owner.business_id == biz.id).first()
    checklist = db.get(SetupChecklist, biz.id)
    return templates.TemplateResponse(
        request=request, name="admin2/setup.html",
        context=_ctx(request, biz=biz, owner=owner, plan=db.get(BusinessPlan, biz.id), status=_status(db, biz),
                     checklist=CHECKLIST, done=set(checklist.done or []) if checklist else set(),
                     step=4, active="my", **extra),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/new-business/{business_id}", response_class=HTMLResponse)
def setup_page(business_id: int, request: Request, db: Session = Depends(get_db)):
    biz = business_for(request, db, business_id)
    return _setup_page(request, db, biz, saved=request.query_params.get("saved") == "1")


def _wa(phone: str, text: str) -> str | None:
    digits = normalize_phone(phone)
    return f"https://wa.me/{digits}?text={quote(text)}" if digits else None


@router.post("/new-business/{business_id}/connect-link", response_class=HTMLResponse)
def connect_link(business_id: int, request: Request, db: Session = Depends(get_db)):
    from whatsapp_accounts import create_onboarding_link
    biz = business_for(request, db, business_id)
    owner = db.query(Owner).filter(Owner.business_id == biz.id).first()
    link = create_onboarding_link(db, biz.id)
    url = f"{PUBLIC_BASE_URL}/onboard/{link.token}"
    who = identity(request)
    log_event(db=db, event_type="onboarding_link_created", status="info",
              message=f"{who['name']} created a WhatsApp connect link", business_id=biz.id)
    text = (f"Hi {_first(owner.full_name if owner else '')}, here is your link to connect your WhatsApp to Verzio. "
            f"Please open it on a laptop, with your phone next to you:\n{url}")
    return _setup_page(request, db, biz, connect_url=url,
                       connect_wa=_wa(biz.manager_phone_number, text))


@router.post("/new-business/{business_id}/password-link", response_class=HTMLResponse)
def password_link(business_id: int, request: Request, db: Session = Depends(get_db)):
    from account_security import RESET_LINK_HOURS, create_reset_link
    biz = business_for(request, db, business_id)
    owner = db.query(Owner).filter(Owner.business_id == biz.id).first()
    if owner is None:
        return _setup_page(request, db, biz, error="This business has no owner login yet.")
    link = create_reset_link(db, owner.id)
    url = f"{PUBLIC_BASE_URL}/owner/reset/{link.token}"
    who = identity(request)
    log_event(db=db, event_type="owner_password_reset_link", status="info",
              message=f"{who['name']} created a set-password link for the owner", business_id=biz.id)
    text = (f"Hi {_first(owner.full_name)}, welcome to Verzio! Set your password for the Verzio portal here. "
            f"The link works once, for {RESET_LINK_HOURS} hours:\n{url}")
    return _setup_page(request, db, biz, password_url=url,
                       password_wa=_wa(owner.phone_number or biz.manager_phone_number, text))


@router.post("/new-business/{business_id}/checklist")
async def save_checklist(business_id: int, request: Request, db: Session = Depends(get_db)):
    biz = business_for(request, db, business_id)
    form = await request.form()
    done = [key for key, _ in CHECKLIST if form.get(key) == "on"]
    row = db.get(SetupChecklist, biz.id) or SetupChecklist(business_id=biz.id, done=[])
    row.done = done
    db.merge(row)
    db.commit()
    who = identity(request)
    log_event(db=db, event_type="setup_checklist", status="info",
              message=f"{who['name']} ticked {len(done)} of {len(CHECKLIST)} setup checks", business_id=biz.id)
    return RedirectResponse(url=f"/admin/new-business/{biz.id}?saved=1", status_code=303)


@router.post("/new-business/{business_id}/check")
async def check_now(business_id: int, request: Request, db: Session = Depends(get_db)):
    biz = business_for(request, db, business_id)
    try:
        import whatsapp_health
        await whatsapp_health.check_business(db, biz.id, alert=False)
    except Exception:
        logger.exception("Setup check failed for business_id=%s", biz.id)
    return RedirectResponse(url=f"/admin/new-business/{biz.id}", status_code=303)
