"""
test_admin_pages.py: the redesigned founder admin (Dec 2026): Overview, Businesses,
Pilots, Subscriptions, Messages, System, nightly backups, custom pilot price,
the owner's pilot progress on Results, and Loyalty as one plan.
Throwaway database; safe to run anytime:

    python test_admin_pages.py
"""
import asyncio, html, os, tempfile
from datetime import date, datetime, timedelta
tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False); tmp.close()
bdir = tempfile.mkdtemp()
from cryptography.fernet import Fernet
os.environ.update(
    SCHEDULER="off", DATABASE_URL=f"sqlite:///{tmp.name}", META_APP_SECRET="s", META_ACCESS_TOKEN="x", META_APP_ID="1",
    META_ES_CONFIG_ID="c", TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(), VERZIO_ENV="development",
    VERZIO_SECRET_KEY="test-only-secret-key-not-for-production-use", ADMIN_USERNAME="admin",
    ADMIN_PASSWORD="verzio-dev-admin", COOKIE_SECURE="false", PUBLIC_BASE_URL="https://verzio.codes",
    BACKUP_DIR=bdir, BACKUP_KEEP="3", AZURE_CREDIT_ENDS="2027-09-25")
os.environ.pop("LOYALTY_PLUS", None)
from fastapi.testclient import TestClient
import server
import admin_data as A
import backups
from database import SessionLocal, Business, Owner, ActivityEvent, PaymentRecord
from owner.owner_auth import hash_password, SESSION_COOKIE_NAME
from staff_access import BusinessPlan
from loyalty import engine as L
from loyalty.models import LoyaltySettings, LoyaltyMember, LoyaltyEntry
from customer_inbox import CustomerMessage

fails = 0
def check(label, ok, extra=""):
    global fails; fails += 0 if ok else 1
    print(("PASS " if ok else "FAIL ") + label + (f"  [{extra}]" if not ok and extra else ""))

HTML = {"Accept": "text/html"}
ADMIN = ("admin", "verzio-dev-admin")
ALL = {d: ["08:00", "23:00"] for d in ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]}
text = lambda r: html.unescape(r.text)

def login(c, username, password):
    c.cookies.clear()
    return c.post("/admin/login", data={"username": username, "password": password, "next": "/admin"},
                  headers=HTML, follow_redirects=False)

with TestClient(server.app) as c:
    db = SessionLocal()

    # ---------------- Loyalty is one plan ----------------
    class S: whatsapp_number = "917066674848"
    check("LOYALTY_PLUS unset: every business gets the full Loyalty plan", L.plus_on(S()))
    os.environ["LOYALTY_PLUS"] = "918262858396"
    check("LOYALTY_PLUS set to a number: still works as a rollout switch", not L.plus_on(S()))
    os.environ.pop("LOYALTY_PLUS")

    # ---------------- founder adds a pilot at a custom price ----------------
    login(c, "admin", "verzio-dev-admin")
    r = c.get("/admin/new-business", headers=HTML)
    check("founder sees 'Change price' on Add a business", "Change price" in r.text and "founder only" in r.text)
    NEW = dict(name="Cafe B", kind="cafe", owner_name="Neha", owner_phone="98000 22222", owner_email="",
               product="loyalty", plan="pilot", avg_bill="380", start_date=(date.today() - timedelta(days=60)).isoformat(),
               open="08:00", close="23:00")
    r = c.post("/admin/new-business", data=NEW | {"custom_price": "abc"}, headers=HTML)
    check("bad custom price refused", r.status_code == 400 and "agreed price" in text(r))
    r = c.post("/admin/new-business", data=NEW | {"custom_price": "7,000"}, headers=HTML, follow_redirects=False)
    cafe_b = db.query(Business).filter_by(name="Cafe B").one()
    plan_b = db.get(BusinessPlan, cafe_b.id)
    check("custom pilot price saved (₹7,000)", r.status_code == 303 and plan_b.price == 7000 and plan_b.kind == "pilot")
    check("custom price flagged against the ₹5,000 list price", A.is_custom_price(plan_b) and A.list_price(plan_b) == 5000)

    r = c.post("/admin/new-business", data=NEW | {"name": "Cafe Monthly", "owner_phone": "98000 33333", "plan": "monthly",
                                                   "custom_price": ""}, headers=HTML, follow_redirects=False)
    monthly = db.query(Business).filter_by(name="Cafe Monthly").one()
    check("monthly business at list price; Results compares against ₹1,299",
          db.get(BusinessPlan, monthly.id).price == 1299 and L.get_settings(db, monthly.id).monthly_amount == 1299)
    c.post("/admin/new-business", data=NEW | {"name": "Cafe Yearly", "owner_phone": "98000 44444", "plan": "yearly",
                                              "custom_price": "12000"}, headers=HTML, follow_redirects=False)
    yearly = db.query(Business).filter_by(name="Cafe Yearly").one()
    check("yearly ₹12,000 counts ₹1,000 a month", L.get_settings(db, yearly.id).monthly_amount == 1000
          and A.monthly_value(db.get(BusinessPlan, yearly.id)) == 1000)
    check("MRR = monthly + yearly ÷ 12, pilots not counted", A.mrr(db) == 1299 + 1000, A.mrr(db))

    # ---------------- technician can't set a custom price ----------------
    c.post("/admin/staff", data={"name": "Rahul", "phone": "98000 00009", "password": "rahul-pass-123"}, headers=HTML)
    login(c, "98000 00009", "rahul-pass-123")
    r = c.get("/admin/new-business", headers=HTML)
    check("technician doesn't see 'Change price'", r.status_code == 200 and "Change price" not in r.text)
    c.post("/admin/new-business", data=NEW | {"name": "Cafe T", "owner_phone": "98000 55555", "custom_price": "1"},
           headers=HTML, follow_redirects=False)
    cafe_t = db.query(Business).filter_by(name="Cafe T").one()
    check("technician's custom price ignored: list price used", db.get(BusinessPlan, cafe_t.id).price == 5000)
    for path in ("/admin/pilots", "/admin/subscriptions", "/admin/system", "/admin/system/backup-latest"):
        r = c.get(path, headers=HTML, follow_redirects=False)
        check(f"technician blocked from {path}", r.status_code in (403, 303), r.status_code)
    r = c.post(f"/admin/pilots/{cafe_b.id}", data={"price": "1"}, headers=HTML, follow_redirects=False)
    db.expire_all()
    check("technician can't change a pilot price", r.status_code in (403, 303) and db.get(BusinessPlan, cafe_b.id).price == 7000)

    # ---------------- pilot progress ----------------
    login(c, "admin", "verzio-dev-admin")
    m = LoyaltyMember(business_id=cafe_b.id, phone="919811111111", wallet_token="w1", visits=6, new_when_joined=True)
    db.add(m); db.commit()
    base_t = datetime.utcnow() - timedelta(days=50)
    for i in range(6):                     # first visit + 5 repeats by a new customer = 5 × ₹380 = ₹1,900
        db.add(LoyaltyEntry(business_id=cafe_b.id, member_id=m.id, delta=10, kind="visit", balance_after=10 * (i + 1),
                            created_at=base_t + timedelta(days=i * 5)))
    db.commit()
    p = A.pilot_progress(db, cafe_b, db.get(BusinessPlan, cafe_b.id))
    check("pilot earned back = repeats × locked bill (₹1,900 of ₹7,000)", p["earned"] == 1900 and p["price"] == 7000, p)
    check("pilot day 61 of 90 and behind pace = refund risk", p["day"] == 61 and p["state"] == "risk", (p["day"], p["state"]))
    r = c.get("/admin/pilots", headers=HTML)
    t = text(r)
    check("Pilots page lists Cafe B with its own price", r.status_code == 200 and "Cafe B" in t and "₹1,900" in t
          and "₹7,000" in t and "Custom price" in t and "Refund risk" in t)
    check("Pilots page: fees on the line and at-risk total (Cafe B ₹7,000 + Cafe T ₹5,000, both behind)",
          "₹12,000" in t and "₹12,000 at refund risk" in t)

    r = c.post(f"/admin/pilots/{cafe_b.id}", data={"price": "6000", "avg_bill": "500", "start_date": plan_b.start_date},
               headers=HTML, follow_redirects=False)
    db.expire_all()
    pb = db.get(BusinessPlan, cafe_b.id)
    check("founder changes pilot price and bill", r.status_code == 303 and pb.price == 6000 and pb.avg_bill == 500)
    check("the change is logged", db.query(ActivityEvent).filter_by(event_type="pilot_changed").count() == 1)
    r = c.post(f"/admin/pilots/{cafe_b.id}", data={"avg_bill": "5"}, headers=HTML, follow_redirects=False)
    check("silly average bill refused", "err=" in r.headers["location"])

    # owner Results shows the pilot, not a monthly price
    owner = db.query(Owner).filter_by(business_id=cafe_b.id).one()
    oc = TestClient(server.app)
    from owner.owner_auth import create_session_token
    oc.cookies.set(SESSION_COOKIE_NAME, create_session_token(owner.id, password_hash=owner.password_hash)[0])
    os.environ["VERZIO_PREVIEW"] = "all"
    r = oc.get("/owner/loyalty/results", headers=HTML)
    t = text(r)
    check("owner Results: pilot progress against its own price", r.status_code == 200 and "Your pilot" in t
          and "₹2,500 of ₹6,000 brought back" in t, r.status_code)
    check("owner Results on a pilot doesn't say 'costs ₹… a month'", "a month." not in t)
    L.get_settings(db, monthly.id).avg_bill = 400; db.commit()     # so Results shows rupees
    oc2 = TestClient(server.app)
    o2 = db.query(Owner).filter_by(business_id=monthly.id).one()
    oc2.cookies.set(SESSION_COOKIE_NAME, create_session_token(o2.id, password_hash=o2.password_hash)[0])
    t = text(oc2.get("/owner/loyalty/results", headers=HTML))
    check("owner Results on monthly: compares against ₹1,299", "Your pilot" not in t and "₹1,299 a month" in t)
    os.environ["VERZIO_PREVIEW"] = ""

    # ---------------- Overview ----------------
    r = c.get("/admin", headers=HTML)
    t = text(r)
    check("Overview: needs-you lists the pilot behind on its guarantee", r.status_code == 200 and "Needs you" in t
          and "Cafe B is behind on its guarantee" in t)
    check("Overview: monthly recurring ₹2,299", "₹2,299" in t)
    check("Overview: team activity shows who added what", "Rahul added Cafe T" in t)
    check("Overview: logo, no 'V' placeholder", "img/verzio-mark.svg" in r.text and '<div class="mark">V</div>' not in r.text)

    # ---------------- Businesses ----------------
    r = c.get("/admin/businesses", headers=HTML)
    t = text(r)
    check("Businesses: cards + table, filters", r.status_code == 200 and 'id="cards"' in r.text and 'id="bizTable"' in r.text
          and "Needs attention" in t and "On pilot" in t and "Paying" in t)
    check("Businesses: pilot card shows its own price", "Pilot · ₹2,500 of ₹6,000" in t)
    check("Businesses: not-connected WhatsApp flagged", "WhatsApp not connected yet" in t)
    check("Businesses: no 'Plus' anywhere", "Plus" not in t)

    # ---------------- Subscriptions: convert + payment ----------------
    db.get(BusinessPlan, cafe_b.id).start_date = (date.today() - timedelta(days=80)).isoformat()
    db.get(BusinessPlan, cafe_b.id).end_date = (date.today() + timedelta(days=10)).isoformat()
    db.commit()
    r = c.get("/admin/subscriptions", headers=HTML)
    t = text(r)
    check("Subscriptions: MRR, paying list, pilot ending offered for conversion",
          r.status_code == 200 and "Keeping it" in t and "Cafe Monthly" in t and "Pilots ending" in t and "Cafe B" in t)
    r = c.post(f"/admin/subscriptions/{cafe_b.id}/convert", data={"kind": "monthly", "price": ""}, headers=HTML,
               follow_redirects=False)
    db.expire_all()
    pb = db.get(BusinessPlan, cafe_b.id)
    check("pilot converted to monthly at list ₹1,299", r.status_code == 303 and pb.kind == "monthly" and pb.price == 1299
          and pb.end_date is None and L.get_settings(db, cafe_b.id).monthly_amount == 1299)
    before = L.get_settings(db, cafe_b.id).paid_until
    r = c.post(f"/admin/subscriptions/{cafe_b.id}/payment", data={"amount": "1,299", "paid_on": date.today().isoformat(),
                                                                  "paid_until": "", "note": "UPI 123"},
               headers=HTML, follow_redirects=False)
    db.expire_all()
    new_until = date.fromisoformat(L.get_settings(db, cafe_b.id).paid_until)
    check("payment recorded and paid-until moved 30 days on", r.status_code == 303
          and db.query(PaymentRecord).filter_by(business_id=cafe_b.id).count() == 1
          and new_until == max(date.fromisoformat(before), date.today()) + timedelta(days=30), (before, new_until))
    r = c.post(f"/admin/subscriptions/{cafe_b.id}/payment", data={"amount": "-5"}, headers=HTML, follow_redirects=False)
    check("negative payment refused", "err=" in r.headers["location"])
    check("MRR now includes the converted pilot", A.mrr(db) == 1299 * 2 + 1000, A.mrr(db))

    # ---------------- plan for a business added before plans existed ----------------
    old = Business(name="Old Client", whatsapp_business_phone_number_id="PN_OLD", manager_phone_number="919800077777",
                   timezone="Asia/Kolkata", operational_hours=ALL, holidays=[], is_active=True, accepting_bookings=True)
    db.add(old); db.commit()
    t = text(c.get(f"/admin/businesses/{old.id}/edit", headers=HTML))
    check("business page: no plan yet, 'Set the plan' offered", "No plan" in t and "Set the plan" in t and "Owner login" in t)
    r = c.post(f"/admin/plan/{old.id}", data={"kind": "monthly", "products": "loyalty", "price": "999", "start_date": "",
                                              "avg_bill": ""}, headers=HTML, follow_redirects=False)
    db.expire_all()
    check("founder sets the plan: monthly ₹999", r.status_code == 303 and db.get(BusinessPlan, old.id).price == 999
          and db.get(BusinessPlan, old.id).kind == "monthly")
    t = text(c.get(r.headers["location"], headers=HTML))
    check("business page shows the plan and 'Plan saved.'", "Plan saved." in t and "₹999" in t and "(list ₹1,299)" in t)
    mrr_before = A.mrr(db)
    r = c.post(f"/admin/plan/{old.id}", data={"kind": "nope", "products": "loyalty"}, headers=HTML, follow_redirects=False)
    check("bad plan refused", "error=" in r.headers["location"] and A.mrr(db) == mrr_before)

    # ---------------- Subscriptions: "Every business" rows ----------------
    t = text(c.get("/admin/subscriptions", headers=HTML))
    check("Subscriptions lists every business with an editable plan row", "Every business" in t and "Old Client" in t
          and "Cafe T" in t and "Verzio Book plans" not in t)
    r = c.post(f"/admin/subscriptions/{old.id}/set", data={"kind": "yearly", "products": "loyalty", "price": "",
                                                          "paid_until": "2027-12-31"}, headers=HTML, follow_redirects=False)
    db.expire_all()
    po = db.get(BusinessPlan, old.id)
    check("row save: yearly at list ₹12,999, paid-until moved", r.status_code == 303 and po.kind == "yearly"
          and po.price == 12999)
    from database import Subscription as _Sub
    sub = db.query(_Sub).filter_by(business_id=old.id).first()
    check("Book business gets paid-until and Pro limit", sub is not None and sub.next_billing_date == "2027-12-31"
          and sub.plan == "Pro" and sub.status == "active", (sub.plan, sub.next_billing_date) if sub else None)
    r = c.post(f"/admin/subscriptions/{old.id}/set", data={"kind": "suspended", "products": "loyalty"}, headers=HTML,
               follow_redirects=False)
    db.expire_all()
    sub = db.query(_Sub).filter_by(business_id=old.id).first()
    check("Suspended stops the business", sub.status == "suspended" and "Suspended" in text(c.get("/admin/subscriptions", headers=HTML)))
    from plans import plan_for
    check("...Book sees it as suspended", plan_for(db.get(Business, old.id), db).key == "suspended")
    c.post(f"/admin/subscriptions/{old.id}/set", data={"kind": "monthly", "products": "book", "price": "1499",
                                                      "paid_until": "2027-01-31", "book_tier": "Basic"}, headers=HTML)
    db.expire_all()
    sub = db.query(_Sub).filter_by(business_id=old.id).first()
    check("picking a plan again un-suspends; Basic limit kept", sub.status == "active" and sub.plan == "Basic"
          and plan_for(db.get(Business, old.id), db).key == "basic")
    r = c.post(f"/admin/subscriptions/{old.id}/set", data={"kind": "gold", "products": "loyalty"}, headers=HTML,
               follow_redirects=False)
    check("unknown plan refused", "err=" in r.headers["location"])

    # ---------------- AutoPay ----------------
    c.post(f"/admin/subscriptions/{monthly.id}/pay-method", data={"pay_method": "autopay"}, headers=HTML)
    db.expire_all()
    check("mark a business as AutoPay", db.get(BusinessPlan, monthly.id).pay_method == "autopay")
    t = text(c.get("/admin/subscriptions", headers=HTML))
    check("Subscriptions: AutoPay badge and ₹ on AutoPay", "↻ AutoPay" in t and "ON AUTOPAY" in t and "₹1,299" in t)
    check("Overview: MRR says how much is on AutoPay", "₹1,299 on AutoPay" in text(c.get("/admin", headers=HTML)))
    c.post(f"/admin/subscriptions/{monthly.id}/pay-method", data={"pay_method": "nonsense"}, headers=HTML)
    db.expire_all()
    check("unknown pay method clears it", db.get(BusinessPlan, monthly.id).pay_method is None)
    c.post(f"/admin/subscriptions/{monthly.id}/pay-method", data={"pay_method": "autopay"}, headers=HTML)

    # ---------------- Messages ----------------
    db.add(CustomerMessage(business_id=cafe_b.id, phone="919811111111", customer_name="Riya", body="Open on Christmas?",
                           forwarded=True))
    db.add(CustomerMessage(business_id=monthly.id, phone="919822222222", customer_name="Aman", body="Parking?",
                           forwarded=False))
    db.commit()
    r = c.get("/admin/messages", headers=HTML)
    t = text(r)
    check("Messages: business picker (type to search), counts", r.status_code == 200 and 'list="bizList"' in r.text
          and "Messages today" in t and "Open on Christmas?" in t and "Parking?" in t)
    t = text(c.get(f"/admin/messages?business={cafe_b.id}", headers=HTML))
    check("Messages: one business", "Open on Christmas?" in t and "Parking?" not in t and "Cafe B" in t)

    # ---------------- Products: one Loyalty switch ----------------
    t = text(c.get("/admin/products", headers=HTML))
    check("Products: no Loyalty Plus switch", "Plus" not in t)

    # ---------------- System + backups ----------------
    r = c.get("/admin/system", headers=HTML)
    t = text(r)
    check("System: no backups yet is said plainly", r.status_code == 200 and "None yet" in t and "Today's Appointments" not in t)
    check("System: Azure credit date from .env", "25 Sep 2027" in t)
    for i in range(5):
        backups.make_backup(datetime.utcnow() - timedelta(days=4 - i))
    files = backups.list_backups()
    check("backups: only BACKUP_KEEP (3) newest kept", len(files) == 3 and files[0].name.endswith(
        (datetime.utcnow() + backups.IST).date().isoformat() + ".db"), [f.name for f in files])
    import sqlite3
    con = sqlite3.connect(str(files[0]))
    n = con.execute("select count(*) from businesses").fetchone()[0]; con.close()
    check("backup is a readable copy of the database", n == db.query(Business).count())
    r = c.get("/admin/system", headers=HTML)
    check("System shows the last backup and how many are kept", "3 kept" in text(r) and "Latest nightly backup" in text(r))
    r = c.get("/admin/system/backup-latest")
    check("latest backup downloads", r.status_code == 200 and r.content[:15] == b"SQLite format 3")
    out = asyncio.run(backups.run(db))
    check("scheduler job: nothing more to do once today's backup exists, or before 3 am",
          out in ("done today", "not yet"), out)

    db.close()

print()
print("ALL PASSED" if not fails else f"{fails} FAILED")
