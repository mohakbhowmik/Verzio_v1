"""
sales/engine.py: the rules behind Admin -> Sales.

All sales times are India time, stored without a zone (the reps think in India time).

Lead lifecycle (Sales -> Lifecycle rules shows the same thing as a picture):
  main road   new -> trying -> followup -> demo_booked -> demo_held -> pilot
  exits       unreachable  max_tries calls without reaching the owner, over try_days+ -> rest
              cooling      "not interested" -> rest
              lost         said no after a demo -> rest
              no-show      rebook within noshow_window days; a second no-show rests noshow_rest days
              disqualified permanent, with a reason (chain, closed, wrong number, do not call...)
  ready       a resting lead whose rest has ended. It goes to the top of the owner's list with its
              old notes. After max_comebacks comebacks it is archived, so nobody is called forever.
"""
from __future__ import annotations

import copy
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, or_

from sales.models import SalesArea, SalesBadge, SalesCall, SalesConfig, SalesDemo, SalesLead, SalesPoints

IST = timezone(timedelta(hours=5, minutes=30))


def now() -> datetime:
    return datetime.now(IST).replace(tzinfo=None, microsecond=0)


def today() -> date:
    return now().date()


def week_start(d: date | None = None) -> date:
    d = d or today()
    return d - timedelta(days=d.weekday())          # Monday


# ------------------------------------------------------------------ settings

DEFAULTS = {
    "goal": {"pilots": 40, "start": "2026-12-05", "end": "2027-02-03"},
    "founder_name": "Mohak",
    "show_founder": True,                 # founder on the leaderboard
    "off_team": [],                       # staff ids NOT on the sales team
    "targets": {"calls_day": 40, "calls_week": 120, "reached_week": 50, "booked_week": 14,
                "held_week": 12, "pilots_week": 4},
    "points": {"call": 1, "reached": 3, "demo_booked": 10, "demo_held": 15, "pilot": 50,
               "setup": 10, "daily": 20},
    "rules": {"max_tries": 5, "try_days": 14, "retry_days": 2, "unreachable_rest": 30,
              "not_interested_rest": 90, "lost_rest": 60, "noshow_window": 7, "noshow_rest": 45,
              "max_comebacks": 3},
    "demo_days": [1, 2],                  # Monday=0: Tuesday and Wednesday
    "slots": ["11:00", "11:45", "12:30", "15:00", "15:45", "16:30", "17:15", "18:00"],
    "prices": {"loyalty": 5000, "both": 7500},
    "pay_link": "",                       # optional Razorpay payment link reps can send
}

LEVELS = [(0, "New Caller"), (300, "Regular"), (700, "Door Opener"), (1100, "Steady Dialer"),
          (1500, "Closer"), (2500, "Rainmaker")]

CATEGORIES = ["Cafe", "Bakery", "Dessert / ice cream", "Juice / shake bar", "Quick-service restaurant",
              "Salon", "Other"]
DQ_REASONS = ["Chain / franchise", "Closed", "No counter", "Wrong number", "Not a fit", "Do not call"]

STAGES = {
    "new": "New", "trying": "Trying", "followup": "Follow-up", "demo_booked": "Demo booked",
    "demo_held": "Demo held", "pilot": "Pilot", "ready": "Ready again", "cooling": "Cooling",
    "unreachable": "Unreachable", "lost": "Lost after demo", "disqualified": "Disqualified",
    "archived": "Archived",
}
RESTING = ("cooling", "unreachable", "lost")
CLOSED = ("pilot", "disqualified", "archived")
CALLABLE = ("new", "trying", "followup", "demo_held", "ready")

# key: (label, reached the owner?, icon, default days to next call or None)
OUTCOMES = {
    "no_answer": ("No answer", False, "bi-telephone-x", None),
    "busy": ("Busy, call back", False, "bi-hourglass", 1),
    "gatekeeper": ("Spoke to staff", False, "bi-person", 1),
    "call_later": ("Owner: call later", True, "bi-calendar-event", 3),
    "whatsapp": ("Sent details on WhatsApp", True, "bi-whatsapp", 2),
    "demo_booked": ("Demo booked", True, "bi-calendar-check", None),
    "not_interested": ("Not interested", True, "bi-hand-thumbs-down", None),
    "wrong_number": ("Wrong number", False, "bi-x-octagon", None),
}
QUICK_TAGS = ["Uses Petpooja", "Has a POS", "Runs a loyalty card", "Busy season", "Owner rarely there",
              "Call after 4pm", "Price sensitive", "Second branch"]
DEMO_RESULTS = {
    "signed": "Signed",
    "thinking": "Thinking",
    "not_interested": "Not interested",
    "no_show": "No-show",
}


def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = {**out[k], **v}
        else:
            out[k] = v
    return out


def settings(db) -> dict:
    row = db.get(SalesConfig, 1)
    return _merge(DEFAULTS, row.data if row else {})


def save_settings(db, changes: dict) -> dict:
    row = db.get(SalesConfig, 1)
    if row is None:
        row = SalesConfig(id=1, data={})
        db.add(row)
    row.data = _merge(row.data or {}, changes)
    db.commit()
    return settings(db)


# ------------------------------------------------------------------ reps

def rep_key(who: dict) -> str:
    return "founder" if who.get("role") == "founder" else f"staff:{who.get('staff_id')}"


def reps(db, cfg: dict | None = None, include_hidden: bool = False) -> list[dict]:
    """Everyone who sells: the founder plus active staff on the sales team."""
    from staff_access import StaffAccount
    cfg = cfg or settings(db)
    out = [{"key": "founder", "name": cfg["founder_name"] or "Founder", "founder": True,
            "hidden": not cfg["show_founder"]}]
    for s in db.query(StaffAccount).filter(StaffAccount.is_active.is_(True)).order_by(StaffAccount.name):
        if s.id in (cfg.get("off_team") or []):
            continue
        out.append({"key": f"staff:{s.id}", "name": s.name, "founder": False, "hidden": False})
    if not include_hidden:
        out = [r for r in out if not r["hidden"]]
    return out


def rep_names(db, cfg: dict | None = None) -> dict:
    from staff_access import StaffAccount
    cfg = cfg or settings(db)
    names = {"founder": cfg["founder_name"] or "Founder"}
    for s in db.query(StaffAccount):
        names[f"staff:{s.id}"] = s.name
    return names


def initials(name: str) -> str:
    parts = [p for p in re.split(r"\s+", name or "") if p]
    return "".join(p[0] for p in parts[:2]).upper() or "?"


def area_owner(db, area: str | None) -> str | None:
    if not area:
        return None
    row = db.query(SalesArea).filter(func.lower(SalesArea.name) == area.strip().lower()).first()
    return row.owner if row else None


# ------------------------------------------------------------------ points, levels, streaks

def award(db, rep: str, kind: str, cfg: dict, lead_id: int | None = None, points: int | None = None) -> int:
    pts = cfg["points"].get(kind, 0) if points is None else points
    if pts:
        db.add(SalesPoints(rep=rep, kind=kind, points=pts, lead_id=lead_id, day=today().isoformat(),
                           created_at=now()))
    return pts


def total_points(db, rep: str, since: date | None = None) -> int:
    q = db.query(func.coalesce(func.sum(SalesPoints.points), 0)).filter(SalesPoints.rep == rep)
    if since:
        q = q.filter(SalesPoints.day >= since.isoformat())
    return int(q.scalar() or 0)


def level(points: int) -> dict:
    idx = 0
    for i, (need, _) in enumerate(LEVELS):
        if points >= need:
            idx = i
    need, name = LEVELS[idx]
    nxt = LEVELS[idx + 1] if idx + 1 < len(LEVELS) else None
    pct = 100 if not nxt else int(100 * (points - need) / max(1, nxt[0] - need))
    return {"n": idx + 1, "name": name, "next_n": idx + 2 if nxt else None,
            "next_name": nxt[1] if nxt else None, "next_at": nxt[0] if nxt else None,
            "to_go": (nxt[0] - points) if nxt else 0, "pct": max(0, min(100, pct))}


def _calls_by_day(db, rep: str, since: date) -> dict:
    rows = (db.query(func.date(SalesCall.created_at), func.count())
            .filter(SalesCall.rep == rep, SalesCall.created_at >= datetime.combine(since, datetime.min.time()))
            .group_by(func.date(SalesCall.created_at)).all())
    return {str(d): n for d, n in rows}


def _demo_days_held(db, rep: str, since: date) -> set:
    rows = (db.query(SalesDemo.slot_at).filter(SalesDemo.rep == rep, SalesDemo.status.in_(
        ("signed", "thinking", "not_interested")), SalesDemo.slot_at >= datetime.combine(since, datetime.min.time())))
    return {r[0].date().isoformat() for r in rows}


def day_done(calls: int, held: bool, cfg: dict) -> bool:
    return calls >= cfg["targets"]["calls_day"] or held


def streak(db, rep: str, cfg: dict) -> int:
    """Working days in a row (Sundays skipped) with the daily call target hit or a demo held.
    Today counts once it is done; an unfinished today doesn't break the streak."""
    since = today() - timedelta(days=120)
    calls = _calls_by_day(db, rep, since)
    held = _demo_days_held(db, rep, since)
    n, d = 0, today()
    if not day_done(calls.get(d.isoformat(), 0), d.isoformat() in held, cfg):
        d -= timedelta(days=1)
    while d >= since:
        done = day_done(calls.get(d.isoformat(), 0), d.isoformat() in held, cfg)
        if d.weekday() == 6 and not done:      # Sundays are optional: they count if worked, never break it
            d -= timedelta(days=1)
            continue
        if not done:
            break
        n += 1
        d -= timedelta(days=1)
    return n


def week_calendar(db, rep: str, cfg: dict, weeks: int = 4) -> list[list[dict]]:
    """Last `weeks` weeks, Monday..Saturday, for the streak calendar on My week."""
    start = week_start() - timedelta(weeks=weeks - 1)
    calls = _calls_by_day(db, rep, start)
    held = _demo_days_held(db, rep, start)
    out = []
    for w in range(weeks):
        row = []
        for i in range(6):
            d = start + timedelta(weeks=w, days=i)
            k = d.isoformat()
            state = "future" if d > today() else (
                "done" if day_done(calls.get(k, 0), k in held, cfg) else ("today" if d == today() else "miss"))
            row.append({"d": d, "state": state, "calls": calls.get(k, 0), "demo": k in held})
        out.append(row)
    return out


# ------------------------------------------------------------------ stats

def rep_week(db, rep: str | None, since: date | None = None, until: date | None = None) -> dict:
    """Calls, owners reached, demos booked/held, pilots and ₹ for one rep (or everyone if rep is None)."""
    since = since or week_start()
    s = datetime.combine(since, datetime.min.time())
    e = datetime.combine(until or (today() + timedelta(days=1)), datetime.min.time())
    cq = db.query(SalesCall).filter(SalesCall.created_at >= s, SalesCall.created_at < e)
    dq = db.query(SalesDemo)
    if rep:
        cq = cq.filter(SalesCall.rep == rep)
        dq = dq.filter(SalesDemo.rep == rep)
    calls = cq.count()
    reached = cq.filter(SalesCall.reached.is_(True)).count()
    booked = dq.filter(SalesDemo.created_at >= s, SalesDemo.created_at < e,
                       SalesDemo.status != "cancelled").count()
    done = dq.filter(SalesDemo.done_at >= s, SalesDemo.done_at < e)
    held = done.filter(SalesDemo.status.in_(("signed", "thinking", "not_interested"))).count()
    # demos booked in the window whose time has come (held + no-shows + still waiting for a result)
    booked_due = dq.filter(SalesDemo.created_at >= s, SalesDemo.created_at < e, SalesDemo.status != "cancelled",
                           SalesDemo.slot_at <= now()).count()
    signed = done.filter(SalesDemo.status == "signed").all()
    pq = db.query(func.coalesce(func.sum(SalesPoints.points), 0)).filter(
        SalesPoints.day >= since.isoformat(), SalesPoints.day < (until or today() + timedelta(days=1)).isoformat())
    if rep:
        pq = pq.filter(SalesPoints.rep == rep)
    return {"calls": calls, "reached": reached, "booked": booked, "booked_due": booked_due, "held": held,
            "pilots": len(signed),
            "collected": sum(d.price or 0 for d in signed), "points": int(pq.scalar() or 0)}


def calls_today(db, rep: str) -> int:
    s = datetime.combine(today(), datetime.min.time())
    return db.query(SalesCall).filter(SalesCall.rep == rep, SalesCall.created_at >= s).count()


FUNNEL_TIPS = {
    "reached": "Most calls aren't reaching the owner. Try 11am-12pm and after 4pm, and ask staff when the owner is in.",
    "booked": "Owners pick up but don't book. Prime the price early and offer two demo times, not one.",
    "held": "Booked demos aren't happening. Send the WhatsApp confirmation and the 9am reminder every time.",
    "pilots": "Demos aren't closing. Show their own customers' numbers and ask for the pilot on the spot.",
}


def funnel(stats: dict) -> dict:
    steps = [("calls", "Calls"), ("reached", "Reached owner"), ("booked", "Demo booked"),
             ("held", "Demo held"), ("pilots", "Pilot signed")]
    out, leak, worst = [], None, 2.0
    top = max(1, stats["calls"])
    for i, (k, label) in enumerate(steps):
        v = stats[k]
        rate = None
        if i:
            prev = stats[steps[i - 1][0]]
            if k == "held":                  # only demos whose time has come can have been held
                prev = stats.get("booked_due", prev)
            rate = (v / prev) if prev else None
            if prev and rate is not None and rate < worst:
                worst, leak = rate, k
        out.append({"key": k, "label": label, "v": v, "pct": int(100 * v / top) if top else 0,
                    "rate": None if rate is None else int(round(100 * rate))})
    return {"steps": out, "leak": leak, "tip": FUNNEL_TIPS.get(leak or "", "")}


def goal_progress(db, cfg: dict) -> dict:
    g = cfg["goal"]
    start = date.fromisoformat(g["start"])
    end = date.fromisoformat(g["end"])
    signed = (db.query(SalesDemo).filter(SalesDemo.status == "signed",
                                         SalesDemo.done_at >= datetime.combine(start, datetime.min.time())).all())
    n = len(signed)
    days_left = max(0, (end - today()).days)
    weeks_left = max(1, -(-days_left // 7))
    left = max(0, g["pilots"] - n)
    total_days = max(1, (end - start).days)
    expected = int(round(g["pilots"] * min(1, max(0, (today() - start).days) / total_days)))
    return {"goal": g["pilots"], "done": n, "end": end, "start": start, "days_left": days_left,
            "collected": sum(d.price or 0 for d in signed), "per_week": -(-left // weeks_left) if left else 0,
            "pct": int(100 * n / max(1, g["pilots"])), "expected": expected, "behind": n < expected}


# ------------------------------------------------------------------ lifecycle

def _rest(lead: SalesLead, stage: str, days: int, reason: str | None = None) -> None:
    lead.stage = stage
    lead.next_at = now() + timedelta(days=days)
    lead.tries = 0
    lead.round_started_at = None
    if reason:
        lead.last_reason = reason


def add_note(lead: SalesLead, who: str, text: str) -> None:
    text = (text or "").strip()
    if not text:
        return
    line = f"{now():%d %b} · {who}: {text}"
    lead.notes = f"{lead.notes}\n{line}" if lead.notes else line


def wake(db, cfg: dict | None = None) -> int:
    """Resting leads whose rest is over become "ready again" (or archived after too many comebacks).
    No-shows that weren't rebooked in time go to rest. Cheap; runs on every sales page."""
    cfg = cfg or settings(db)
    r = cfg["rules"]
    t = now()
    n = 0
    for lead in db.query(SalesLead).filter(SalesLead.stage.in_(RESTING), SalesLead.next_at <= t):
        if lead.comebacks >= r["max_comebacks"]:
            lead.stage = "archived"
            lead.next_at = None
        else:
            lead.stage = "ready"
            lead.comebacks += 1
            lead.tries = 0
            lead.next_at = t
        n += 1
    cutoff = t - timedelta(days=r["noshow_window"])
    for lead in db.query(SalesLead).filter(SalesLead.stage == "followup", SalesLead.last_outcome == "no_show",
                                           SalesLead.next_at <= cutoff):
        _rest(lead, "cooling", r["noshow_rest"], "Didn't show up for the demo and wasn't rebooked")
        n += 1
    if n:
        db.commit()
    return n


def log_call(db, lead: SalesLead, rep: str, outcome: str, cfg: dict, note: str = "",
             tags: list | None = None, next_date: date | None = None, rep_name: str = "") -> dict:
    """Record a call and move the lead along. Returns {"points": n, "message": "..."}."""
    if outcome not in OUTCOMES:
        raise ValueError("Unknown outcome")
    label, reached, _, default_days = OUTCOMES[outcome]
    r = cfg["rules"]
    t = now()
    db.add(SalesCall(lead_id=lead.id, rep=rep, outcome=outcome, reached=reached, note=(note or None),
                     created_at=t))
    if tags:
        lead.tags = sorted(set((lead.tags or []) + list(tags)))
    add_note(lead, rep_name or rep, note)
    lead.last_outcome = outcome
    lead.last_call_at = t
    if not lead.assigned_to:
        lead.assigned_to = rep
    pts = award(db, rep, "call", cfg, lead.id)
    if reached:
        pts += award(db, rep, "reached", cfg, lead.id)
        lead.tries = 0
        lead.round_started_at = None

    when = (datetime.combine(next_date, datetime.min.time()) + timedelta(hours=11)) if next_date else None
    msg = ""
    if outcome in ("no_answer", "busy", "gatekeeper"):
        lead.tries = (lead.tries or 0) + 1
        lead.round_started_at = lead.round_started_at or t
        long_enough = (t - lead.round_started_at) >= timedelta(days=r["try_days"])
        if lead.tries >= r["max_tries"] and long_enough:
            _rest(lead, "unreachable", r["unreachable_rest"])
            msg = f"No luck after {r['max_tries']} tries. Resting {r['unreachable_rest']} days, then it comes back."
        else:
            lead.stage = "trying" if outcome == "no_answer" else "followup"
            lead.next_at = when or (t + timedelta(days=default_days or r["retry_days"]))
            msg = f"Try {lead.tries} of {r['max_tries']}. Next call {lead.next_at:%a %d %b}."
    elif outcome in ("call_later", "whatsapp"):
        lead.stage = "followup"
        lead.next_at = when or (t + timedelta(days=default_days))
        msg = f"Follow-up set for {lead.next_at:%a %d %b}."
    elif outcome == "not_interested":
        _rest(lead, "cooling", r["not_interested_rest"], note or "Not interested")
        msg = f"Cooling for {r['not_interested_rest']} days. It comes back with your notes."
    elif outcome == "wrong_number":
        lead.stage = "disqualified"
        lead.next_at = None
        lead.last_reason = "Wrong number"
        msg = "Marked wrong number. It won't come back."
    elif outcome == "demo_booked":
        msg = "Pick the demo slot."
    pts += daily_bonus(db, rep, cfg)
    db.commit()
    return {"points": pts, "message": msg}


def daily_bonus(db, rep: str, cfg: dict) -> int:
    """+daily points once, the moment today's call target is hit."""
    db.flush()
    if calls_today(db, rep) < cfg["targets"]["calls_day"]:
        return 0
    got = db.query(SalesPoints).filter(SalesPoints.rep == rep, SalesPoints.kind == "daily",
                                       SalesPoints.day == today().isoformat()).first()
    return 0 if got else award(db, rep, "daily", cfg)


def link_business(db, lead: SalesLead, business_id: int) -> int:
    """A signed lead was added as a business (Admin -> Add a business). Setup on or before the
    agreed setup day earns the rep the "setup on time" points."""
    lead.business_id = business_id
    demo = (db.query(SalesDemo).filter(SalesDemo.lead_id == lead.id, SalesDemo.status == "signed")
            .order_by(SalesDemo.id.desc()).first())
    pts = 0
    if demo and (demo.setup_at is None or today() <= demo.setup_at.date()):
        pts = award(db, demo.rep, "setup", settings(db), lead.id)
    db.commit()
    return pts


def disqualify(db, lead: SalesLead, reason: str, who: str) -> None:
    lead.stage = "disqualified"
    lead.next_at = None
    lead.last_reason = reason or "Not a fit"
    add_note(lead, who, f"Disqualified: {lead.last_reason}")
    db.commit()


def restore(db, lead: SalesLead, who: str) -> None:
    lead.stage = "ready" if (lead.comebacks or lead.last_call_at) else "new"
    lead.next_at = now()
    lead.tries = 0
    add_note(lead, who, "Put back on the list")
    db.commit()


def slot_times(cfg: dict) -> list[tuple[int, int]]:
    out = []
    for s in cfg["slots"]:
        try:
            h, m = s.split(":")
            out.append((int(h), int(m)))
        except ValueError:
            continue
    return out


def demo_dates(cfg: dict, count: int = 4) -> list[date]:
    """The next `count` demo days (today counts if it's a demo day and slots remain)."""
    out, d = [], today()
    while len(out) < count:
        if d.weekday() in cfg["demo_days"]:
            out.append(d)
        d += timedelta(days=1)
    return out


def slots_for(db, rep: str, day: date, cfg: dict, area: str | None = None) -> list[dict]:
    s = datetime.combine(day, datetime.min.time())
    booked = {d.slot_at: d for d in db.query(SalesDemo).filter(
        SalesDemo.rep == rep, SalesDemo.status == "booked", SalesDemo.slot_at >= s,
        SalesDemo.slot_at < s + timedelta(days=1))}
    leads = {l.id: l for l in db.query(SalesLead).filter(SalesLead.id.in_([d.lead_id for d in booked.values()]))} if booked else {}
    times = [s.replace(hour=h, minute=m) for h, m in slot_times(cfg)]
    out = []
    for i, at in enumerate(times):
        d = booked.get(at)
        near = False
        if not d and area:
            for j in (i - 1, i + 1):
                if 0 <= j < len(times) and times[j] in booked:
                    other = leads.get(booked[times[j]].lead_id)
                    if other and (other.area or "").lower() == area.lower():
                        near = True
        out.append({"at": at, "label": at.strftime("%-I:%M"), "ampm": at.strftime("%p").lower(),
                    "taken": d is not None, "lead": leads.get(d.lead_id) if d else None,
                    "past": at < now(), "near": near})
    return out


def book_demo(db, lead: SalesLead, rep: str, slot_at: datetime, cfg: dict, price_told: bool = False,
              note: str = "") -> SalesDemo:
    clash = db.query(SalesDemo).filter(SalesDemo.rep == rep, SalesDemo.slot_at == slot_at,
                                       SalesDemo.status == "booked").first()
    if clash:
        raise ValueError("That slot is already taken.")
    for old in db.query(SalesDemo).filter(SalesDemo.lead_id == lead.id, SalesDemo.status == "booked"):
        old.status = "cancelled"          # rebooking moves the demo
    demo = SalesDemo(lead_id=lead.id, rep=rep, slot_at=slot_at, price_told=price_told, note=note or None,
                     created_at=now())
    db.add(demo)
    lead.stage = "demo_booked"
    lead.next_at = slot_at
    lead.tries = 0
    if not lead.assigned_to:
        lead.assigned_to = rep
    db.flush()
    award(db, rep, "demo_booked", cfg, lead.id)
    db.commit()
    return demo


def demo_result(db, demo: SalesDemo, result: str, cfg: dict, who: str, price: int | None = None,
                payment_ref: str = "", setup_at: datetime | None = None, note: str = "",
                product: str = "loyalty") -> dict:
    lead = db.get(SalesLead, demo.lead_id)
    r = cfg["rules"]
    t = now()
    demo.done_at = t
    demo.status = result
    if note:
        demo.note = f"{demo.note}\n{note}" if demo.note else note
        add_note(lead, who, note)
    pts = 0
    if result in ("signed", "thinking", "not_interested"):
        pts += award(db, demo.rep, "demo_held", cfg, lead.id)
    if result == "signed":
        demo.price = price or cfg["prices"].get(product, 5000)
        demo.payment_ref = (payment_ref or "").strip() or None
        demo.setup_at = setup_at
        lead.stage = "pilot"
        lead.next_at = setup_at
        pts += award(db, demo.rep, "pilot", cfg, lead.id)
        msg = "Pilot signed!"
    elif result == "thinking":
        lead.stage = "demo_held"
        lead.next_at = t + timedelta(days=2)
        msg = "Follow up in 2 days, while the demo is fresh."
    elif result == "not_interested":
        _rest(lead, "lost", r["lost_rest"], note or "Said no after the demo")
        msg = f"Resting {r['lost_rest']} days, then it comes back."
    elif result == "no_show":
        lead.no_shows = (lead.no_shows or 0) + 1
        if lead.no_shows >= 2:
            _rest(lead, "cooling", r["noshow_rest"], "Didn't show up twice")
            msg = f"Second no-show. Resting {r['noshow_rest']} days."
        else:
            lead.stage = "followup"
            lead.next_at = t
            msg = f"Call to rebook within {r['noshow_window']} days."
    else:
        raise ValueError("Unknown result")
    lead.last_outcome = result if result != "not_interested" else "lost"
    db.commit()
    return {"points": pts, "message": msg}


# ------------------------------------------------------------------ the call queue

PRIORITY_ORDER = {"A": 0, "B": 1, "C": 2}


def why_now(lead: SalesLead) -> str:
    t = now()
    if lead.stage == "ready":
        reason = f' Last time: "{lead.last_reason}".' if lead.last_reason else ""
        return f"Ready again after resting.{reason}"
    if lead.stage == "demo_held":
        return "Was thinking after the demo. Ask for the pilot."
    if lead.stage == "followup" and lead.last_outcome == "no_show":
        return "Missed the demo. Call to rebook."
    if lead.stage in ("followup", "trying") and lead.next_at:
        when = "today" if lead.next_at.date() == t.date() else (
            f"{(t.date() - lead.next_at.date()).days} days overdue" if lead.next_at.date() < t.date() else lead.next_at.strftime("%a"))
        if lead.last_outcome == "no_answer":
            return f"No answer {lead.tries}× so far. Due {when}; try a different time of day."
        if lead.last_outcome == "call_later":
            return f"Owner asked to be called back. Due {when}."
        if lead.last_outcome == "whatsapp":
            return f"Details sent on WhatsApp. Ask if they saw them. Due {when}."
        if lead.last_outcome in ("busy", "gatekeeper"):
            return f"Didn't reach the owner last time. Due {when}."
        return f"Follow-up due {when}."
    if lead.stage == "demo_booked":
        return "Demo booked. Confirm it on WhatsApp."
    return "Never called. Ask for the owner, then the POS question."


def short_why(lead: SalesLead) -> str:
    """One line for the queue list."""
    if lead.stage != "new":
        return why_now(lead)
    bits = []
    if lead.rating:
        bits.append(f"{lead.rating:g}★" + (f" ({lead.reviews})" if lead.reviews else ""))
    if lead.priority:
        bits.append(f"priority {lead.priority}")
    return "Never called" + (" · " + " · ".join(bits) if bits else "")


def queue(db, rep: str, limit: int = 60) -> dict:
    """Today's list for one rep: follow-ups due, then ready-again, then new leads (best first)."""
    t = now()
    end_of_day = datetime.combine(t.date(), datetime.max.time())
    mine = db.query(SalesLead).filter(SalesLead.assigned_to == rep)
    due = (mine.filter(SalesLead.stage.in_(("trying", "followup", "demo_held")), SalesLead.next_at <= end_of_day)
           .order_by(SalesLead.next_at).all())
    ready = mine.filter(SalesLead.stage == "ready").all()
    ready.sort(key=lambda l: (l.comebacks or 0, -(l.rating or 0)))
    new = mine.filter(SalesLead.stage == "new").all()
    new.sort(key=lambda l: (PRIORITY_ORDER.get(l.priority or "", 3), -(l.rating or 0), -(l.reviews or 0)))
    items = ([("due", l) for l in due] + [("ready", l) for l in ready] + [("new", l) for l in new])[:limit]
    return {"items": [{"kind": k, "lead": l, "why": why_now(l), "short": short_why(l)} for k, l in items],
            "due": len(due), "ready": len(ready), "new": len(new)}


def next_after(db, rep: str, lead_id: int) -> SalesLead | None:
    for it in queue(db, rep, limit=5)["items"]:
        if it["lead"].id != lead_id:
            return it["lead"]
    return None


# ------------------------------------------------------------------ lead health and areas

def stage_counts(db, rep: str | None = None) -> dict:
    q = db.query(SalesLead.stage, func.count()).group_by(SalesLead.stage)
    if rep:
        q = q.filter(SalesLead.assigned_to == rep)
    out = {k: 0 for k in STAGES}
    for st, n in q:
        out[st] = n
    out["all"] = sum(v for k, v in out.items() if k in STAGES)
    return out


def weekly_use(db) -> float:
    """How many fresh leads the team uses up per week: first-ever calls in the last 14 days, halved."""
    since = now() - timedelta(days=14)
    firsts = (db.query(SalesCall.lead_id, func.min(SalesCall.created_at).label("first"))
              .group_by(SalesCall.lead_id).subquery())
    n = db.query(func.count()).select_from(firsts).filter(firsts.c.first >= since).scalar() or 0
    return n / 2


def runway_weeks(fresh: int, per_week: float) -> float | None:
    return None if per_week <= 0 else round(fresh / per_week, 1)


def area_stats(db) -> list[dict]:
    rows = defaultdict(lambda: defaultdict(int))
    for area, stage, n in db.query(SalesLead.area, SalesLead.stage, func.count()).group_by(SalesLead.area, SalesLead.stage):
        rows[area or "No area"][stage] += n
    since = now() - timedelta(days=14)
    firsts = (db.query(SalesCall.lead_id, func.min(SalesCall.created_at).label("first"))
              .group_by(SalesCall.lead_id).subquery())
    used = defaultdict(int)
    for area, n in (db.query(SalesLead.area, func.count()).join(firsts, firsts.c.lead_id == SalesLead.id)
                    .filter(firsts.c.first >= since).group_by(SalesLead.area)):
        used[area or "No area"] = n / 2
    owners = {a.name.lower(): a.owner for a in db.query(SalesArea)}
    out = []
    for area, c in rows.items():
        total = sum(c.values())
        fresh = c["new"]
        resting = sum(c[s] for s in RESTING)
        working = sum(c[s] for s in ("trying", "followup", "demo_booked", "demo_held"))
        out_ = c["disqualified"] + c["archived"]
        mix = [("fresh", fresh), ("working", working), ("ready", c["ready"]), ("resting", resting),
               ("pilot", c["pilot"]), ("out", out_)]
        out.append({"area": area, "total": total, "fresh": fresh, "ready": c["ready"], "resting": resting,
                    "working": working, "out": out_, "pilots": c["pilot"], "owner": owners.get(area.lower()),
                    "runway": runway_weeks(fresh + c["ready"], used[area]),
                    "mix": [(k, int(100 * v / max(1, total))) for k, v in mix if v]})
    out.sort(key=lambda r: (-r["total"], r["area"]))
    return out


# ------------------------------------------------------------------ badges

BADGE_GROUPS = [("calls", "Calling"), ("steady", "Consistency"), ("demos", "Demos"), ("pilots", "Pilots"),
                ("levels", "Levels")]
# key, name, icon, how to earn it, group
BADGES = [
    ("first_call", "First dial", "bi-telephone", "Make your first call", "calls"),
    ("calls_100", "Warmed up", "bi-telephone-outbound", "100 calls in total", "calls"),
    ("calls_500", "Dialer", "bi-telephone-plus", "500 calls in total", "calls"),
    ("calls_1000", "Iron ear", "bi-headset", "1,000 calls in total", "calls"),
    ("full_day", "Full day", "bi-sun", "Hit the daily call target", "calls"),
    ("double_day", "Double shift", "bi-lightning-charge", "Twice the daily target in one day", "calls"),
    ("early_bird", "Early bird", "bi-sunrise", "10 calls before 11 am in a day", "calls"),
    ("week100", "Century", "bi-123", "100 calls in one week", "calls"),
    ("reached_25", "Good talker", "bi-chat-quote", "25 owners reached in one week", "calls"),
    ("streak5", "On a roll", "bi-fire", "5-day streak", "steady"),
    ("streak10", "Unstoppable", "bi-rocket-takeoff", "10-day streak", "steady"),
    ("streak20", "Iron streak", "bi-shield-check", "20-day streak", "steady"),
    ("full_week", "Full week", "bi-calendar2-check", "Every weekly target in one week", "steady"),
    ("top_week", "Top of the week", "bi-award", "Most points in a finished week", "steady"),
    ("first_demo", "Foot in the door", "bi-door-open", "Book your first demo", "demos"),
    ("demos_10", "Booker", "bi-calendar-plus", "10 demos booked", "demos"),
    ("demos_25", "Calendar filler", "bi-calendar-week", "25 demos booked", "demos"),
    ("packed_day", "Packed day", "bi-calendar3", "4 demos on one day", "demos"),
    ("full_house", "Full house", "bi-house-check", "6 demos on one day", "demos"),
    ("attendance", "Perfect attendance", "bi-person-check", "5 demos in a row, no no-shows", "demos"),
    ("first_pilot", "First pilot", "bi-trophy", "Sign your first pilot", "pilots"),
    ("two_in_day", "Double", "bi-2-circle", "2 pilots on one day", "pilots"),
    ("hat_trick", "Hat-trick", "bi-stars", "3 pilots in one week", "pilots"),
    ("big_ticket", "Big ticket", "bi-gem", "Sign a Book + Loyalty pilot", "pilots"),
    ("closer", "Closer", "bi-patch-check", "5 pilots in total", "pilots"),
    ("pilots_10", "Ten up", "bi-trophy-fill", "10 pilots in total", "pilots"),
    ("pilots_20", "Twenty club", "bi-bank", "20 pilots in total", "pilots"),
    ("comeback", "Second chance", "bi-arrow-repeat", "Sign a lead that came back", "pilots"),
    ("rescue", "The rescue", "bi-life-preserver", "Sign a lead that missed a demo", "pilots"),
    ("sharpshooter", "Sharpshooter", "bi-bullseye", "Sign half of 6+ demos in 30 days", "pilots"),
    ("setup_3", "Setup sprinter", "bi-tools", "3 setups on time", "pilots"),
    ("level3", "Door Opener", "bi-key", "Reach level 3", "levels"),
    ("level5", "Closer level", "bi-star", "Reach level 5", "levels"),
    ("level6", "Rainmaker", "bi-cloud-rain", "Reach level 6", "levels"),
]
HELD = ("signed", "thinking", "not_interested")


def _best_streak(days_done: set, since: date) -> int:
    best = run = 0
    d = since
    while d <= today():
        if d.isoformat() in days_done:
            run += 1
            best = max(best, run)
        elif d.weekday() != 6 and d != today():
            run = 0
        d += timedelta(days=1)
    return best


def _badge_values(db, rep: str, cfg: dict) -> dict:
    """key -> (value, goal) for every badge."""
    t = cfg["targets"]
    calls = db.query(SalesCall.created_at, SalesCall.reached).filter(SalesCall.rep == rep).all()
    per_day, early, week_calls, week_reached = defaultdict(int), defaultdict(int), defaultdict(int), defaultdict(int)
    for at, reached in calls:
        per_day[at.date()] += 1
        week_calls[week_start(at.date())] += 1
        if reached:
            week_reached[week_start(at.date())] += 1
        if at.hour < 11:
            early[at.date()] += 1
    demos = db.query(SalesDemo).filter(SalesDemo.rep == rep, SalesDemo.status != "cancelled").all()
    demos_by_day = defaultdict(int)
    for d in demos:
        demos_by_day[d.slot_at.date()] += 1
    done = sorted([d for d in demos if d.status != "booked"], key=lambda d: d.slot_at)
    run = best_run = 0
    for d in done:
        run = run + 1 if d.status in HELD else 0
        best_run = max(best_run, run)
    signed = [d for d in done if d.status == "signed"]
    pilots_day, pilots_week = defaultdict(int), defaultdict(int)
    for d in signed:
        when = (d.done_at or d.slot_at).date()
        pilots_day[when] += 1
        pilots_week[week_start(when)] += 1
    signed_leads = db.query(SalesLead).filter(SalesLead.id.in_([d.lead_id for d in signed])).all() if signed else []
    month_ago = now() - timedelta(days=30)
    held30 = [d for d in done if d.status in HELD and (d.done_at or d.slot_at) >= month_ago]
    signed30 = sum(1 for d in held30 if d.status == "signed")
    # a day is "done" at the daily call target or with a demo held
    since = today() - timedelta(days=180)
    days_done = {k.isoformat() for k, n in per_day.items() if n >= t["calls_day"]}
    days_done |= {d.slot_at.date().isoformat() for d in done if d.status in HELD}
    best_streak = _best_streak(days_done, since)
    # weekly targets, all in one week
    booked_w, held_w = defaultdict(int), defaultdict(int)
    for d in demos:
        booked_w[week_start(d.created_at.date())] += 1
        if d.status in HELD:
            held_w[week_start((d.done_at or d.slot_at).date())] += 1
    full_week = any(week_calls[w] >= t["calls_week"] and week_reached[w] >= t["reached_week"]
                    and booked_w[w] >= t["booked_week"] and held_w[w] >= t["held_week"]
                    and pilots_week[w] >= t["pilots_week"] for w in week_calls)
    # most points in a finished week (with someone else in the running)
    weeks = defaultdict(lambda: defaultdict(int))
    for r_, day_, pts_ in db.query(SalesPoints.rep, SalesPoints.day, SalesPoints.points).filter(
            SalesPoints.day < week_start().isoformat()):
        weeks[week_start(date.fromisoformat(day_))][r_] += pts_
    top = any(len(w) > 1 and w.get(rep, 0) > 0 and w.get(rep, 0) == max(w.values())
              and list(w.values()).count(w[rep]) == 1 for w in weeks.values())
    pts = total_points(db, rep)
    lvl = level(pts)["n"]
    setups = db.query(SalesPoints).filter(SalesPoints.rep == rep, SalesPoints.kind == "setup").count()
    n_calls, n_demos, n_pilots = len(calls), len(demos), len(signed)
    best_day = max(per_day.values(), default=0)
    yes = lambda ok: (1 if ok else 0, 1)
    return {
        "first_call": (min(n_calls, 1), 1), "calls_100": (n_calls, 100), "calls_500": (n_calls, 500),
        "calls_1000": (n_calls, 1000), "full_day": (best_day, t["calls_day"]),
        "double_day": (best_day, 2 * t["calls_day"]), "early_bird": (max(early.values(), default=0), 10),
        "week100": (max(week_calls.values(), default=0), 100),
        "reached_25": (max(week_reached.values(), default=0), 25),
        "streak5": (best_streak, 5), "streak10": (best_streak, 10), "streak20": (best_streak, 20),
        "full_week": yes(full_week), "top_week": yes(top),
        "first_demo": (min(n_demos, 1), 1), "demos_10": (n_demos, 10), "demos_25": (n_demos, 25),
        "packed_day": (max(demos_by_day.values(), default=0), 4),
        "full_house": (max(demos_by_day.values(), default=0), 6), "attendance": (best_run, 5),
        "first_pilot": (min(n_pilots, 1), 1), "two_in_day": (max(pilots_day.values(), default=0), 2),
        "hat_trick": (max(pilots_week.values(), default=0), 3),
        "big_ticket": yes(any((d.price or 0) >= cfg["prices"].get("both", 7500) for d in signed)),
        "closer": (n_pilots, 5), "pilots_10": (n_pilots, 10), "pilots_20": (n_pilots, 20),
        "comeback": yes(any(l.comebacks for l in signed_leads)),
        "rescue": yes(any(l.no_shows for l in signed_leads)),
        "sharpshooter": yes(len(held30) >= 6 and signed30 * 2 >= len(held30)),
        "setup_3": (setups, 3), "level3": (lvl, 3), "level5": (lvl, 5), "level6": (lvl, 6),
    }


def badges(db, rep: str, cfg: dict, streak_now: int | None = None) -> list[dict]:
    """Every badge with progress. Once earned, a badge stays earned (with its date)."""
    vals = _badge_values(db, rep, cfg)
    earned = {b.key: b.earned_at for b in db.query(SalesBadge).filter(SalesBadge.rep == rep)}
    out = []
    for key, name, icon, how, group in BADGES:
        v, goal = vals.get(key, (0, 1))
        have = v >= goal or key in earned
        out.append({"key": key, "name": name, "icon": icon, "how": how, "group": group, "have": have,
                    "value": min(v, goal), "goal": goal, "pct": 100 if have else int(100 * min(v, goal) / max(1, goal)),
                    "counted": goal > 1, "earned_at": earned.get(key)})
    return out


def sync_badges(db, rep: str, cfg: dict | None = None) -> list[dict]:
    """Save newly earned badges and return them (for the "New badge!" moment)."""
    cfg = cfg or settings(db)
    db.flush()
    have = {b.key for b in db.query(SalesBadge).filter(SalesBadge.rep == rep)}
    new = [b for b in badges(db, rep, cfg) if b["have"] and b["key"] not in have]
    for b in new:
        db.add(SalesBadge(rep=rep, key=b["key"], earned_at=now()))
    if new:
        db.commit()
    return new


def leaderboard(db, cfg: dict, since: date | None = None) -> list[dict]:
    rows = []
    for r in reps(db, cfg):
        w = rep_week(db, r["key"], since)
        rows.append({**r, **w, "initials": initials(r["name"])})
    rows.sort(key=lambda x: (-x["points"], -x["pilots"], -x["calls"], x["name"]))
    for i, r in enumerate(rows):
        r["rank"] = i + 1
    return rows


def last_win(db, rep: str | None = None) -> dict | None:
    """The latest good thing that happened (for the little toast on Today)."""
    q = db.query(SalesPoints).filter(SalesPoints.kind.in_(("pilot", "demo_booked", "daily")))
    if rep:
        q = q.filter(SalesPoints.rep == rep)
    p = q.order_by(SalesPoints.id.desc()).first()
    if not p:
        return None
    lead = db.get(SalesLead, p.lead_id) if p.lead_id else None
    text = {"pilot": "signed a pilot", "demo_booked": "booked a demo", "daily": "hit the daily target"}[p.kind]
    return {"rep": p.rep, "text": text, "lead": lead.name if lead else "", "points": p.points, "at": p.created_at}


def team_wins(db, limit: int = 8) -> list[dict]:
    names = rep_names(db)
    out = []
    for p in (db.query(SalesPoints).filter(SalesPoints.kind.in_(("pilot", "demo_booked")))
              .order_by(SalesPoints.id.desc()).limit(limit)):
        lead = db.get(SalesLead, p.lead_id) if p.lead_id else None
        out.append({"who": names.get(p.rep, p.rep), "what": "signed" if p.kind == "pilot" else "booked a demo with",
                    "lead": lead.name if lead else "", "at": p.created_at, "pilot": p.kind == "pilot"})
    return out


# ------------------------------------------------------------------ phone helpers

def digits(phone: str | None) -> str:
    d = re.sub(r"\D", "", phone or "")
    if len(d) == 10:
        d = "91" + d
    return d


def pretty_phone(phone: str | None) -> str:
    d = digits(phone)
    if len(d) == 12 and d.startswith("91"):
        return f"+91 {d[2:7]} {d[7:]}"
    return phone or ""
