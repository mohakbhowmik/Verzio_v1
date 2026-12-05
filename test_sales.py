"""
test_sales.py: Admin -> Sales (sales/): import, the call queue, lifecycle rules, demos, points,
permissions and every page on desktop and phone. Throwaway database; safe to run anytime:

    python test_sales.py
"""
import html, os, tempfile
from datetime import date, datetime, timedelta
tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False); tmp.close()
from cryptography.fernet import Fernet
os.environ.update(
    SCHEDULER="off", DATABASE_URL=f"sqlite:///{tmp.name}", META_APP_SECRET="s", META_ACCESS_TOKEN="x", META_APP_ID="1",
    META_ES_CONFIG_ID="c", TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(), VERZIO_ENV="development",
    VERZIO_SECRET_KEY="test-only-secret-key-not-for-production-use", ADMIN_USERNAME="admin",
    ADMIN_PASSWORD="verzio-dev-admin", COOKIE_SECURE="false", PUBLIC_BASE_URL="https://verzio.codes")
os.environ.pop("GOOGLE_MAPS_API_KEY", None)
from fastapi.testclient import TestClient
import server
from database import SessionLocal
from staff_access import StaffAccount
from sales import engine as E
from sales import places
from sales.models import SalesArea, SalesCall, SalesDemo, SalesLead, SalesPoints

fails = 0
def check(label, ok, extra=""):
    global fails; fails += 0 if ok else 1
    print(("PASS " if ok else "FAIL ") + label + (f"  [{extra}]" if not ok and extra else ""))

HTML = {"Accept": "text/html"}
text = lambda r: html.unescape(r.text)

def login(c, username, password):
    c.cookies.clear()
    return c.post("/admin/login", data={"username": username, "password": password, "next": "/admin"},
                  headers=HTML, follow_redirects=False)

CSV = """Lead ID,Business Name,Category,Area,Phone,WhatsApp Link,Priority,Rating,Reviews,Address,Maps Link,Website,Assigned To,Owner Name,Source,Added On,Place ID,Not a Fit?,Calls Made,Last Call,Last Outcome,Next Follow-up,Demo Date,Demo Result,Status,Call Today?,_last call row,_last demo row
L-0001,Cafe Minas,Cafe,Kothrud,+91 98765 00001,,A,4.3,612,"Paud Rd, Kothrud",https://maps.google.com/?cid=1,,Mohak,,"cafes in Kothrud, Pune",28-Oct-26,P1,,0,,,,,,New,Yes,0,0
L-0002,Irani Cafe,Cafe,Kothrud,+91 98765 00002,,B,4.0,90,"NDA Rd",,,Mohak,,"cafes in Kothrud, Pune",28-Oct-26,P2,,0,,,,,,New,Yes,0,0
L-0003,Cafe PNQ,Cafe,Karve Nagar,+91 98765 00003,,A,4.6,300,"Karve Nagar",,,Mohak,,"cafes in Karve Nagar, Pune",28-Oct-26,P3,,1,05-Nov-26,Gatekeeper,05-Nov-26,,,Gatekeeper,Yes,3,0
L-0004,Glow Salon,Salon,Camp,+91 98765 00004,,A,4.8,200,"Camp",,,Om,,"Salons in Camp, Pune",28-Oct-26,P4,,0,,,,,,New,Yes,0,0
L-0005,Starbucks,Cafe,Camp,+91 98765 00005,,A,4.5,900,"Camp",,,Om,,"cafes in Camp, Pune",28-Oct-26,P5,Chain / franchise,0,,,,,,New,Yes,0,0
L-0006,No Phone Cafe,Cafe,Camp,,,C,3.9,10,"Camp",,,Om,,"cafes in Camp, Pune",28-Oct-26,P6,,0,,,,,,New,Yes,0,0
"""

with TestClient(server.app) as c:
    db = SessionLocal()
    r = login(c, "admin", "verzio-dev-admin")
    check("founder signs in", r.status_code == 303)
    c.post("/admin/staff", data={"name": "Om", "phone": "98000 00011", "password": "om-pass-12345"}, headers=HTML)
    c.post("/admin/staff", data={"name": "Varad", "phone": "98000 00012", "password": "varad-pass-123"}, headers=HTML)
    om = db.query(StaffAccount).filter_by(name="Om").one()
    varad = db.query(StaffAccount).filter_by(name="Varad").one()
    OM, VARAD = f"staff:{om.id}", f"staff:{varad.id}"

    # ---------------- Admin entry ----------------
    r = c.get("/admin", headers=HTML)
    check("Admin sidebar has the gold Sales button", 'class="vz-nav-item sales-btn"' in r.text and 'href="/admin/sales"' in r.text)
    check("Admin Overview has the 'Sales this week' card", "Sales this week" in r.text)
    for path in ("/admin/businesses", "/admin/staff", "/admin/pilots", "/admin/system"):
        rr = c.get(path, headers=HTML)
        check(f"Sales button is on {path} too (same sidebar)", rr.status_code == 200 and "sales-btn" in rr.text, rr.status_code)

    # ---------------- import the sheet ----------------
    r = c.get("/admin/sales/import", headers=HTML)
    check("Import page opens", r.status_code == 200 and "Download" in r.text)
    r = c.post("/admin/sales/import", files={"file": ("Leads.csv", CSV.encode(), "text/csv")}, headers=HTML,
               follow_redirects=False)
    check("upload goes to the preview", r.status_code == 303 and "/admin/sales/import?s=" in r.headers["location"])
    r = c.get(r.headers["location"], headers=HTML)
    check("preview lists the sheet's reps", '"Mohak" in the sheet' in text(r) and '"Om" in the sheet' in text(r))
    check("founder name 'Mohak' is matched to the founder", 'value="founder" selected' in r.text)
    check("Om is matched to Om's staff account", f'value="{OM}" selected' in r.text)
    sid = int(r.url.query.decode().split("s=")[1]) if hasattr(r.url.query, "decode") else int(str(r.url).split("s=")[1])
    r = c.post(f"/admin/sales/import/{sid}/confirm", data={"rep_Mohak": "founder", "rep_Om": OM}, headers=HTML,
               follow_redirects=False)
    check("import done", r.status_code == 303 and db.query(SalesLead).count() == 6, db.query(SalesLead).count())
    r = c.post(f"/admin/sales/import/{sid}/confirm", data={"rep_Mohak": "founder"}, headers=HTML, follow_redirects=False)
    check("same import can't run twice", db.query(SalesLead).count() == 6)
    r = c.post("/admin/sales/import", files={"file": ("Leads.csv", CSV.encode(), "text/csv")}, headers=HTML)
    sid2 = int(str(r.url).split("s=")[1])
    c.post(f"/admin/sales/import/{sid2}/confirm", data={"rep_Mohak": "founder", "rep_Om": OM}, headers=HTML)
    check("importing the file again skips duplicates", db.query(SalesLead).count() == 6)
    db.expire_all()
    minas = db.query(SalesLead).filter_by(name="Cafe Minas").one()
    pnq = db.query(SalesLead).filter_by(name="Cafe PNQ").one()
    sb = db.query(SalesLead).filter_by(name="Starbucks").one()
    glow = db.query(SalesLead).filter_by(name="Glow Salon").one()
    check("phone stored as digits with 91", minas.phone == "919876500001", minas.phone)
    check("Mohak's leads go to the founder", minas.assigned_to == "founder")
    check("Om's leads go to Om", glow.assigned_to == OM)
    check("'Not a fit' in the sheet = disqualified with the reason", sb.stage == "disqualified" and sb.last_reason == "Chain / franchise")
    check("Gatekeeper in the sheet = follow-up", pnq.stage == "followup" and pnq.last_outcome == "gatekeeper")
    check("areas created with their owners", db.get(SalesArea, "Kothrud").owner == "founder" and db.get(SalesArea, "Camp").owner == OM)

    # ---------------- founder pages, desktop ----------------
    for path, needle in [("/admin/sales", "PILOTS BY"), ("/admin/sales/overview", "Leaderboard"),
                         ("/admin/sales/leads", "Cafe Minas"), ("/admin/sales/leads?stage=disqualified", "Starbucks"),
                         (f"/admin/sales/leads/{minas.id}", "Comebacks left"), ("/admin/sales/rules", "The main road"),
                         ("/admin/sales/find", "isn't connected yet"), ("/admin/sales/team", "My sales account"),
                         ("/admin/sales/today", "Next call"), ("/admin/sales/demos", "Demo day"),
                         ("/admin/sales/me", "Badges"), ("/admin/sales/add", "Found a place yourself?")]:
        r = c.get(path, headers=HTML)
        check(f"founder opens {path}", r.status_code == 200 and needle in text(r), f"{r.status_code} {needle}")
        check(f"{path} uses the shared sidebar look", 'class="sidebar vz-side"' in r.text and "Back<span" in r.text)
    r = c.get("/admin/sales/leads?stage=new&area=Kothrud", headers=HTML)
    check("leads filter by stage and area", "Cafe Minas" in r.text and "Glow Salon" not in r.text)
    r = c.get("/admin/sales/leads?q=Irani", headers=HTML)
    check("leads search", "Irani Cafe" in r.text and "Cafe Minas" not in r.text)

    # ---------------- the founder's own queue ----------------
    q = E.queue(db, "founder")
    names = [i["lead"].name for i in q["items"]]
    check("follow-ups due come first, then new by priority", names[0] == "Cafe PNQ" and names[1] == "Cafe Minas", names)
    r = c.get("/admin/sales/badge")
    check("badge counts calls due", r.status_code == 200 and r.json()["n"] == 1, r.text)

    # ---------------- call outcomes ----------------
    r = c.get(f"/admin/sales/lead/{minas.id}/call", headers=HTML)
    check("call screen shows the number and 8 outcomes", "tel:+919876500001" in r.text and r.text.count('name="outcome"') == 8)
    r = c.post(f"/admin/sales/lead/{minas.id}/call", data={"outcome": "no_answer"}, headers=HTML, follow_redirects=False)
    db.expire_all()
    check("no answer: try 1, next call in 2 days, goes to the next call", minas.stage == "trying" and minas.tries == 1
          and minas.next_at.date() == E.today() + timedelta(days=2) and "/call" in r.headers["location"])
    check("a call earns 1 point", E.total_points(db, "founder") == 1)
    # 5 tries but within 14 days: keeps trying
    for _ in range(4):
        E.log_call(db, minas, "founder", "no_answer", E.settings(db))
    db.expire_all()
    check("5 no-answers inside 14 days: still trying", minas.stage == "trying" and minas.tries == 5)
    minas.round_started_at = E.now() - timedelta(days=15); db.commit()
    E.log_call(db, minas, "founder", "no_answer", E.settings(db))
    db.expire_all()
    check("past 5 tries over 14+ days: unreachable, rests 30 days", minas.stage == "unreachable"
          and minas.next_at.date() == E.today() + timedelta(days=30) and minas.tries == 0)
    minas.next_at = E.now() - timedelta(minutes=1); db.commit()
    E.wake(db)
    db.expire_all()
    check("rest over: ready again, comeback counted", minas.stage == "ready" and minas.comebacks == 1)
    q = E.queue(db, "founder")
    check("ready-again lead is on the list", any(i["lead"].id == minas.id and i["kind"] == "ready" for i in q["items"]))

    irani = db.query(SalesLead).filter_by(name="Irani Cafe").one()
    nd = (E.today() + timedelta(days=5)).isoformat()
    c.post(f"/admin/sales/lead/{irani.id}/call", data={"outcome": "call_later", "when": "pick", "date": nd,
                                                       "note": "Owner in after 4pm", "tags": ["Uses Petpooja"]}, headers=HTML)
    db.expire_all()
    check("owner says call later: follow-up on the picked date", irani.stage == "followup" and irani.next_at.date().isoformat() == nd)
    check("note and quick fact saved", "Owner in after 4pm" in (irani.notes or "") and "Uses Petpooja" in irani.tags)
    check("reached the owner: +1 call +3 reached", db.query(SalesPoints).filter_by(lead_id=irani.id).count() == 2)
    c.post(f"/admin/sales/lead/{irani.id}/call", data={"outcome": "not_interested", "note": "Busy season"}, headers=HTML)
    db.expire_all()
    check("not interested: cooling 90 days with the reason", irani.stage == "cooling" and irani.last_reason == "Busy season"
          and irani.next_at.date() == E.today() + timedelta(days=90))
    irani.next_at = E.now() - timedelta(days=1); irani.comebacks = 3; db.commit()
    E.wake(db); db.expire_all()
    check("after 3 comebacks it's archived, not called forever", irani.stage == "archived")

    noph = db.query(SalesLead).filter_by(name="No Phone Cafe").one()
    r = c.post(f"/admin/sales/lead/{pnq.id}/call", data={"outcome": "bogus"}, headers=HTML, follow_redirects=False)
    check("unknown outcome refused", r.status_code == 303 and "/call" in r.headers["location"])
    c.post(f"/admin/sales/lead/{pnq.id}/call", data={"outcome": "wrong_number"}, headers=HTML)
    db.expire_all()
    check("wrong number: disqualified for good", pnq.stage == "disqualified" and pnq.last_reason == "Wrong number")
    c.post(f"/admin/sales/leads/{pnq.id}", data={"action": "restore"}, headers=HTML)
    db.expire_all()
    check("founder can put a disqualified lead back", pnq.stage == "ready")

    # ---------------- book a demo ----------------
    r = c.post(f"/admin/sales/lead/{minas.id}/call", data={"outcome": "demo_booked"}, headers=HTML, follow_redirects=False)
    check("demo booked goes to the slot picker", r.headers["location"].endswith(f"/lead/{minas.id}/book"))
    r = c.get(f"/admin/sales/lead/{minas.id}/book", headers=HTML)
    check("book page shows Tue/Wed slots", r.status_code == 200 and r.text.count('name="slot"') == 8, r.status_code)
    day = E.demo_dates(E.settings(db), 4)[1]
    slot = datetime.combine(day, datetime.min.time()).replace(hour=16, minute=30)
    r = c.post(f"/admin/sales/lead/{minas.id}/book", data={"slot": slot.isoformat(), "price_told": "on"}, headers=HTML,
               follow_redirects=False)
    check("booking goes to the WhatsApp confirmation page", "/booked/" in r.headers.get("location", ""), r.headers.get("location"))
    r = c.get(r.headers["location"], headers=HTML)
    check("confirmation has a WhatsApp link with the time", "wa.me/919876500001" in r.text and "4%3A30%20PM" in r.text)
    db.expire_all()
    demo = db.query(SalesDemo).filter_by(lead_id=minas.id).one()
    check("lead is demo booked", minas.stage == "demo_booked" and demo.price_told)
    r = c.post(f"/admin/sales/lead/{glow.id}/book", data={"slot": slot.isoformat()}, headers=HTML, follow_redirects=False)
    r = c.get(r.headers["location"], headers=HTML)
    check("same slot can't be booked twice", "already taken" in text(r))
    sat = slot + timedelta(days=(5 - slot.weekday()) % 7 or 7)
    r = c.post(f"/admin/sales/lead/{glow.id}/book", data={"slot": sat.isoformat()}, headers=HTML, follow_redirects=False)
    check("only demo days can be booked", db.query(SalesDemo).filter_by(lead_id=glow.id).count() == 0)

    # ---------------- demo day ----------------
    r = c.get(f"/admin/sales/demos?day={day.isoformat()}", headers=HTML)
    check("demo day shows the demo with directions and On my way", "Cafe Minas" in r.text and "Directions" in r.text
          and "On my way" in r.text and "The demo in 5 steps" in r.text)
    r = c.post(f"/admin/sales/demo/{demo.id}", data={"result": "confirm"}, headers=HTML)
    db.expire_all()
    check("mark confirmed", demo.confirmed)
    before = E.total_points(db, "founder")
    r = c.post(f"/admin/sales/demo/{demo.id}", data={"result": "signed", "product": "loyalty", "setup_date":
                                                     (day + timedelta(days=1)).isoformat(), "setup_time": "11:30",
                                                     "payment_ref": "pay_ABC123", "avg_bill": "350"},
               headers=HTML, follow_redirects=False)
    db.expire_all()
    check("signed: pilot, ₹5,000, setup next day", minas.stage == "pilot" and demo.price == 5000 and demo.status == "signed"
          and demo.setup_at.hour == 11 and demo.payment_ref == "pay_ABC123")
    check("signed earns demo held + pilot points", E.total_points(db, "founder") - before == 65, E.total_points(db, "founder") - before)
    r = c.post(f"/admin/sales/demo/{demo.id}", data={"result": "thinking"}, headers=HTML, follow_redirects=False)
    check("a demo result can't be changed by accident", db.get(SalesDemo, demo.id).status == "signed")
    r = c.get(f"/admin/sales/demos?day={day.isoformat()}", headers=HTML)
    check("signed demo offers 'Add this business' filled in", "Add this business" in r.text and "sales_lead=" in r.text)
    add_url = html.unescape(r.text.split('href="/admin/new-business?')[1].split('"')[0])
    r = c.get("/admin/new-business?" + add_url, headers=HTML)
    check("Add a business opens filled in from the lead", 'value="Cafe Minas"' in r.text and 'name="sales_lead"' in r.text)
    goal = E.goal_progress(db, E.settings(db))
    check("the push counts the pilot", goal["done"] == 1 and goal["collected"] == 5000)
    r = c.get("/admin/sales", headers=HTML)
    check("overview shows 1 of 40", "1 of 40" in r.text)
    r = c.get("/admin", headers=HTML)
    check("Admin overview card shows the pilot", "1 of 40" in r.text)

    # no-show twice
    c.post(f"/admin/sales/leads/{glow.id}", data={"action": "reassign", "to": "founder"}, headers=HTML)
    db.expire_all()
    d1 = E.book_demo(db, glow, "founder", slot.replace(hour=11, minute=0), E.settings(db))
    E.demo_result(db, d1, "no_show", E.settings(db), "Mohak")
    db.expire_all()
    check("first no-show: rebook (follow-up now)", glow.stage == "followup" and glow.no_shows == 1)
    d2 = E.book_demo(db, glow, "founder", slot.replace(hour=11, minute=45), E.settings(db))
    E.demo_result(db, d2, "no_show", E.settings(db), "Mohak")
    db.expire_all()
    check("second no-show: rests 45 days", glow.stage == "cooling" and glow.next_at.date() == E.today() + timedelta(days=45))

    # ---------------- rep (technician) ----------------
    c.post(f"/admin/sales/leads/{glow.id}", data={"action": "restore"}, headers=HTML)
    c.post(f"/admin/sales/leads/{glow.id}", data={"action": "reassign", "to": OM}, headers=HTML)
    r = login(c, "98000 00011", "om-pass-12345")
    check("Om signs in", r.status_code == 303)
    r = c.get("/admin/my", headers=HTML)
    check("Om's admin sidebar has the Sales button", "sales-btn" in r.text)
    r = c.get("/admin/sales", headers=HTML, follow_redirects=False)
    check("rep's /admin/sales opens Today", r.status_code == 303 and r.headers["location"] == "/admin/sales/today")
    r = c.get("/admin/sales/today", headers=HTML)
    check("rep sees his own leads only", r.status_code == 200 and "Glow Salon" in r.text and "Cafe Minas" not in r.text)
    check("rep's sidebar: Today, Demo days, My week, Add a lead", all(x in r.text for x in ("Today", "Demo days", "My week", "Add a lead"))
          and "Find leads" not in r.text and "Back<span" in r.text)
    for path in ("/admin/sales/overview", "/admin/sales/leads", "/admin/sales/rules", "/admin/sales/find",
                 "/admin/sales/team", "/admin/sales/import", f"/admin/sales/leads/{glow.id}"):
        rr = c.get(path, headers=HTML, follow_redirects=False)
        check(f"rep blocked from {path}", rr.status_code == 403, rr.status_code)
    rr = c.get(f"/admin/sales/lead/{minas.id}/call", headers=HTML)
    check("rep can't open someone else's lead", rr.status_code == 404, rr.status_code)
    rr = c.post(f"/admin/sales/demo/{demo.id}", data={"result": "confirm"}, headers=HTML)
    check("rep can't touch someone else's demo", rr.status_code == 404, rr.status_code)
    for i in range(40):
        E.log_call(db, noph, OM, "busy", E.settings(db))
    check("hitting 40 calls gives the daily bonus once", db.query(SalesPoints).filter_by(rep=OM, kind="daily").count() == 1)
    check("streak starts at 1 once the day is done", E.streak(db, OM, E.settings(db)) == 1)
    check("there are 30+ badges in 5 groups", len(E.BADGES) >= 30 and len(E.BADGE_GROUPS) == 5)
    got = {b["key"] for b in E.sync_badges(db, OM, E.settings(db))}
    check("earning badges: first dial, full day and warmed up get saved", {"first_call", "full_day"} <= got, got)
    check("a badge is only 'new' once", E.sync_badges(db, OM, E.settings(db)) == [])
    for i in range(60):
        E.log_call(db, noph, OM, "busy", E.settings(db))
    r = c.post(f"/admin/sales/lead/{glow.id}/call", data={"outcome": "busy"}, headers=HTML, follow_redirects=True)
    check("the next screen shows the 'New badge' card", "New badge" in r.text and "Warmed up" in r.text, r.status_code)
    bb = {x["key"]: x for x in E.badges(db, OM, E.settings(db))}
    check("locked badges show progress", bb["calls_500"]["value"] == 101 and bb["calls_500"]["goal"] == 500
          and not bb["calls_500"]["have"])
    r = c.get("/admin/sales/me", headers=HTML)
    check("My week groups badges and shows the closest next one", "Closest next" in r.text and "Consistency" in r.text
          and "101/500" in r.text)
    check("My week shows level, badges, leaderboard", r.status_code == 200 and "Full day" in r.text and "(you)" in r.text)
    b = {x["key"]: x["have"] for x in E.badges(db, OM, E.settings(db))}
    check("badges: first dial and full day earned", b["first_call"] and b["full_day"] and not b["first_pilot"])
    r = c.post("/admin/sales/add", data={"name": "Bean There", "phone": "98765 00099", "area": "Camp"}, headers=HTML,
               follow_redirects=False)
    db.expire_all()
    new = db.query(SalesLead).filter_by(name="Bean There").one()
    check("rep adds a lead by hand: it's his", new.assigned_to == OM and new.source == "By hand")
    r = c.post("/admin/sales/add", data={"name": "Bean Again", "phone": "+91 98765-00099"}, headers=HTML)
    check("same number twice refused", "already a lead" in text(r))

    # ---------------- phone layout ----------------
    css = open("static/css/sales.css").read()
    check("phone CSS: sidebar top bar + Back button + stacked grids", "@media (max-width: 991.98px)" in css
          and ".vz-side .s-back { position: absolute" in css and ".s-pcards { display: flex" in css)
    check("rep screens are one narrow column", "max-width: 600px" in css)
    check("Overview: space between the green band and the numbers", ".s-heroband { margin-bottom: 18px" in css)
    side = open("static/css/admin-sidebar.css").read()
    check("phone top bar: Log out on the logo row, pills fade at the edges",
          ".vz-side-logout { position: absolute" in side and "mask-image" in side)

    # ---------------- Google Maps check logic ----------------
    rows = places.check(db, [
        {"place_id": "P1", "name": "Cafe Minas", "phone": "919876500001"},
        {"place_id": "X1", "name": "Starbucks Coffee", "phone": "919000000001"},
        {"place_id": "X2", "name": "Tiny Cafe", "phone": ""},
        {"place_id": "X3", "name": "Fresh Cafe", "phone": "919000000003", "rating": 4.5, "reviews": 150},
        {"place_id": "P5", "name": "Starbucks", "phone": "919876500005"},
    ])
    tags = [r["tag"] for r in rows]
    check("Find leads tags: duplicate, chain, no phone, new, disqualified before", tags == ["dup", "chain", "nophone", "new", "dq"], tags)
    check("priority from rating and reviews", rows[3]["priority"] == "A")
    db.close()

print("\nALL SALES TESTS PASSED" if not fails else f"\n{fails} FAILED")
raise SystemExit(1 if fails else 0)
