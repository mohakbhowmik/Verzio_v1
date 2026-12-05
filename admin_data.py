"""
admin_data.py
================================================================================
VERZIO STUDIO: NUMBERS FOR THE FOUNDER'S ADMIN PAGES
================================================================================
One place that turns the database into what Overview, Businesses, Pilots and
Subscriptions show: each business's products, plan, price and WhatsApp state,
pilot progress against the guarantee, and monthly recurring revenue.

Read-only: nothing here writes to the database.

Pilot guarantee (shown on Pilots and on the owner's Results page):
    earned back = visits Verzio brought in during the pilot x the average bill
                  locked when the pilot was added. Which visits count is the Pilot
                  Agreement's clause 2.3: loyalty.engine.guarantee_visits().
A pilot is "on track" when it has earned at least the share of its price that
matches the share of the 90 days gone; "cleared" once it has earned its price.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from database import Business

PILOT_DAYS = 90
# List prices (claude/verzio-price-list.md); the sold price is stored per business.
LIST_PRICES = {
    "pilot":   {"loyalty": 5000, "book": 5000, "both": 7500},
    "monthly": {"loyalty": 1299, "book": 1499, "both": 2499},
    "yearly":  {"loyalty": 12999, "book": 14999, "both": 24999},
    "test":    {"loyalty": 0, "book": 0, "both": 0},
}
PRODUCT_LABELS = {"loyalty": "Loyalty", "book": "Book", "both": "Book + Loyalty"}
KIND_LABELS = {"pilot": "Pilot", "monthly": "Monthly", "yearly": "Yearly", "test": "Test"}
TYPE_LABELS = {"cafe": "Café", "salon": "Salon", "clinic": "Clinic", "other": "Other"}


def _d(raw) -> date | None:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def rupees(n) -> str:
    """Indian grouping: 125000 -> 1,25,000."""
    if n is None:
        return ""
    n = int(round(n))
    sign, s = ("-" if n < 0 else ""), str(abs(n))
    if len(s) <= 3:
        return sign + s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return sign + ",".join(parts) + "," + tail


def plans_by_business(db: Session) -> dict:
    from staff_access import BusinessPlan
    return {p.business_id: p for p in db.query(BusinessPlan).all()}


def monthly_value(plan) -> int:
    """What a plan adds to monthly recurring revenue (pilots and tests add nothing)."""
    if plan is None:
        return 0
    if plan.kind == "monthly":
        return plan.price or 0
    if plan.kind == "yearly":
        return round((plan.price or 0) / 12)
    return 0


def list_price(plan) -> int | None:
    if plan is None:
        return None
    return LIST_PRICES.get(plan.kind, {}).get(plan.products)


def is_custom_price(plan) -> bool:
    lp = list_price(plan)
    return plan is not None and lp is not None and (plan.price or 0) != lp


def pilot_running(plan, today: date | None = None) -> bool:
    if plan is None or plan.kind != "pilot":
        return False
    today = today or date.today()
    start, end = _d(plan.start_date), _d(plan.end_date)
    return bool(start and start <= today and (end is None or today <= end))


def pilot_progress(db: Session, biz: Business, plan, today: date | None = None) -> dict | None:
    """How much of its own price a pilot has earned back. None if the business isn't a pilot."""
    if plan is None or plan.kind != "pilot":
        return None
    today = today or date.today()
    start = _d(plan.start_date) or today
    end = _d(plan.end_date) or (start + timedelta(days=PILOT_DAYS))
    total = max(1, (end - start).days)
    day = min(total, max(0, (today - start).days + 1))
    price = plan.price or 0
    avg_bill = plan.avg_bill or 0
    counts = {}
    if day > 0 and plan.products in ("loyalty", "both"):
        try:
            from loyalty import engine as L
            settings = L.get_settings(db, biz.id)
            if settings is not None:
                # India time: the pilot starts at 00:00 IST on its start date.
                since = datetime.combine(start, datetime.min.time()) - timedelta(hours=5, minutes=30)
                until = datetime.combine(end, datetime.max.time()) - timedelta(hours=5, minutes=30)
                counts = L.guarantee_visits(db, biz.id, since, min(until, datetime.utcnow() + timedelta(seconds=1)))
                avg_bill = avg_bill or settings.avg_bill or 0
        except Exception:
            counts = {}
    repeat = counts.get("total", 0)
    earned = repeat * avg_bill
    pct = int(round(100 * earned / price)) if price else 0
    expected = price * day / total if price else 0
    if not started(plan, today):
        state, label = "waiting", f"Starts {start.day} {start:%b}"
    elif price and earned >= price:
        state, label = "cleared", f"Cleared {earned / price:.1f}×"
    elif today > end:
        state, label = "ended", "Ended below price"
    elif earned >= expected * 0.9:
        state, label = "ok", "On track"
    else:
        state, label = "risk", "Refund risk"
    return {
        "price": price, "earned": earned, "pct": pct, "bar": min(100, pct), "repeat": repeat,
        "avg_bill": avg_bill, "day": day, "total": total, "start": start, "end": end,
        "days_left": max(0, (end - today).days), "state": state, "label": label,
        "custom": is_custom_price(plan), "list_price": list_price(plan),
        "counts": counts, "lines": _count_lines(counts),
    }


def _count_lines(counts: dict) -> list:
    """[(label, visits)] for the guarantee breakdown, in the agreement's order."""
    try:
        from loyalty.engine import GUARANTEE_LABELS
    except Exception:
        return []
    return [(label, counts.get(key, 0)) for key, label in GUARANTEE_LABELS.items()]


def started(plan, today: date | None = None) -> bool:
    start = _d(plan.start_date)
    return start is None or start <= (today or date.today())


def whatsapp_states(db: Session) -> dict:
    """business_id -> 'live' | 'offline' | 'waiting' (never connected)."""
    from whatsapp_accounts import WhatsAppAccount
    from whatsapp_health import WhatsAppHealth
    offline = {h.business_id for h in db.query(WhatsAppHealth).filter(WhatsAppHealth.state == "offline").all()}
    connected = {a.business_id for a in db.query(WhatsAppAccount).filter(WhatsAppAccount.status == "connected").all()}
    out = {}
    for (bid,) in db.query(Business.id).all():
        out[bid] = "offline" if bid in offline else ("live" if bid in connected else "waiting")
    return out


def products_of(db: Session) -> dict:
    """business_id -> set of product keys switched on ('book', 'loyalty', 'tables')."""
    from loyalty.models import LoyaltySettings
    from tables.models import TablesSettings
    loy = {s.business_id: s for s in db.query(LoyaltySettings).all()}
    tbl = {t.business_id: t for t in db.query(TablesSettings).all()}
    out = {}
    for (bid,) in db.query(Business.id).all():
        s, t = loy.get(bid), tbl.get(bid)
        on = set()
        if s is not None and s.enabled:
            on.add("loyalty")
        if t is not None and t.enabled:
            on.add("tables")
        if not (s is not None and s.enabled and s.mode == "only") and "tables" not in on:
            on.add("book")
        out[bid] = on
    return out


def product_label(on: set) -> str:
    names = [n for k, n in (("book", "Book"), ("loyalty", "Loyalty"), ("tables", "Tables")) if k in on]
    return " + ".join(names) or "Nothing on"


def mrr(db: Session) -> int:
    return sum(monthly_value(p) for p in plans_by_business(db).values())


def initials(name: str) -> str:
    words = [w for w in (name or "").split() if w[:1].isalnum()]
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    return (name or "?")[:2].upper()
