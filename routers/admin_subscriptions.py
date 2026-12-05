from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from database import Business, PaymentRecord, Subscription, get_db
from plans import GRACE_DAYS
from staff_access import PAY_METHODS

router = APIRouter(
    prefix="/admin/subscriptions",
    tags=["Admin Subscriptions"]
)

from plans import PLAN_CHOICES
templates = Jinja2Templates(directory="templates")


def _format_expiry_date(raw_value):
    if not raw_value:
        return None

    if isinstance(raw_value, date):
        return raw_value

    try:
        return datetime.fromisoformat(str(raw_value)).date()
    except ValueError:
        return None


def _subscription_status(subscription: Subscription | None, expiry_date: date | None) -> str:
    if not subscription:
        return "No subscription"

    if expiry_date and expiry_date < date.today():
        return "Expired"

    if subscription.status:
        return subscription.status.replace("_", " ").title()

    return "Active"


def _plan_label(subscription: Subscription | None) -> str:
    if not subscription or not subscription.plan:
        return "Trial"

    return subscription.plan.replace("_", " ").title()


def _latest_subscription_for_business(business: Business, db: Session) -> Subscription | None:
    subscriptions = getattr(business, "subscriptions", None)

    if isinstance(subscriptions, list):
        if not subscriptions:
            return None

        return max(
            subscriptions,
            key=lambda sub: getattr(sub, "updated_at", None) or getattr(sub, "id", 0),
        )

    subscription = getattr(business, "subscription", None)
    if isinstance(subscription, list):
        if not subscription:
            return None

        return max(
            subscription,
            key=lambda sub: getattr(sub, "updated_at", None) or getattr(sub, "id", 0),
        )

    if subscription is not None:
        return subscription

    return (
        db.query(Subscription)
        .filter(Subscription.business_id == business.id)
        .order_by(Subscription.updated_at.desc(), Subscription.id.desc())
        .first()
    )


@router.get("")
def subscriptions_page(request: Request, db: Session = Depends(get_db)):
    import admin_data as A
    from routers.admin_pages import _renewal_dates
    from loyalty.models import LoyaltySettings

    businesses = db.query(Business).order_by(Business.name.asc()).all()
    plans = A.plans_by_business(db)
    products = A.products_of(db)
    renewals = _renewal_dates(db)
    today = date.today()
    last_paid = {}
    for p in db.query(PaymentRecord).order_by(PaymentRecord.id.asc()).all():
        last_paid[p.business_id] = p

    subscription_rows, paying, pilots_done = [], [], []
    for business in businesses:
        subscription = _latest_subscription_for_business(business, db)
        expiry_date = _format_expiry_date(subscription.next_billing_date) if subscription else None

        subscription_rows.append({
            "business": business,
            "subscription": subscription,
            "plan_type": _plan_label(subscription),
            "expiry_date": expiry_date,
            "status_label": _subscription_status(subscription, expiry_date),
        })
        plan = plans.get(business.id)
        if plan is None:
            continue
        due = renewals.get(business.id)
        if plan.kind in ("monthly", "yearly"):
            if due is None:
                state, label = "warn", "No paid-until date"
            elif due < today - timedelta(days=GRACE_DAYS):
                state, label = "offline", "Lapsed"
            elif due < today:
                state, label = "warn", "In grace"
            elif due <= today + timedelta(days=7):
                state, label = "brass", "Renews soon"
            else:
                state, label = "live", "Active"
            paying.append({"biz": business, "plan": plan, "due": due, "state": state, "label": label,
                           "products": A.product_label(products.get(business.id, set())),
                           "monthly": A.monthly_value(plan), "last": last_paid.get(business.id),
                           "custom": A.is_custom_price(plan), "list_price": A.list_price(plan),
                           "pay": plan.pay_method or "", "autopay": plan.pay_method == "autopay"})
        elif plan.kind == "pilot":
            p = A.pilot_progress(db, business, plan)
            if p and p["days_left"] <= 21:
                pilots_done.append({"biz": business, "plan": plan, "p": p,
                                    "monthly_price": A.LIST_PRICES["monthly"].get(plan.products, 0),
                                    "yearly_price": A.LIST_PRICES["yearly"].get(plan.products, 0)})
    from loyalty.models import LoyaltySettings as _LS
    loy = {x.business_id: x for x in db.query(_LS).all()}
    all_rows = []
    for business in businesses:
        plan = plans.get(business.id)
        on = products.get(business.id, set())
        default_products = ("both" if {"book", "loyalty"} <= on else "loyalty" if "loyalty" in on else "book")
        sub = _latest_subscription_for_business(business, db)
        suspended = (loy.get(business.id) is not None and loy[business.id].plan == "suspended") or \
                    (sub is not None and (sub.status or "").lower() == "suspended")
        due = renewals.get(business.id)
        if suspended:
            state, label = "offline", "Suspended"
        elif plan is None:
            state, label = "muted", "No plan"
        elif plan.kind == "test":
            state, label = "muted", "Test · free"
        elif plan.kind == "pilot":
            p = A.pilot_progress(db, business, plan)
            state, label = ((p["state"] if p["state"] != "waiting" else "muted"), f"Pilot · day {p['day']}/{p['total']}") \
                if p else ("muted", "Pilot")
        elif due is None:
            state, label = "warn", "No paid-until"
        elif due < today - timedelta(days=GRACE_DAYS):
            state, label = "offline", "Lapsed"
        elif due < today:
            state, label = "warn", "In grace"
        else:
            state, label = "live", "Active"
        all_rows.append({"biz": business, "plan": plan, "products": plan.products if plan else default_products,
                         "label_products": A.product_label(on), "due": due, "state": state, "label": label,
                         "book": "book" in on, "tier": (sub.plan if sub and sub.plan in ("Basic", "Pro") else "Pro"),
                         "suspended": suspended})

    order = {"offline": 0, "warn": 1, "brass": 2, "live": 3}
    paying.sort(key=lambda r: (order[r["state"]], r["due"] or today))
    month_start = today.replace(day=1).isoformat()
    converted = sum(1 for r in paying if (r["plan"].start_date or "") >= month_start
                    and "converted" in (r["plan"].created_by or "").lower())

    return templates.TemplateResponse(
        request=request,
        name="subscriptions.html",
        context={
            "active_page": "subscriptions",
            "subscription_rows": subscription_rows,
            "plan_options": PLAN_CHOICES,
            "paying": paying, "pilots_done": pilots_done, "inr": A.rupees, "all_rows": all_rows,
            "list_prices": A.LIST_PRICES,
            "mrr": sum(r["monthly"] for r in paying if r["state"] != "offline"),
            "mrr_autopay": sum(r["monthly"] for r in paying if r["state"] != "offline" and r["autopay"]),
            "autopay_count": sum(1 for r in paying if r["autopay"]),
            "pay_methods": PAY_METHODS,
            "renew_soon": sum(1 for r in paying if r["state"] == "brass"),
            "in_grace": sum(1 for r in paying if r["label"] == "In grace"),
            "converted": converted, "today": today,
            "saved": request.query_params.get("saved", "")[:100],
            "err": request.query_params.get("err", "")[:200],
        }
    )


def _extend(db: Session, business: Business, until: date) -> None:
    """Move paid-until for every product the business has switched on."""
    import admin_data as A
    from loyalty import engine as L
    on = A.products_of(db).get(business.id, set())
    if "loyalty" in on:
        row = L.ensure_settings(db, business)
        row.paid_until = until.isoformat()
        if row.plan != "suspended":
            row.plan = "active"
    if "tables" in on:
        from tables.models import TablesSettings
        t = db.query(TablesSettings).filter(TablesSettings.business_id == business.id).first()
        if t is not None:
            t.paid_until = until.isoformat()
            if getattr(t, "plan", None) != "suspended":
                t.plan = "active"
    if "book" in on:
        sub = _latest_subscription_for_business(business, db)
        if sub is None:
            sub = Subscription(business_id=business.id, plan="Pro", status="active")
            db.add(sub)
            db.flush()
            db.expire(business)
        sub.next_billing_date = until.isoformat()
        if (sub.plan or "").lower() in ("", "trial", "suspended"):
            sub.plan = "Pro"
        sub.status = "active"


@router.post("/{business_id}/payment")
def record_payment(business_id: int, request: Request, db: Session = Depends(get_db),
                   amount: str = Form(""), paid_on: str = Form(""), paid_until: str = Form(""),
                   note: str = Form("")):
    import admin_data as A
    from activity_log import log_event
    from staff_access import BusinessPlan, identity
    business = db.get(Business, business_id)
    if not business:
        raise HTTPException(status_code=404, detail="Business not found.")
    plan = db.get(BusinessPlan, business_id)
    try:
        value = int((amount or "").replace("₹", "").replace(",", "").strip())
        paid_day = date.fromisoformat(paid_on) if paid_on.strip() else date.today()
    except ValueError:
        return RedirectResponse(url="/admin/subscriptions?err=Type+the+amount+in+whole+rupees.", status_code=303)
    if not 0 < value <= 1000000:
        return RedirectResponse(url="/admin/subscriptions?err=Type+the+amount+in+whole+rupees.", status_code=303)
    current = A._d(_current_paid_until(db, business))
    if paid_until.strip():
        try:
            until = date.fromisoformat(paid_until)
        except ValueError:
            return RedirectResponse(url="/admin/subscriptions?err=Paid-until+must+be+a+date.", status_code=303)
    else:
        base = max(current or paid_day, paid_day)
        until = base + timedelta(days=365 if plan is not None and plan.kind == "yearly" else 30)
    db.add(PaymentRecord(business_id=business_id, amount=float(value), paid_on=paid_day.isoformat(),
                         status="paid", note=(note or "").strip()[:200] or None))
    _extend(db, business, until)
    db.commit()
    log_event(db=db, event_type="payment_recorded", status="info", business_id=business_id,
              message=f"{identity(request)['name']} recorded ₹{A.rupees(value)} from {business.name}; "
                      f"paid until {until.isoformat()}")
    return RedirectResponse(url=f"/admin/subscriptions?saved=payment", status_code=303)


def _current_paid_until(db: Session, business: Business):
    from routers.admin_pages import _renewal_dates
    return _renewal_dates(db).get(business.id)


@router.post("/{business_id}/set")
def set_plan(business_id: int, request: Request, db: Session = Depends(get_db),
             kind: str = Form(""), products: str = Form("loyalty"), price: str = Form(""),
             paid_until: str = Form(""), book_tier: str = Form("Pro")):
    """One row of "Every business": plan, products, price, paid-until and (for Book) the
    booking limit. Suspended switches the business's paid products off on WhatsApp."""
    import admin_data as A
    from activity_log import log_event
    from loyalty import engine as L
    from staff_access import BusinessPlan, identity
    business = db.get(Business, business_id)
    if business is None:
        return RedirectResponse(url="/admin/subscriptions", status_code=303)
    who = identity(request)["name"]
    if kind not in ("pilot", "monthly", "yearly", "test", "suspended") or products not in A.PRODUCT_LABELS:
        return RedirectResponse(url="/admin/subscriptions?err=Pick+a+plan.", status_code=303)
    try:
        until = date.fromisoformat(paid_until) if paid_until.strip() else None
        value = int(price.replace("₹", "").replace(",", "").strip()) if price.strip() else None
    except ValueError:
        return RedirectResponse(url="/admin/subscriptions?err=Price+is+whole+rupees%3B+paid-until+is+a+date.",
                                status_code=303)
    if value is not None and not 0 <= value <= 1000000:
        return RedirectResponse(url="/admin/subscriptions?err=That+price+doesn%27t+look+right.", status_code=303)
    on = A.products_of(db).get(business.id, set())
    settings = L.get_settings(db, business.id)
    sub = _latest_subscription_for_business(business, db)

    if kind == "suspended":
        if settings is not None:
            settings.plan = "suspended"
        if sub is not None:
            sub.plan, sub.status = "Suspended", "suspended"
        elif "book" in on:
            db.add(Subscription(business_id=business.id, plan="Suspended", status="suspended"))
        db.commit()
        log_event(db=db, event_type="plan_set", status="warning", business_id=business.id,
                  message=f"{who} suspended {business.name}")
        return RedirectResponse(url="/admin/subscriptions?saved=plan", status_code=303)

    plan = db.get(BusinessPlan, business.id)
    if plan is None:
        plan = BusinessPlan(business_id=business.id, kind=kind, products=products, created_by=who,
                            start_date=date.today().isoformat())
        db.add(plan)
    if plan.kind != kind:
        plan.start_date = date.today().isoformat()
    plan.kind, plan.products = kind, products
    plan.price = value if value is not None else A.LIST_PRICES[kind][products]
    start = A._d(plan.start_date) or date.today()
    plan.end_date = (start + timedelta(days=A.PILOT_DAYS)).isoformat() if kind == "pilot" else None
    if until is None and kind == "pilot":
        until = start + timedelta(days=A.PILOT_DAYS)
    # Un-suspend, and keep Loyalty's own plan in step.
    if settings is not None:
        settings.plan = "trial" if kind == "test" else "active"
        if kind in ("monthly", "yearly"):
            settings.monthly_amount = plan.price if kind == "monthly" else round(plan.price / 12)
    if "book" in on:
        if sub is None:
            sub = Subscription(business_id=business.id)
            db.add(sub)
            db.flush()
            db.expire(business)
        sub.plan = book_tier if book_tier in ("Basic", "Pro") else "Pro"
        sub.status = "active"
    if until is not None:
        _extend(db, business, until)
    elif kind == "test" and settings is not None:
        settings.paid_until = None
    db.commit()
    log_event(db=db, event_type="plan_set", status="info", business_id=business.id,
              message=f"{who} set {business.name}: {A.KIND_LABELS[kind]}, {A.PRODUCT_LABELS[products]}, "
                      f"₹{A.rupees(plan.price)}" + (f", paid until {until.isoformat()}" if until else ""))
    return RedirectResponse(url="/admin/subscriptions?saved=plan", status_code=303)


@router.post("/{business_id}/pay-method")
def set_pay_method(business_id: int, request: Request, db: Session = Depends(get_db), pay_method: str = Form("")):
    """How a paying business pays: Manual UPI, AutoPay, bank transfer or cash."""
    from activity_log import log_event
    from staff_access import BusinessPlan, identity
    plan = db.get(BusinessPlan, business_id)
    if plan is None:
        return RedirectResponse(url="/admin/subscriptions", status_code=303)
    labels = dict(PAY_METHODS)
    plan.pay_method = pay_method if pay_method in labels else None
    db.commit()
    business = db.get(Business, business_id)
    log_event(db=db, event_type="plan_set", status="info", business_id=business_id,
              message=f"{identity(request)['name']} set how {business.name if business else business_id} pays: "
                      f"{labels.get(pay_method, 'not recorded')}")
    return RedirectResponse(url="/admin/subscriptions?saved=pay", status_code=303)


@router.post("/{business_id}/convert")
def convert_pilot(business_id: int, request: Request, db: Session = Depends(get_db),
                  kind: str = Form("monthly"), price: str = Form("")):
    """A pilot becomes a monthly or yearly plan. The owner's Results page then compares
    against the real monthly price instead of the pilot."""
    import admin_data as A
    from activity_log import log_event
    from loyalty import engine as L
    from staff_access import BusinessPlan, identity, is_founder
    business = db.get(Business, business_id)
    plan = db.get(BusinessPlan, business_id)
    if business is None or plan is None or plan.kind != "pilot":
        return RedirectResponse(url="/admin/subscriptions", status_code=303)
    kind = kind if kind in ("monthly", "yearly") else "monthly"
    value = A.LIST_PRICES[kind].get(plan.products, 0)
    if price.strip() and is_founder(request):
        try:
            value = int(price.replace("₹", "").replace(",", "").strip())
        except ValueError:
            return RedirectResponse(url="/admin/subscriptions?err=Type+the+price+in+whole+rupees.", status_code=303)
    pilot_end = A._d(plan.end_date) or date.today()
    plan.kind, plan.price = kind, value
    plan.start_date = max(pilot_end, date.today()).isoformat()
    plan.end_date = None
    plan.created_by = f"{plan.created_by or ''} · converted from pilot".strip(" ·")[:120]
    if plan.products in ("loyalty", "both"):
        row = L.ensure_settings(db, business)
        row.monthly_amount = value if kind == "monthly" else round(value / 12)
    db.commit()
    log_event(db=db, event_type="pilot_converted", status="info", business_id=business_id,
              message=f"{identity(request)['name']} moved {business.name} from pilot to "
                      f"{kind} at ₹{A.rupees(value)}")
    return RedirectResponse(url="/admin/subscriptions?saved=converted", status_code=303)


@router.post("/{business_id}")
def update_subscription(
    business_id: int,
    plan_type: str = Form(...),
    expiry_date: str = Form(""),
    db: Session = Depends(get_db),
):
    business = db.get(Business, business_id)
    if not business:
        raise HTTPException(status_code=404, detail="Business not found.")

    subscription = _latest_subscription_for_business(business, db)
    if not subscription:
        subscription = Subscription(business_id=business_id, plan=plan_type)
        db.add(subscription)

    plan_type = plan_type if plan_type in PLAN_CHOICES else "Trial"
    subscription.plan = plan_type
    subscription.status = "suspended" if plan_type.lower() == "suspended" else "active"
    subscription.next_billing_date = expiry_date or None

    db.commit()

    return RedirectResponse(url="/admin/subscriptions", status_code=303)