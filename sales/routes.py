"""
sales/routes.py: every page under /admin/sales (Admin -> the gold Sales button).

Reps (staff accounts) see Today, Demo days, My week and Add a lead, and only their own leads.
The founder sees everything: Overview, Leads, Find leads, Lifecycle rules, Team & rewards,
plus his own calls, demos and week, because he sells too.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from activity_log import log_event
from database import get_db
from sales import engine as E
from sales import places
from sales.importer import apply_import, parse_csv
from sales.models import SalesArea, SalesCall, SalesDemo, SalesLead, SalesSearch
from staff_access import identity, is_founder

router = APIRouter(prefix="/admin/sales")
templates = Jinja2Templates(directory="templates")
templates.env.globals.update(STAGES=E.STAGES, OUTCOMES=E.OUTCOMES, pretty_phone=E.pretty_phone, digits=E.digits,
                             initials=E.initials)
FLASH = "s_flash"


def _inr(n) -> str:
    """Indian grouping: 1,25,000."""
    s = str(int(n or 0))
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts + [tail])


templates.env.filters["inr"] = _inr


# ------------------------------------------------------------------ helpers

def _me(request: Request) -> tuple[dict, str, bool]:
    who = identity(request)
    return who, E.rep_key(who), who.get("role") == "founder"


def _founder_only(request: Request) -> None:
    if not is_founder(request):
        raise HTTPException(status_code=403, detail="Founder only")


def _go(url: str, flash: str | None = None, points: int = 0, err: bool = False,
        badges: list | None = None) -> RedirectResponse:
    r = RedirectResponse(url=url, status_code=303)
    if flash or points or badges:
        new = [[b["name"], b["icon"], b["how"]] for b in (badges or [])][:3]
        r.set_cookie(FLASH, quote(json.dumps({"m": flash or "", "p": points, "e": err, "b": new})), max_age=60,
                     httponly=True, samesite="lax", path="/admin/sales")
    return r


def _render(request: Request, db: Session, name: str, nav: str, **ctx) -> HTMLResponse:
    who, rep, founder = _me(request)
    cfg = ctx.pop("cfg", None) or E.settings(db)
    flash = None
    raw = request.cookies.get(FLASH)
    if raw:
        try:
            from urllib.parse import unquote
            flash = json.loads(unquote(raw))
        except ValueError:
            flash = None
    q = E.queue(db, rep, limit=1)
    context = {"nav": nav, "who": who, "rep": rep, "is_founder": founder, "cfg": cfg,
               "me_name": cfg["founder_name"] if founder else who.get("name"),
               "nav_due": q["due"] + q["ready"],
               "flash": (flash or {}).get("m"), "flash_err": (flash or {}).get("e"),
               "won": (flash or {}).get("p") or 0, "new_badges": (flash or {}).get("b") or [], "now": E.now(), "today": E.today(), **ctx}
    resp = templates.TemplateResponse(request=request, name=name, context=context)
    if raw:
        resp.delete_cookie(FLASH, path="/admin/sales")
    return resp


def _lead(request: Request, db: Session, lead_id: int) -> SalesLead:
    lead = db.get(SalesLead, lead_id)
    _, rep, founder = _me(request)
    if lead is None or (not founder and lead.assigned_to != rep):
        raise HTTPException(status_code=404, detail="Lead not found")
    return lead


def _demo(request: Request, db: Session, demo_id: int) -> SalesDemo:
    demo = db.get(SalesDemo, demo_id)
    _, rep, founder = _me(request)
    if demo is None or (not founder and demo.rep != rep):
        raise HTTPException(status_code=404, detail="Demo not found")
    return demo


def _parse_day(raw: str | None) -> date | None:
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def _wa(phone: str | None, text: str) -> str | None:
    d = E.digits(phone)
    return f"https://wa.me/{d}?text={quote(text)}" if len(d) >= 11 else None


def _history(db: Session, lead: SalesLead, names: dict) -> list[dict]:
    out = []
    for c in db.query(SalesCall).filter(SalesCall.lead_id == lead.id).order_by(SalesCall.id.desc()).limit(30):
        out.append({"at": c.created_at, "who": names.get(c.rep, c.rep),
                    "what": E.OUTCOMES.get(c.outcome, (c.outcome,))[0], "note": c.note})
    for d in db.query(SalesDemo).filter(SalesDemo.lead_id == lead.id):
        what = f"Demo {d.slot_at:%a %d %b, %-I:%M %p}"
        if d.status != "booked":
            what += f": {E.DEMO_RESULTS.get(d.status, d.status.replace('_', ' '))}"
        out.append({"at": d.done_at or d.created_at, "who": names.get(d.rep, d.rep), "what": what, "note": None})
    out.sort(key=lambda x: x["at"], reverse=True)
    return out


async def _form(request: Request) -> dict:
    f = await request.form()
    return {k: f.getlist(k) if len(f.getlist(k)) > 1 else (f.get(k) or "") for k in f.keys()}


def _int(v, default=0, lo=0, hi=100000) -> int:
    try:
        return max(lo, min(hi, int(str(v).strip())))
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ entry + badge

@router.get("", response_class=HTMLResponse)
def sales_home(request: Request, db: Session = Depends(get_db)):
    if not is_founder(request):
        return RedirectResponse(url="/admin/sales/today", status_code=303)
    return overview(request, db)


@router.get("/badge")
def badge(request: Request, db: Session = Depends(get_db)):
    """The number on the gold Sales button in Admin: calls due today for whoever is looking."""
    _, rep, _ = _me(request)
    E.wake(db)
    q = E.queue(db, rep, limit=1)
    return JSONResponse({"n": q["due"] + q["ready"]})


# ------------------------------------------------------------------ founder: overview

@router.get("/overview", response_class=HTMLResponse)
def overview(request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    cfg = E.settings(db)
    E.wake(db, cfg)
    team = E.reps(db, cfg)
    n = max(1, len(team))
    week = E.rep_week(db, None)
    month = E.rep_week(db, None, since=E.today() - timedelta(days=30))
    counts = E.stage_counts(db)
    use = E.weekly_use(db)
    fresh = counts["new"] + counts["ready"]
    areas = E.area_stats(db)
    names = E.rep_names(db, cfg)
    t = cfg["targets"]
    # demo slots on the next demo days (each rep has their own slots on each demo day)
    next_days = E.demo_dates(cfg, max(1, len(cfg["demo_days"])))
    slots_total = len(cfg["slots"]) * len(next_days) * n
    slots_used = db.query(SalesDemo).filter(
        SalesDemo.slot_at >= datetime.combine(next_days[0], datetime.min.time()),
        SalesDemo.slot_at < datetime.combine(next_days[-1] + timedelta(days=1), datetime.min.time()),
        SalesDemo.status != "cancelled").count()
    alerts = []
    for a in areas:
        if a["runway"] is not None and a["runway"] < 2 and a["area"] != "No area":
            alerts.append(("bi-hourglass-bottom", f"{a['area']} runs out of fresh leads in about {a['runway']:g} weeks.",
                           f"/admin/sales/find?area={quote(a['area'])}", "Find leads"))
    tomorrow = E.today() + timedelta(days=1)
    unconf = db.query(SalesDemo).filter(
        SalesDemo.status == "booked", SalesDemo.confirmed.is_(False),
        SalesDemo.slot_at >= datetime.combine(E.today(), datetime.min.time()),
        SalesDemo.slot_at < datetime.combine(tomorrow + timedelta(days=1), datetime.min.time())).count()
    if unconf:
        alerts.append(("bi-calendar-x", f"{unconf} demo{'s' if unconf != 1 else ''} today or tomorrow not confirmed on WhatsApp yet.",
                       "/admin/sales/leads?stage=demo_booked", "See them"))
    start_today = datetime.combine(E.today(), datetime.min.time())
    for r in team:
        overdue = db.query(SalesLead).filter(SalesLead.assigned_to == r["key"],
                                             SalesLead.stage.in_(("trying", "followup", "demo_held")),
                                             SalesLead.next_at < start_today).count()
        if overdue >= 5:
            alerts.append(("bi-exclamation-circle", f"{r['name']} has {overdue} overdue follow-ups.",
                           f"/admin/sales/leads?rep={quote(r['key'])}&due=1", "Open"))
    goal = E.goal_progress(db, cfg)
    if goal["behind"] and goal["done"] < goal["goal"]:
        alerts.append(("bi-graph-down-arrow", f"Behind pace: {goal['done']} pilots, {goal['expected']} expected by today. "
                       f"{goal['per_week']} a week from here gets to {goal['goal']}.", "/admin/sales/team", "Targets"))
    return _render(request, db, "sales/overview.html", "overview", cfg=cfg, goal=goal, week=week,
                   board=E.leaderboard(db, cfg), funnel=E.funnel(month), counts=counts,
                   runway=E.runway_weeks(fresh, use), fresh=fresh, areas=areas, names=names,
                   alerts=alerts[:4], next_days=next_days, slots_total=slots_total, slots_used=slots_used, targets=t, team_n=n,
                   wins=E.team_wins(db, 6), use=use)


# ------------------------------------------------------------------ rep: today

@router.get("/today", response_class=HTMLResponse)
def today_page(request: Request, db: Session = Depends(get_db)):
    who, rep, founder = _me(request)
    cfg = E.settings(db)
    E.wake(db, cfg)
    q = E.queue(db, rep, limit=40)
    week = E.rep_week(db, rep)
    done = E.calls_today(db, rep)
    demos_today = db.query(SalesDemo).filter(
        SalesDemo.rep == rep, SalesDemo.status == "booked",
        SalesDemo.slot_at >= datetime.combine(E.today(), datetime.min.time()),
        SalesDemo.slot_at < datetime.combine(E.today() + timedelta(days=1), datetime.min.time())).count()
    hour = E.now().hour
    greet = "Good morning" if hour < 12 else ("Good afternoon" if hour < 17 else "Good evening")
    window = ("Good window till 1 pm" if 10 <= hour < 13 else "Good window till 7 pm" if 15 <= hour < 19
              else "Owners are busy now; try after 3 pm" if 13 <= hour < 15 else "Best hours: 11-1 and 4-7")
    name = cfg["founder_name"] if founder else who.get("name", "")
    return _render(request, db, "sales/today.html", "today", cfg=cfg, q=q, nxt=(q["items"][0] if q["items"] else None),
                   rest=q["items"][1:15], week=week, done=done, target=cfg["targets"]["calls_day"],
                   streak=E.streak(db, rep, cfg), points=E.total_points(db, rep), win=E.last_win(db, rep),
                   greet=f"{greet}, {name.split(' ')[0]}", window=window, demos_today=demos_today,
                   is_demo_day=E.today().weekday() in cfg["demo_days"])


@router.post("/lead/{lead_id}/skip")
def skip(lead_id: int, request: Request, db: Session = Depends(get_db)):
    lead = _lead(request, db, lead_id)
    lead.next_at = datetime.combine(E.today() + timedelta(days=1), datetime.min.time()) + timedelta(hours=11)
    db.commit()
    return _go("/admin/sales/today", f"Skipped {lead.name} until tomorrow.")


# ------------------------------------------------------------------ rep: call & outcome

@router.get("/lead/{lead_id}/call", response_class=HTMLResponse)
def call_page(lead_id: int, request: Request, db: Session = Depends(get_db)):
    lead = _lead(request, db, lead_id)
    cfg = E.settings(db)
    names = E.rep_names(db, cfg)
    t = E.today()
    nxt_mon = t + timedelta(days=(7 - t.weekday()) or 7)
    dates = [("1", "Tomorrow", t + timedelta(days=1)), ("2", "In 2 days", t + timedelta(days=2)),
             ("3", "In 3 days", t + timedelta(days=3)), ("mon", "Next Monday", nxt_mon)]
    _, rep, _ = _me(request)
    return _render(request, db, "sales/call.html", "today", cfg=cfg, lead=lead, history=_history(db, lead, names),
                   dates=dates, tags=E.QUICK_TAGS, reasons=E.DQ_REASONS, why=E.why_now(lead),
                   owner=names.get(lead.assigned_to or "", "Nobody"), done=E.calls_today(db, rep),
                   wa=_wa(lead.phone, f"Hi, this is {names.get(rep, '')} from Verzio."))


@router.post("/lead/{lead_id}/call")
async def call_save(lead_id: int, request: Request, db: Session = Depends(get_db)):
    lead = _lead(request, db, lead_id)
    who, rep, founder = _me(request)
    cfg = E.settings(db)
    f = await _form(request)
    outcome = f.get("outcome") or ""
    if outcome not in E.OUTCOMES:
        return _go(f"/admin/sales/lead/{lead.id}/call", "Pick what happened on the call.", err=True)
    nd = None
    when = f.get("when") or ""
    if when == "pick":
        nd = _parse_day(f.get("date"))
    elif when == "mon":
        t = E.today()
        nd = t + timedelta(days=(7 - t.weekday()) or 7)
    elif when.isdigit():
        nd = E.today() + timedelta(days=int(when))
    tags = f.get("tags") or []
    if isinstance(tags, str):
        tags = [tags]
    name = cfg["founder_name"] if founder else who.get("name", "")
    res = E.log_call(db, lead, rep, outcome, cfg, note=f.get("note", ""), tags=[t for t in tags if t in E.QUICK_TAGS],
                     next_date=nd, rep_name=name)
    got = E.sync_badges(db, rep, cfg)
    if outcome == "demo_booked":
        return _go(f"/admin/sales/lead/{lead.id}/book", "Owner said yes! Pick the slot.", res["points"], badges=got)
    nxt = E.next_after(db, rep, lead.id)
    msg = f"{lead.name}: {res['message']}"
    if nxt and f.get("go") != "today":
        return _go(f"/admin/sales/lead/{nxt.id}/call", msg, res["points"], badges=got)
    return _go("/admin/sales/today", msg, res["points"], badges=got)


@router.post("/lead/{lead_id}/notfit")
async def not_fit(lead_id: int, request: Request, db: Session = Depends(get_db)):
    lead = _lead(request, db, lead_id)
    who, rep, founder = _me(request)
    f = await _form(request)
    reason = f.get("reason") if f.get("reason") in E.DQ_REASONS else "Not a fit"
    E.disqualify(db, lead, reason, E.settings(db)["founder_name"] if founder else who.get("name", ""))
    nxt = E.next_after(db, rep, lead.id)
    back = f.get("back") or ""
    if back.startswith("/admin/sales/leads"):
        return _go(back, f"{lead.name} disqualified: {reason}.")
    return _go(f"/admin/sales/lead/{nxt.id}/call" if nxt else "/admin/sales/today",
               f"{lead.name} won't come back ({reason}).")


# ------------------------------------------------------------------ rep: book a demo

def _confirm_text(lead: SalesLead, at: datetime, rep_name: str) -> str:
    return (f"Hi{(' ' + lead.owner_name.split(' ')[0]) if lead.owner_name else ''}, this is {rep_name} from Verzio. "
            f"As discussed, I'll come to {lead.name} on {at:%A %d %b} at {at:%-I:%M %p} to show you how "
            f"Verzio brings your customers back on WhatsApp. It takes 15 minutes. See you then!")


@router.get("/lead/{lead_id}/book", response_class=HTMLResponse)
def book_page(lead_id: int, request: Request, db: Session = Depends(get_db)):
    lead = _lead(request, db, lead_id)
    who, rep, founder = _me(request)
    cfg = E.settings(db)
    days = E.demo_dates(cfg, 4)
    chosen = _parse_day(request.query_params.get("day"))
    if chosen not in days:
        chosen = next((d for d in days if any(not s["taken"] and not s["past"] for s in E.slots_for(db, rep, d, cfg))),
                      days[0])
    day_info = []
    for d in days:
        s = E.slots_for(db, rep, d, cfg)
        day_info.append({"d": d, "free": sum(1 for x in s if not x["taken"] and not x["past"])})
    slots = E.slots_for(db, rep, chosen, cfg, area=lead.area)
    name = cfg["founder_name"] if founder else who.get("name", "")
    sample = _confirm_text(lead, slots[0]["at"] if slots else E.now(), name)
    return _render(request, db, "sales/book.html", "today", cfg=cfg, lead=lead, days=day_info, chosen=chosen,
                   slots=slots, sample=sample, rep_name=name)


@router.post("/lead/{lead_id}/book")
async def book_save(lead_id: int, request: Request, db: Session = Depends(get_db)):
    lead = _lead(request, db, lead_id)
    _, rep, _ = _me(request)
    cfg = E.settings(db)
    f = await _form(request)
    try:
        at = datetime.fromisoformat(f.get("slot") or "")
    except ValueError:
        return _go(f"/admin/sales/lead/{lead.id}/book", "Pick a time slot.", err=True)
    if at.weekday() not in cfg["demo_days"] or at < E.now():
        return _go(f"/admin/sales/lead/{lead.id}/book", "That slot isn't available. Pick another.", err=True)
    try:
        demo = E.book_demo(db, lead, rep, at, cfg, price_told=f.get("price_told") == "on", note=f.get("note", ""))
    except ValueError as e:
        return _go(f"/admin/sales/lead/{lead.id}/book", str(e), err=True)
    return _go(f"/admin/sales/lead/{lead.id}/booked/{demo.id}", None, cfg["points"]["demo_booked"],
               badges=E.sync_badges(db, rep, cfg))


@router.get("/lead/{lead_id}/booked/{demo_id}", response_class=HTMLResponse)
def booked_page(lead_id: int, demo_id: int, request: Request, db: Session = Depends(get_db)):
    lead = _lead(request, db, lead_id)
    demo = _demo(request, db, demo_id)
    who, rep, founder = _me(request)
    cfg = E.settings(db)
    name = cfg["founder_name"] if founder else who.get("name", "")
    text = _confirm_text(lead, demo.slot_at, name)
    nxt = E.next_after(db, rep, lead.id)
    return _render(request, db, "sales/booked.html", "today", cfg=cfg, lead=lead, demo=demo, text=text,
                   wa=_wa(lead.phone, text), nxt=nxt)


# ------------------------------------------------------------------ rep: demo day

@router.get("/demos", response_class=HTMLResponse)
def demos_page(request: Request, db: Session = Depends(get_db)):
    who, rep, founder = _me(request)
    cfg = E.settings(db)
    everyone = founder and request.query_params.get("all") == "1"
    t = E.today()
    days = [d for d in E.demo_dates(cfg, 4)]
    chosen = _parse_day(request.query_params.get("day")) or (t if t.weekday() in cfg["demo_days"] else days[0])
    if chosen not in days:
        days = sorted(set(days + [chosen]))
    s = datetime.combine(chosen, datetime.min.time())
    q = db.query(SalesDemo).filter(SalesDemo.slot_at >= s, SalesDemo.slot_at < s + timedelta(days=1),
                                   SalesDemo.status != "cancelled")
    if not everyone:
        q = q.filter(SalesDemo.rep == rep)
    demos = q.order_by(SalesDemo.slot_at).all()
    leads = {l.id: l for l in db.query(SalesLead).filter(SalesLead.id.in_([d.lead_id for d in demos]))} if demos else {}
    names = E.rep_names(db, cfg)
    nxt = next((d for d in demos if d.status == "booked" and d.slot_at >= E.now() - timedelta(minutes=45)), None) \
        or next((d for d in demos if d.status == "booked"), None)
    counts = {d: db.query(SalesDemo).filter(
        SalesDemo.slot_at >= datetime.combine(d, datetime.min.time()),
        SalesDemo.slot_at < datetime.combine(d + timedelta(days=1), datetime.min.time()),
        SalesDemo.status != "cancelled", *(() if everyone else (SalesDemo.rep == rep,))).count() for d in days}
    signed = [d for d in demos if d.status == "signed"]
    name = cfg["founder_name"] if founder else who.get("name", "")
    links = {}
    for d in demos:
        lead = leads.get(d.lead_id)
        if not lead:
            continue
        links[d.id] = {
            "remind": _wa(lead.phone, f"Hi, {name} from Verzio here. Just confirming our demo today at "
                                      f"{d.slot_at:%-I:%M %p} at {lead.name}. See you then!"),
            "omw": _wa(lead.phone, f"Hi, {name} from Verzio. I'm on my way to {lead.name}, reaching in about 15 minutes."),
            "pay": _wa(lead.phone, f"Here's the Verzio pilot payment link: {cfg['pay_link']}") if cfg.get("pay_link") else None,
            "add": "/admin/new-business?" + urlencode({k: v for k, v in {
                "name": lead.name, "owner_name": lead.owner_name or "", "owner_phone": E.digits(lead.phone)[-10:],
                "kind": "salon" if (lead.category or "").lower() == "salon" else "cafe",
                "product": "both" if (d.price or 0) >= cfg["prices"]["both"] else "loyalty",
                "avg_bill": d.avg_bill or "", "start_date": (d.setup_at.date().isoformat() if d.setup_at else ""),
                "sales_lead": lead.id}.items() if v}),
        }
    return _render(request, db, "sales/demos.html", "demos", cfg=cfg, demos=demos, leads=leads, nxt=nxt,
                   days=days, chosen=chosen, counts=counts, names=names, everyone=everyone, links=links,
                   stats={"signed": len(signed), "collected": sum(d.price or 0 for d in signed),
                          "done": sum(1 for d in demos if d.status != "booked"), "total": len(demos)},
                   setup_default=(chosen + timedelta(days=1)).isoformat())


@router.post("/demo/{demo_id}")
async def demo_save(demo_id: int, request: Request, db: Session = Depends(get_db)):
    demo = _demo(request, db, demo_id)
    who, rep, founder = _me(request)
    cfg = E.settings(db)
    f = await _form(request)
    back = f"/admin/sales/demos?day={demo.slot_at.date().isoformat()}"
    action = f.get("result") or ""
    if action == "confirm":
        demo.confirmed = not demo.confirmed
        db.commit()
        return _go(back, "Marked confirmed." if demo.confirmed else "Marked not confirmed.")
    if action == "rebook":
        demo.status = "cancelled"
        lead = db.get(SalesLead, demo.lead_id)
        lead.stage = "followup"
        lead.next_at = E.now()
        db.commit()
        return _go(f"/admin/sales/lead/{lead.id}/book", "Pick the new slot.")
    if action not in E.DEMO_RESULTS:
        return _go(back, "Pick a result.", err=True)
    if demo.status != "booked":
        return _go(back, "This demo already has a result.", err=True)
    setup_at = None
    price = None
    if action == "signed":
        product = f.get("product") if f.get("product") in cfg["prices"] else "loyalty"
        price = _int(f.get("price"), cfg["prices"][product], 0, 1000000) if f.get("price") else cfg["prices"][product]
        sd = _parse_day(f.get("setup_date"))
        if sd:
            try:
                hh, mm = (f.get("setup_time") or "11:00").split(":")
                setup_at = datetime.combine(sd, datetime.min.time()).replace(hour=int(hh), minute=int(mm))
            except ValueError:
                setup_at = datetime.combine(sd, datetime.min.time()).replace(hour=11)
        demo.avg_bill = _int(f.get("avg_bill"), 0, 0, 100000) or None
    else:
        product = "loyalty"
    name = cfg["founder_name"] if founder else who.get("name", "")
    res = E.demo_result(db, demo, action, cfg, name, price=price, payment_ref=f.get("payment_ref", ""),
                        setup_at=setup_at, note=f.get("note", ""), product=product)
    lead = db.get(SalesLead, demo.lead_id)
    if action == "signed":
        log_event(db=db, event_type="sales_pilot", status="info",
                  message=f"{name} signed {lead.name} (₹{price:,} pilot)", business_id=None)
    return _go(back + "#d" + str(demo.id), f"{lead.name}: {res['message']}", res["points"],
               badges=E.sync_badges(db, demo.rep, cfg) if demo.rep == rep else None)


# ------------------------------------------------------------------ rep: my week

def _badges_for(db: Session, rep: str, cfg: dict) -> list[dict]:
    E.sync_badges(db, rep, cfg)
    return E.badges(db, rep, cfg)


@router.get("/me", response_class=HTMLResponse)
def me_page(request: Request, db: Session = Depends(get_db)):
    who, rep, founder = _me(request)
    cfg = E.settings(db)
    pts = E.total_points(db, rep)
    st = E.streak(db, rep, cfg)
    board = E.leaderboard(db, cfg)
    if founder and not cfg["show_founder"]:
        mine = E.rep_week(db, rep)
        my_rank = None
    else:
        mine = next((r for r in board if r["key"] == rep), None) or E.rep_week(db, rep)
        my_rank = mine.get("rank")
    total_pilots = db.query(SalesDemo).filter(SalesDemo.rep == rep, SalesDemo.status == "signed").count()
    return _render(request, db, "sales/me.html", "me", cfg=cfg, pts=pts, lvl=E.level(pts), streak=st,
                   rank=my_rank, n=len(board), week=mine, total_pilots=total_pilots,
                   cal=E.week_calendar(db, rep, cfg), badges=_badges_for(db, rep, cfg), groups=E.BADGE_GROUPS,
                   board=board,
                   funnel=E.funnel(E.rep_week(db, rep, since=E.today() - timedelta(days=30))),
                   week_pts=E.total_points(db, rep, E.week_start()))


# ------------------------------------------------------------------ add a lead by hand

@router.get("/add", response_class=HTMLResponse)
def add_page(request: Request, db: Session = Depends(get_db)):
    areas = [a.name for a in db.query(SalesArea).order_by(SalesArea.name)]
    return _render(request, db, "sales/add.html", "add" if not is_founder(request) else "leads",
                   areas=areas, cats=E.CATEGORIES, f={})


@router.post("/add")
async def add_save(request: Request, db: Session = Depends(get_db)):
    who, rep, founder = _me(request)
    f = await _form(request)
    name = (f.get("name") or "").strip()[:120]
    phone = E.digits(f.get("phone"))
    if not name:
        return _go("/admin/sales/add", "Type the business name.", err=True)
    if phone and db.query(SalesLead).filter(SalesLead.phone == phone).first():
        old = db.query(SalesLead).filter(SalesLead.phone == phone).first()
        return _go("/admin/sales/add", f"That number is already a lead: {old.name}.", err=True)
    area = (f.get("area") or "").strip()[:60] or None
    owner = rep if not founder else (E.area_owner(db, area) or rep)
    lead = SalesLead(name=name, phone=phone or None, area=area, category=f.get("category") or None,
                     owner_name=(f.get("owner_name") or "").strip()[:80] or None, address=(f.get("address") or "").strip() or None,
                     priority="B", assigned_to=owner, stage="new", source="By hand", created_at=E.now())
    db.add(lead)
    db.commit()
    return _go(f"/admin/sales/lead/{lead.id}/call" if owner == rep else "/admin/sales/leads",
               f"{name} added.")


# ------------------------------------------------------------------ founder: leads

PAGE = 50


@router.get("/leads", response_class=HTMLResponse)
def leads_page(request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    cfg = E.settings(db)
    E.wake(db, cfg)
    p = request.query_params
    q = db.query(SalesLead)
    stage = p.get("stage") or ""
    if stage == "resting":
        q = q.filter(SalesLead.stage.in_(E.RESTING))
    elif stage in E.STAGES:
        q = q.filter(SalesLead.stage == stage)
    if p.get("area"):
        q = q.filter(SalesLead.area == p.get("area"))
    if p.get("rep"):
        q = q.filter(SalesLead.assigned_to.is_(None) if p.get("rep") == "none" else SalesLead.assigned_to == p.get("rep"))
    if p.get("cat"):
        q = q.filter(SalesLead.category == p.get("cat"))
    if p.get("due") == "1":
        q = q.filter(SalesLead.stage.in_(("trying", "followup", "demo_held")),
                     SalesLead.next_at < datetime.combine(E.today(), datetime.min.time()))
    if p.get("q"):
        like = f"%{p.get('q').strip()}%"
        q = q.filter(or_(SalesLead.name.ilike(like), SalesLead.phone.ilike(like), SalesLead.address.ilike(like),
                         SalesLead.owner_name.ilike(like)))
    total = q.count()
    page = _int(p.get("page"), 1, 1, 10000)
    if stage == "new":
        q = q.order_by(SalesLead.priority.is_(None), SalesLead.priority, SalesLead.rating.is_(None),
                       SalesLead.rating.desc(), SalesLead.id)
    else:
        q = q.order_by(SalesLead.next_at.is_(None), SalesLead.next_at, SalesLead.id)
    rows = q.offset((page - 1) * PAGE).limit(PAGE).all()
    counts = E.stage_counts(db)
    counts["resting"] = sum(counts[s] for s in E.RESTING)
    areas = [a for (a,) in db.query(SalesLead.area).filter(SalesLead.area.isnot(None)).distinct().order_by(SalesLead.area)]
    keep = {k: v for k, v in p.items() if k != "page" and v}
    return _render(request, db, "sales/leads.html", "leads", cfg=cfg, rows=rows, total=total, page=page,
                   pages=max(1, -(-total // PAGE)), counts=counts, stage=stage, areas=areas,
                   team=E.reps(db, cfg, include_hidden=True), names=E.rep_names(db, cfg), p=p, cats=E.CATEGORIES,
                   qs=urlencode(keep), keep=keep, reasons=E.DQ_REASONS,
                   stage_url=lambda k: "?" + urlencode({**{a: b for a, b in keep.items() if a != "stage"},
                                                        **({"stage": k} if k else {})}))


@router.post("/leads/bulk")
async def leads_bulk(request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    form = await request.form()
    ids = [int(i) for i in form.getlist("ids") if str(i).isdigit()]
    back = form.get("back") or "/admin/sales/leads"
    if not back.startswith("/admin/sales/leads"):
        back = "/admin/sales/leads"
    if not ids:
        return _go(back, "Tick some leads first.", err=True)
    action = form.get("action") or ""
    leads = db.query(SalesLead).filter(SalesLead.id.in_(ids)).all()
    if action.startswith("assign:"):
        key = action.split(":", 1)[1]
        for l in leads:
            l.assigned_to = None if key == "none" else key
        msg = f"{len(leads)} leads reassigned."
    elif action == "ready":
        for l in leads:
            if l.stage not in ("pilot",):
                l.stage, l.next_at, l.tries = ("ready" if l.last_call_at else "new"), E.now(), 0
        msg = f"{len(leads)} leads put back on the list."
    elif action.startswith("dq:"):
        reason = action.split(":", 1)[1]
        for l in leads:
            l.stage, l.next_at, l.last_reason = "disqualified", None, reason if reason in E.DQ_REASONS else "Not a fit"
        msg = f"{len(leads)} leads disqualified."
    else:
        return _go(back, "Pick what to do with them.", err=True)
    db.commit()
    return _go(back, msg)


@router.get("/leads/{lead_id}", response_class=HTMLResponse)
def lead_detail(lead_id: int, request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    cfg = E.settings(db)
    lead = _lead(request, db, lead_id)
    names = E.rep_names(db, cfg)
    return _render(request, db, "sales/lead.html", "leads", cfg=cfg, lead=lead, history=_history(db, lead, names),
                   names=names, team=E.reps(db, cfg, include_hidden=True), reasons=E.DQ_REASONS, cats=E.CATEGORIES,
                   comebacks_left=max(0, cfg["rules"]["max_comebacks"] - (lead.comebacks or 0)), why=E.why_now(lead))


@router.post("/leads/{lead_id}")
async def lead_save(lead_id: int, request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    cfg = E.settings(db)
    lead = _lead(request, db, lead_id)
    f = await _form(request)
    me = cfg["founder_name"]
    back = f"/admin/sales/leads/{lead.id}"
    action = f.get("action")
    if action == "reassign":
        key = f.get("to") or ""
        lead.assigned_to = None if key == "none" else key
        E.add_note(lead, me, f"Reassigned to {E.rep_names(db, cfg).get(key, 'nobody')}")
        db.commit()
        return _go(back, "Reassigned.")
    if action == "disqualify":
        E.disqualify(db, lead, f.get("reason") if f.get("reason") in E.DQ_REASONS else "Not a fit", me)
        return _go(back, "Disqualified. It won't come back.")
    if action == "restore":
        E.restore(db, lead, me)
        return _go(back, "Back on the list.")
    if action == "note":
        E.add_note(lead, me, f.get("note", ""))
        db.commit()
        return _go(back, "Note added.")
    if action == "edit":
        for k in ("name", "owner_name", "area", "address", "website"):
            v = (f.get(k) or "").strip()
            if k == "name" and not v:
                continue
            setattr(lead, k, v or None)
        lead.phone = E.digits(f.get("phone")) or None
        lead.category = f.get("category") or None
        lead.priority = f.get("priority") if f.get("priority") in ("A", "B", "C") else lead.priority
        db.commit()
        return _go(back, "Saved.")
    return _go(back)


# ------------------------------------------------------------------ founder: lifecycle rules

RULE_FIELDS = [("max_tries", 1, 20), ("try_days", 1, 90), ("retry_days", 1, 14), ("unreachable_rest", 7, 365),
               ("not_interested_rest", 7, 365), ("lost_rest", 7, 365), ("noshow_window", 1, 30),
               ("noshow_rest", 7, 365), ("max_comebacks", 0, 10)]


@router.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    cfg = E.settings(db)
    counts = E.stage_counts(db)
    return _render(request, db, "sales/rules.html", "rules", cfg=cfg, r=cfg["rules"], counts=counts)


@router.post("/rules")
async def rules_save(request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    f = await _form(request)
    cur = E.settings(db)["rules"]
    E.save_settings(db, {"rules": {k: _int(f.get(k), cur[k], lo, hi) for k, lo, hi in RULE_FIELDS}})
    return _go("/admin/sales/rules", "Rules saved. They apply from the next call.")


# ------------------------------------------------------------------ founder: find leads

SUGGEST = ["cafes", "bakeries", "dessert shops", "juice bars", "salons", "ice cream parlours"]


@router.get("/find", response_class=HTMLResponse)
def find_page(request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    cfg = E.settings(db)
    sid = _int(request.query_params.get("s"), 0)
    search = db.get(SalesSearch, sid) if sid else None
    if search and search.category == "__import__":
        search = None
    recent = (db.query(SalesSearch).filter(or_(SalesSearch.category.is_(None), SalesSearch.category != "__import__"))
              .order_by(SalesSearch.id.desc()).limit(8).all())
    areas = [a.name for a in db.query(SalesArea).order_by(SalesArea.name)]
    stats = E.area_stats(db)
    thin = [a for a in stats if a["area"] != "No area"]
    thin.sort(key=lambda a: (a["runway"] if a["runway"] is not None else 99, a["fresh"]))
    summary = None
    if search:
        tags = [r.get("tag") for r in search.results or []]
        summary = {"found": len(tags), "new": tags.count("new"), "dup": tags.count("dup") + tags.count("dq"),
                   "skip": tags.count("chain") + tags.count("nophone") + tags.count("closed")}
    return _render(request, db, "sales/find.html", "find", cfg=cfg, search=search, recent=recent, areas=areas,
                   cats=E.CATEGORIES, suggest=SUGGEST, thin=thin[:4], has_key=bool(places.api_key()),
                   summary=summary, names=E.rep_names(db, cfg), area=request.query_params.get("area", ""),
                   owner=E.area_owner(db, search.area) if search else None)


@router.post("/find")
async def find_run(request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    f = await _form(request)
    what = (f.get("what") or "").strip()[:60]
    area = (f.get("area") or "").strip()[:60]
    if not what or not area:
        return _go("/admin/sales/find", "Type what to look for and the area.", err=True)
    city = (f.get("city") or "Pune").strip()[:40]
    query = f"{what} in {area}, {city}"
    n = _int(f.get("max"), 20, 20, 60)
    try:
        results = await places.search(query, n)
    except RuntimeError as e:
        return _go(f"/admin/sales/find?area={quote(area)}", str(e), err=True)
    except Exception:
        return _go(f"/admin/sales/find?area={quote(area)}", "Google Maps didn't answer. Try again in a minute.", err=True)
    results = places.check(db, results)
    _, rep, _ = _me(request)
    s = SalesSearch(query=query, area=area, category=f.get("category") or None, results=results,
                    found=len(results), by=rep, created_at=E.now())
    db.add(s)
    db.commit()
    return _go(f"/admin/sales/find?s={s.id}")


@router.post("/find/{sid}/add")
async def find_add(sid: int, request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    s = db.get(SalesSearch, sid)
    if s is None or s.category == "__import__":
        raise HTTPException(status_code=404)
    form = await request.form()
    pick = set(form.getlist("pick"))
    owner = form.get("owner") or E.area_owner(db, s.area)
    if s.area and not db.get(SalesArea, s.area):
        db.add(SalesArea(name=s.area, owner=owner))
    added = 0
    results = places.check(db, list(s.results or []))     # re-check: someone may have added them meanwhile
    for r in results:
        if r.get("tag") != "new" or (pick and r.get("place_id") not in pick):
            continue
        db.add(SalesLead(name=r["name"], category=s.category, area=s.area, phone=r.get("phone") or None,
                         priority=r.get("priority"), rating=r.get("rating"), reviews=r.get("reviews"),
                         address=r.get("address"), maps_url=r.get("maps_url"), website=r.get("website") or None,
                         place_id=r.get("place_id"), assigned_to=owner, stage="new", source=s.query,
                         created_at=E.now()))
        added += 1
    s.added = added
    s.results = results
    db.commit()
    who = E.rep_names(db).get(owner or "", "nobody")
    return _go(f"/admin/sales/find?s={s.id}", f"{added} new leads added to {s.area or 'the list'}, assigned to {who}.")


# ------------------------------------------------------------------ founder: team & rewards

@router.get("/team", response_class=HTMLResponse)
def team_page(request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    from staff_access import StaffAccount
    cfg = E.settings(db)
    team = E.reps(db, cfg, include_hidden=True)
    cards = []
    for r in team:
        w = E.rep_week(db, r["key"])
        pts = E.total_points(db, r["key"])
        areas = [a.name for a in db.query(SalesArea).filter(SalesArea.owner == r["key"]).order_by(SalesArea.name)]
        leads = db.query(SalesLead).filter(SalesLead.assigned_to == r["key"], ~SalesLead.stage.in_(E.CLOSED)).count()
        earned = sum(1 for b in _badges_for(db, r["key"], cfg) if b["have"])
        cards.append({**r, **w, "pts": pts, "lvl": E.level(pts), "areas": areas, "leads": leads, "earned": earned,
                      "streak": E.streak(db, r["key"], cfg), "initials": E.initials(r["name"])})
    staff = db.query(StaffAccount).filter(StaffAccount.is_active.is_(True)).order_by(StaffAccount.name).all()
    areas = db.query(SalesArea).order_by(SalesArea.name).all()
    return _render(request, db, "sales/team.html", "team", cfg=cfg, cards=cards, staff=staff, areas=areas,
                   levels=E.LEVELS, badges=E.BADGES, groups=E.BADGE_GROUPS, team=team, names=E.rep_names(db, cfg))


TARGET_KEYS = ["calls_day", "calls_week", "reached_week", "booked_week", "held_week", "pilots_week"]
POINT_KEYS = ["call", "reached", "demo_booked", "demo_held", "pilot", "setup", "daily"]


@router.post("/team")
async def team_save(request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    form = await request.form()
    cfg = E.settings(db)
    sec = form.get("section")
    if sec == "me":
        E.save_settings(db, {"founder_name": (form.get("founder_name") or "Founder").strip()[:40],
                             "show_founder": form.get("show_founder") == "on"})
    elif sec == "targets":
        E.save_settings(db, {"targets": {k: _int(form.get(k), cfg["targets"][k], 0, 5000) for k in TARGET_KEYS}})
    elif sec == "points":
        E.save_settings(db, {"points": {k: _int(form.get(k), cfg["points"][k], 0, 1000) for k in POINT_KEYS}})
    elif sec == "goal":
        g = dict(cfg["goal"])
        g["pilots"] = _int(form.get("pilots"), g["pilots"], 1, 10000)
        for k in ("start", "end"):
            if _parse_day(form.get(k)):
                g[k] = form.get(k)
        prices = {k: _int(form.get(f"price_{k}"), cfg["prices"][k], 0, 1000000) for k in cfg["prices"]}
        slots = [s.strip() for s in (form.get("slots") or "").split(",") if len(s.strip()) in (4, 5) and ":" in s]
        days = [int(d) for d in form.getlist("demo_days") if d.isdigit() and 0 <= int(d) <= 6]
        E.save_settings(db, {"goal": g, "prices": prices, "slots": slots or cfg["slots"],
                             "demo_days": days or cfg["demo_days"],
                             "pay_link": (form.get("pay_link") or "").strip()[:200]})
    elif sec == "areas":
        for a in db.query(SalesArea):
            v = form.get(f"owner_{a.name}")
            if v is not None:
                a.owner = v or None
            if form.get(f"del_{a.name}") == "on":
                db.delete(a)
        new = (form.get("new_area") or "").strip()[:60]
        if new and not db.get(SalesArea, new):
            db.add(SalesArea(name=new, owner=form.get("new_owner") or None))
        if form.get("apply") == "on":
            for a in db.query(SalesArea):
                db.query(SalesLead).filter(SalesLead.area == a.name, SalesLead.stage.in_(("new", "ready"))).update(
                    {SalesLead.assigned_to: a.owner}, synchronize_session=False)
        db.commit()
    elif sec == "staff":
        from staff_access import StaffAccount
        off = [s.id for s in db.query(StaffAccount) if form.get(f"on_{s.id}") != "on"]
        E.save_settings(db, {"off_team": off})
    return _go("/admin/sales/team", "Saved.")


# ------------------------------------------------------------------ founder: import the sheet

@router.get("/import", response_class=HTMLResponse)
def import_page(request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    cfg = E.settings(db)
    sid = _int(request.query_params.get("s"), 0)
    s = db.get(SalesSearch, sid) if sid else None
    preview = None
    if s and s.category == "__import__":
        rows = s.results or []
        reps_in = sorted({r.get("rep") for r in rows if r.get("rep")})
        staff_names = {r["name"].lower(): r["key"] for r in E.reps(db, cfg, include_hidden=True)}
        guess = {}
        for n in reps_in:
            k = staff_names.get(n.lower())
            if not k and n.lower() == (cfg["founder_name"] or "").lower():
                k = "founder"
            guess[n] = k or ""
        stages = {}
        for r in rows:
            stages[r["stage"]] = stages.get(r["stage"], 0) + 1
        preview = {"s": s, "n": len(rows), "reps": reps_in, "guess": guess, "stages": stages,
                   "areas": len({r.get("area") for r in rows if r.get("area")})}
    return _render(request, db, "sales/import.html", "leads", cfg=cfg, preview=preview,
                   team=E.reps(db, cfg, include_hidden=True),
                   total=db.query(SalesLead).count())


@router.post("/import")
async def import_upload(request: Request, file: UploadFile = File(...), db: Session = Depends(get_db)):
    _founder_only(request)
    raw = await file.read()
    if len(raw) > 5_000_000:
        return _go("/admin/sales/import", "That file is too big (5 MB max).", err=True)
    try:
        rows = parse_csv(raw.decode("utf-8-sig", errors="replace"))
    except ValueError as e:
        return _go("/admin/sales/import", str(e), err=True)
    _, rep, _ = _me(request)
    s = SalesSearch(query=(file.filename or "import.csv")[:120], category="__import__", results=rows,
                    found=len(rows), by=rep, created_at=E.now())
    db.add(s)
    db.commit()
    return _go(f"/admin/sales/import?s={s.id}")


@router.post("/import/{sid}/confirm")
async def import_confirm(sid: int, request: Request, db: Session = Depends(get_db)):
    _founder_only(request)
    s = db.get(SalesSearch, sid)
    if s is None or s.category != "__import__" or s.added is not None:
        return _go("/admin/sales/import", "That import is done or gone. Upload the file again.", err=True)
    form = await request.form()
    mapping = {k[4:]: v for k, v in form.items() if k.startswith("rep_")}
    res = apply_import(db, s.results or [], mapping)
    s.added = res["added"]
    s.results = []
    db.commit()
    return _go("/admin/sales/leads",
               f"Imported {res['added']} leads ({res['skipped']} already here). {res['areas']} areas set up.")
