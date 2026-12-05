"""
routers/admin_pages.py: the founder's redesigned admin pages (Dec 2026).

- overview(request, db)   GET /admin (called from server.py): what needs you today
- GET /admin/pilots       every pilot measured against its own price
- POST /admin/pilots/{id} founder changes a pilot's price, average bill or dates

Figures come from admin_data.py. Founder only: technicians are stopped by the
admin middleware before they get here (staff_access.technician_may_open).
"""
import logging
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

import admin_data as A
from activity_log import log_event
from database import ActivityEvent, Business, Subscription, get_db

logger = logging.getLogger("VERZIO_ADMIN_PAGES")
router = APIRouter(prefix="/admin", tags=["admin-pages"])
templates = Jinja2Templates(directory="templates")
templates.env.filters["inr"] = A.rupees

IST = timedelta(hours=5, minutes=30)
TEAM_EVENTS = ("business_created", "staff_added", "onboarding_link_created", "pilot_changed", "pilot_converted",
               "payment_recorded", "plan_set", "setup_checklist", "whatsapp_connected")


def _ago(when: datetime | None) -> str:
    if when is None:
        return ""
    mins = int((datetime.utcnow() - when).total_seconds() // 60)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    if mins < 60 * 24:
        return f"{mins // 60} h ago"
    days = mins // (60 * 24)
    return "yesterday" if days == 1 else f"{days} days ago"


def _renewal_dates(db: Session) -> dict:
    """business_id -> the date the business has paid until (Loyalty's own date, else the Book subscription)."""
    from loyalty.models import LoyaltySettings
    out = {}
    for s in db.query(Subscription).all():
        d = A._d(s.next_billing_date)
        if d:
            out[s.business_id] = d
    for s in db.query(LoyaltySettings).filter(LoyaltySettings.enabled == True).all():  # noqa: E712
        d = A._d(s.paid_until)
        if d:
            out[s.business_id] = d
    return out


def pilot_rows(db: Session, businesses: list, plans: dict) -> list:
    rows = []
    for b in businesses:
        plan = plans.get(b.id)
        if plan is None or plan.kind != "pilot":
            continue
        p = A.pilot_progress(db, b, plan)
        rows.append({"biz": b, "plan": plan, "p": p})
    order = {"risk": 0, "ok": 1, "waiting": 2, "cleared": 3, "ended": 4}
    rows.sort(key=lambda r: (order.get(r["p"]["state"], 5), r["p"]["days_left"]))
    return rows


def overview(request: Request, db: Session) -> HTMLResponse:
    from whatsapp_health import WhatsAppHealth
    today = date.today()
    businesses = db.query(Business).order_by(Business.name.asc()).all()
    names = {b.id: b.name for b in businesses}
    plans = A.plans_by_business(db)
    wa = A.whatsapp_states(db)
    health = {h.business_id: h for h in db.query(WhatsAppHealth).all()}
    active = [b for b in businesses if b.is_active]
    live = [b for b in active if wa.get(b.id) == "live"]
    offline = [b for b in active if wa.get(b.id) == "offline"]
    week_ago = datetime.utcnow() - timedelta(days=7)
    payment = [b for b in active if health.get(b.id) and health[b.id].payment_issue_at
               and health[b.id].payment_issue_at >= week_ago]
    checked = [h.checked_at for h in health.values() if h.checked_at]
    pilots = pilot_rows(db, active, plans)
    running = [r for r in pilots if r["p"]["state"] != "ended"]
    ending = [r for r in running if r["p"]["days_left"] <= 14]
    added_week = [p for p in plans.values() if p.created_at and p.created_at >= week_ago]
    renewals = _renewal_dates(db)

    needs = []
    for b in offline:
        h = health.get(b.id)
        needs.append({"tag": "WHATSAPP OFFLINE", "level": "bad", "title": f"{b.name} is offline",
                      "detail": (h.reason if h and h.reason else "Customers' messages aren't reaching Verzio."),
                      "href": f"/admin/whatsapp/{b.id}", "cta": "Reconnect"})
    for b in payment:
        needs.append({"tag": "META PAYMENT", "level": "bad", "title": f"{b.name}: Meta can't charge for messages",
                      "detail": "Error 131042. The owner needs to add money or a payment method in WhatsApp Manager.",
                      "href": f"/admin/whatsapp/{b.id}", "cta": "Open"})
    for b in active:
        h = health.get(b.id)
        if h is not None and (h.mm_status or "").upper() == "ONBOARDED":
            needs.append({"tag": "MARKETING MESSAGES", "level": "warn", "title": f"{b.name} joined Meta's Marketing Messages",
                          "detail": "Permanent. If this number ever disconnects it can't be reconnected the normal way.",
                          "href": f"/admin/whatsapp/{b.id}", "cta": "Open"})
    for r in pilots:
        if r["p"]["state"] == "risk":
            needs.append({"tag": f"PILOT · DAY {r['p']['day']}", "level": "warn",
                          "title": f"{r['biz'].name} is behind on its guarantee",
                          "detail": f"₹{A.rupees(r['p']['earned'])} of ₹{A.rupees(r['p']['price'])} earned back · "
                                    f"{r['p']['days_left']} days left", "href": "/admin/pilots", "cta": "Pilots"})
        elif r["p"]["state"] in ("ok", "cleared") and 0 < r["p"]["days_left"] <= 14:
            needs.append({"tag": "PILOT ENDING", "level": "brass", "title": f"Book the renewal call with {r['biz'].name}",
                          "detail": f"Pilot ends in {r['p']['days_left']} days · {r['p']['label']}",
                          "href": "/admin/pilots", "cta": "Pilots"})
    for b in active:
        plan = plans.get(b.id)
        d = renewals.get(b.id)
        if d and plan is not None and plan.kind in ("monthly", "yearly") and d < today:
            auto = plan.pay_method == "autopay"
            needs.append({"tag": "AUTOPAY MISSED" if auto else "PAYMENT OVERDUE", "level": "warn",
                          "title": f"{b.name}'s AutoPay didn't come through" if auto else f"{b.name} is past paid-until",
                          "detail": f"Paid until {d.day} {d:%b}. Record the payment or send a reminder.",
                          "href": "/admin/subscriptions", "cta": "Subscriptions"})
    for b in businesses:
        if not b.is_active:
            continue
        if not b.accepting_bookings:
            needs.append({"tag": "PAUSED", "level": "muted", "title": f"{b.name} isn't taking bookings",
                          "detail": "Bookings are paused for this business.",
                          "href": f"/admin/businesses/{b.id}/edit", "cta": "Open"})
    errors = (db.query(ActivityEvent)
              .filter(ActivityEvent.status == "error", ActivityEvent.created_at >= datetime.utcnow() - timedelta(hours=24))
              .count())
    if errors:
        needs.append({"tag": "LAST 24 H", "level": "warn", "title": f"{errors} error{'s' if errors != 1 else ''} in the event log",
                      "detail": "Have a look in case something keeps failing.", "href": "/admin/system", "cta": "Event log"})

    team = (db.query(ActivityEvent)
            .filter(ActivityEvent.event_type.in_(TEAM_EVENTS))
            .order_by(ActivityEvent.created_at.desc()).limit(6).all())
    recent = (db.query(ActivityEvent).filter(ActivityEvent.message.isnot(None),
                                             ActivityEvent.event_type.notin_(TEAM_EVENTS))
              .order_by(ActivityEvent.created_at.desc()).limit(8).all())

    upcoming = sorted(((d, b) for b in active for d in [renewals.get(b.id)]
                       if d and plans.get(b.id) is not None and plans[b.id].kind in ("monthly", "yearly")
                       and d <= today + timedelta(days=30)), key=lambda x: x[0])

    hour = (datetime.utcnow() + IST).hour
    greeting = "Good morning" if hour < 12 else ("Good afternoon" if hour < 17 else "Good evening")
    try:                                     # the small "Sales this week" card (details live in Admin -> Sales)
        from sales import engine as SE
        cfg = SE.settings(db)
        sales = {"week": SE.rep_week(db, None), "goal": SE.goal_progress(db, cfg),
                 "board": SE.leaderboard(db, cfg)[:3]}
    except Exception:
        logger.exception("Sales card failed")
        sales = None
    return templates.TemplateResponse(
        request=request, name="dashboard.html",
        context={
            "active_page": "dashboard", "greeting": greeting, "today": datetime.utcnow() + IST,
            "active_count": len(active), "live_count": len(live), "offline": offline, "payment": payment,
            "checked_ago": _ago(max(checked)) if checked else "",
            "running": running, "ending": ending, "pilots": pilots[:3], "added_week": len(added_week),
            "mrr": A.mrr(db), "needs": needs,
            "mrr_autopay": sum(A.monthly_value(p) for p in plans.values() if p.pay_method == "autopay"), "team": team, "recent": recent, "names": names,
            "upcoming": upcoming[:4], "ago": _ago, "ist": IST, "inr": A.rupees, "sales": sales,
        },
    )


@router.get("/pilots", response_class=HTMLResponse)
def pilots_page(request: Request, db: Session = Depends(get_db)):
    businesses = db.query(Business).order_by(Business.name.asc()).all()
    rows = pilot_rows(db, businesses, A.plans_by_business(db))
    live = [r for r in rows if r["p"]["state"] != "ended"]
    best = max((r for r in rows if r["p"]["price"]), key=lambda r: r["p"]["earned"] / r["p"]["price"], default=None)
    return templates.TemplateResponse(
        request=request, name="admin_pilots.html",
        context={
            "active_page": "pilots", "rows": rows, "inr": A.rupees,
            "collected": sum(r["p"]["price"] for r in live),
            "at_risk": sum(r["p"]["price"] for r in live if r["p"]["state"] == "risk"),
            "on_track": sum(1 for r in live if r["p"]["state"] == "ok"),
            "risk": sum(1 for r in live if r["p"]["state"] == "risk"),
            "ending": sum(1 for r in live if r["p"]["days_left"] <= 14),
            "running": len(live), "best": best,
            "monthly_list": A.LIST_PRICES["monthly"],
            "saved": request.query_params.get("saved"), "err": request.query_params.get("err", "")[:200],
        },
    )


@router.post("/pilots/{business_id}")
def pilot_save(business_id: int, request: Request, db: Session = Depends(get_db),
               price: str = Form(""), avg_bill: str = Form(""), start_date: str = Form("")):
    from staff_access import BusinessPlan, identity
    plan = db.get(BusinessPlan, business_id)
    if plan is None or plan.kind != "pilot":
        return RedirectResponse(url="/admin/pilots", status_code=303)

    def num(raw):
        raw = (raw or "").replace("₹", "").replace(",", "").strip()
        return int(raw) if raw else None
    try:
        new_price, new_bill = num(price), num(avg_bill)
        start = date.fromisoformat(start_date) if start_date.strip() else A._d(plan.start_date)
    except ValueError:
        return RedirectResponse(url="/admin/pilots?err=Prices+and+bills+are+whole+rupees%3B+the+start+is+a+date.",
                                status_code=303)
    if new_price is not None and not 0 <= new_price <= 1000000:
        return RedirectResponse(url="/admin/pilots?err=That+price+doesn%27t+look+right.", status_code=303)
    if new_bill is not None and not 20 <= new_bill <= 100000:
        return RedirectResponse(url="/admin/pilots?err=Average+bill+must+be+between+%E2%82%B920+and+%E2%82%B91%2C00%2C000.",
                                status_code=303)
    changes = []
    if new_price is not None and new_price != plan.price:
        changes.append(f"price ₹{A.rupees(plan.price)} → ₹{A.rupees(new_price)}")
        plan.price = new_price
    if new_bill is not None and new_bill != plan.avg_bill:
        changes.append(f"average bill ₹{A.rupees(plan.avg_bill or 0)} → ₹{A.rupees(new_bill)}")
        plan.avg_bill = new_bill
    if start and start.isoformat() != plan.start_date:
        changes.append(f"start {plan.start_date} → {start.isoformat()}")
        plan.start_date = start.isoformat()
        plan.end_date = (start + timedelta(days=A.PILOT_DAYS)).isoformat()
    if changes:
        db.commit()
        log_event(db=db, event_type="pilot_changed", status="info", business_id=business_id,
                  message=f"{identity(request)['name']} changed the pilot: " + ", ".join(changes))
    return RedirectResponse(url=f"/admin/pilots?saved={business_id}", status_code=303)

@router.post("/plan/{business_id}")
def plan_save(business_id: int, request: Request, db: Session = Depends(get_db),
              kind: str = Form(""), products: str = Form("loyalty"), price: str = Form(""),
              start_date: str = Form(""), avg_bill: str = Form("")):
    """Founder sets or changes a business's plan from its page (also for businesses added
    before plans were recorded, e.g. the first clients)."""
    from staff_access import BusinessPlan, identity
    biz = db.get(Business, business_id)
    if biz is None:
        return RedirectResponse(url="/admin/businesses", status_code=303)
    back = f"/admin/businesses/{business_id}/edit"
    if kind not in A.LIST_PRICES or products not in A.PRODUCT_LABELS:
        return RedirectResponse(url=back + "?error=Pick+a+plan+and+products.", status_code=303)
    try:
        value = int(price.replace("₹", "").replace(",", "").strip()) if price.strip() else A.LIST_PRICES[kind][products]
        start = date.fromisoformat(start_date) if start_date.strip() else date.today()
        bill = int(avg_bill.replace("₹", "").replace(",", "").strip()) if avg_bill.strip() else None
    except ValueError:
        return RedirectResponse(url=back + "?error=Price+and+bill+are+whole+rupees%3B+start+is+a+date.", status_code=303)
    if not 0 <= value <= 1000000 or (bill is not None and not 20 <= bill <= 100000):
        return RedirectResponse(url=back + "?error=That+price+or+bill+doesn%27t+look+right.", status_code=303)
    plan = db.get(BusinessPlan, business_id)
    if plan is None:
        plan = BusinessPlan(business_id=business_id, kind=kind, products=products,
                            created_by=identity(request)["name"])
        db.add(plan)
    plan.kind, plan.products, plan.price = kind, products, value
    plan.start_date = start.isoformat()
    plan.end_date = (start + timedelta(days=A.PILOT_DAYS)).isoformat() if kind == "pilot" else None
    if bill is not None:
        plan.avg_bill = bill
    if products in ("loyalty", "both") and kind in ("monthly", "yearly"):
        from loyalty import engine as L
        settings = L.get_settings(db, business_id)
        if settings is not None:
            settings.monthly_amount = value if kind == "monthly" else round(value / 12)
    db.commit()
    log_event(db=db, event_type="pilot_changed" if kind == "pilot" else "plan_set", status="info",
              business_id=business_id,
              message=f"{identity(request)['name']} set {biz.name}'s plan: {A.KIND_LABELS[kind]}, "
                      f"{A.PRODUCT_LABELS[products]}, ₹{A.rupees(value)}")
    return RedirectResponse(url=back + "?notice=Plan+saved.", status_code=303)
