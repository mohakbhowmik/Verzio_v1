"""
test_staff.py: staff accounts, the technician role and the new "Add a business" flow.
Throwaway database; safe to run anytime:

    python test_staff.py
"""
import html, os, re, tempfile
tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False); tmp.close()
from cryptography.fernet import Fernet
os.environ.update(
    SCHEDULER="off", DATABASE_URL=f"sqlite:///{tmp.name}", META_APP_SECRET="s", META_ACCESS_TOKEN="x", META_APP_ID="1",
    META_ES_CONFIG_ID="c", TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(), VERZIO_ENV="development",
    VERZIO_SECRET_KEY="test-only-secret-key-not-for-production-use", ADMIN_USERNAME="admin",
    ADMIN_PASSWORD="verzio-dev-admin", COOKIE_SECURE="false", PUBLIC_BASE_URL="https://verzio.codes")
from fastapi.testclient import TestClient
import server
from database import SessionLocal, Business, Owner, ActivityEvent
from owner.owner_auth import hash_password, SESSION_COOKIE_NAME
from staff_access import STAFF_COOKIE, StaffAccount, StaffBusiness, SetupChecklist, BusinessPlan
from admin_auth import ADMIN_COOKIE
from loyalty.models import LoyaltySettings, LoyaltyReward

fails = 0
def check(label, ok, extra=""):
    global fails; fails += 0 if ok else 1
    print(("PASS " if ok else "FAIL ") + label + (f"  [{extra}]" if not ok and extra else ""))

HTML = {"Accept": "text/html"}
ALL = {d: ["09:00", "18:00"] for d in ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]}

def login(c, username, password):
    c.cookies.clear()
    return c.post("/admin/login", data={"username": username, "password": password, "next": "/admin"},
                  headers=HTML, follow_redirects=False)

NEW = dict(name="Bean There Cafe", kind="cafe", owner_name="Priya Shah", owner_phone="98000 11111", owner_email="",
           product="loyalty", plan="pilot", avg_bill="450", start_date="2026-12-07", open="08:00", close="23:00")

with TestClient(server.app) as c:
    db = SessionLocal()
    glow = Business(name="Glow Salon", whatsapp_business_phone_number_id="PN1", manager_phone_number="919800000001",
                    timezone="Asia/Kolkata", operational_hours=ALL, holidays=[], is_active=True, accepting_bookings=True)
    db.add(glow); db.commit()
    db.add(Owner(business_id=glow.id, full_name="Asha", email="o@glow.test", phone_number="919800000001",
                 password_hash=hash_password("ownerpass123"), is_active=True)); db.commit()

    # ---------------- founder: staff page ----------------
    r = login(c, "admin", "verzio-dev-admin")
    check("founder signs in", r.status_code == 303 and r.cookies.get(ADMIN_COOKIE))
    r = c.get("/admin/staff", headers=HTML)
    check("founder opens Staff", r.status_code == 200 and "Add a technician" in r.text)
    r = c.post("/admin/staff", data={"name": "Rahul", "phone": "98000 00009", "password": "short"}, headers=HTML)
    check("short staff password refused", r.status_code == 400 and "at least 10" in r.text)
    r = c.post("/admin/staff", data={"name": "Rahul", "phone": "123", "password": "rahul-pass-123"}, headers=HTML)
    check("bad staff number refused", r.status_code == 400 and "mobile number" in r.text)
    r = c.post("/admin/staff", data={"name": "Rahul", "phone": "98000 00009", "password": "rahul-pass-123"},
               headers=HTML, follow_redirects=False)
    check("technician added", r.status_code == 303 and db.query(StaffAccount).filter_by(phone="919800000009").count() == 1)
    r = c.post("/admin/staff", data={"name": "Rahul 2", "phone": "+91 98000-00009", "password": "rahul-pass-123"}, headers=HTML)
    check("same number twice refused", r.status_code == 400 and "already logs in" in r.text)
    c.post("/admin/staff", data={"name": "Meera", "phone": "98000 00008", "password": "meera-pass-123"}, headers=HTML)
    r = c.get("/admin/new-business", headers=HTML)
    check("founder opens the new Add a business page", r.status_code == 200 and "Who is this business?" in r.text)
    r = c.get("/admin/businesses", headers=HTML)
    check("Businesses list links to the new flow", r.status_code == 200 and "/admin/new-business" in r.text)

    # ---------------- technician: sign-in ----------------
    r = login(c, "98000 00009", "wrong-password")
    check("technician wrong password refused", r.status_code == 401)
    r = login(c, "+91 98000 00009", "rahul-pass-123")
    rahul_cookie = r.cookies.get(STAFF_COOKIE)
    check("technician signs in with phone number", r.status_code == 303 and r.headers["location"] == "/admin/my"
          and rahul_cookie and not r.cookies.get(ADMIN_COOKIE))
    r = c.get("/admin", headers=HTML, follow_redirects=False)
    check("technician's /admin goes to My businesses", r.status_code == 303 and r.headers["location"] == "/admin/my")
    r = c.get("/admin/my", headers=HTML)
    check("My businesses empty at first, no revenue", r.status_code == 200 and "Nothing here yet" in r.text
          and "Glow Salon" not in r.text and "Subscriptions" not in r.text)

    blocked = [("get", "/admin/subscriptions"), ("get", "/admin/businesses"), ("get", "/admin/products"),
               ("get", "/admin/system"), ("get", "/admin/staff"), ("get", f"/admin/whatsapp/{glow.id}"),
               ("get", "/admin/loyalty"), ("get", "/admin/messages"), ("get", "/admin/appointments"),
               ("get", "/admin/password"), ("get", "/admin/businesses/new"),
               ("post", f"/admin/businesses/{glow.id}/impersonate"), ("post", f"/admin/businesses/{glow.id}/delete"),
               ("post", f"/admin/businesses/{glow.id}/reset-password"), ("post", "/admin/staff")]
    for method, path in blocked:
        r = getattr(c, method)(path, headers=HTML, follow_redirects=False)
        check(f"technician blocked: {method.upper()} {path}", r.status_code == 403 and "isn't part of your account" in html.unescape(r.text),
              r.status_code)
    r = c.get("/admin/subscriptions", follow_redirects=False)
    check("technician blocked from scripts too (no HTML)", r.status_code == 403)
    check("Glow Salon still exists after blocked delete", db.get(Business, glow.id) is not None)

    # ---------------- technician: add a business ----------------
    r = c.post("/admin/new-business", data=NEW | {"avg_bill": ""}, headers=HTML)
    check("pilot without average bill refused", r.status_code == 400 and "average bill" in r.text)
    r = c.post("/admin/new-business", data=NEW | {"owner_phone": "98000 00001"}, headers=HTML)
    check("owner number already used needs an email", r.status_code == 400 and "Add the owner's email" in html.unescape(r.text))
    r = c.post("/admin/new-business", data=NEW | {"owner_email": "o@glow.test"}, headers=HTML)
    check("owner email already used refused", r.status_code == 400 and "already logs in" in r.text)
    r = c.post("/admin/new-business", data=NEW | {"open": "22:00", "close": "08:00"}, headers=HTML)
    check("closing before opening refused", r.status_code == 400 and "Closing time" in r.text)
    r = c.post("/admin/new-business", data=NEW | {"closed_tue": "on"}, headers=HTML, follow_redirects=False)
    check("technician adds Bean There Cafe", r.status_code == 303 and re.match(r"^/admin/new-business/\d+$", r.headers["location"]),
          r.status_code)
    bean_id = int(r.headers["location"].rsplit("/", 1)[1])
    db.expire_all()
    bean = db.get(Business, bean_id)
    owner = db.query(Owner).filter_by(business_id=bean_id).first()
    loy = db.get(LoyaltySettings, bean_id)
    plan = db.get(BusinessPlan, bean_id)
    check("time zone is India", bean.timezone == "Asia/Kolkata")
    check("hours saved, Tuesday closed", bean.operational_hours.get("mon") == ["08:00", "23:00"] and "tue" not in bean.operational_hours)
    check("owner logs in by phone (unique number)", owner.phone_number == "919800011111" and owner.full_name == "Priya Shah")
    check("loyalty-only switched on with average bill", loy and loy.enabled and loy.mode == "only" and loy.avg_bill == 450
          and loy.welcome_bonus == 10)
    check("first reward created at 40 points", db.query(LoyaltyReward).filter_by(business_id=bean_id, points=40, name="Free coffee").count() == 1)
    check("pilot recorded: ₹5,000, 90 days", plan.kind == "pilot" and plan.price == 5000 and plan.start_date == "2026-12-07"
          and plan.end_date == "2027-03-07" and plan.avg_bill == 450 and plan.created_by == "Rahul")
    rahul = db.query(StaffAccount).filter_by(name="Rahul").first()
    check("business belongs to Rahul", db.get(StaffBusiness, bean_id).staff_id == rahul.id)

    r = c.get(f"/admin/new-business/{bean_id}", headers=HTML)
    check("step 4 page opens", r.status_code == 200 and "Connect Bean There Cafe" in r.text and "average bill ₹450" in r.text)
    r = c.post(f"/admin/new-business/{bean_id}/connect-link", headers=HTML)
    check("connect link created with WhatsApp share", r.status_code == 200 and "https://verzio.codes/onboard/" in r.text
          and "wa.me/919800011111" in r.text)
    r = c.post(f"/admin/new-business/{bean_id}/password-link", headers=HTML)
    m = re.search(r"https://verzio.codes/owner/reset/([\w-]+)", r.text)
    check("set-password link created", r.status_code == 200 and m)
    r = c.post(f"/admin/new-business/{bean_id}/checklist", data={"connected": "on", "billing": "on", "qr_stand": "on"},
               headers=HTML, follow_redirects=False)
    db.expire_all()
    check("checklist saved", r.status_code == 303 and sorted(db.get(SetupChecklist, bean_id).done) == ["billing", "connected", "qr_stand"])
    r = c.get("/admin/my", headers=HTML)
    check("My businesses shows it with 3/5", "Bean There Cafe" in r.text and "3 / 5" in r.text and "Glow Salon" not in r.text)

    r = c.get(f"/admin/new-business/{glow.id}", headers=HTML)
    check("someone else's business: 404", r.status_code == 404)
    r = c.post(f"/admin/new-business/{glow.id}/connect-link", headers=HTML)
    check("no connect link for someone else's business", r.status_code == 404)
    r = c.post(f"/admin/new-business/{glow.id}/password-link", headers=HTML)
    check("no password link for someone else's business", r.status_code == 404)

    # Meera (another technician) can't see Rahul's business.
    login(c, "9800000008", "meera-pass-123")
    r = c.get("/admin/my", headers=HTML)
    check("other technician doesn't see Rahul's business", r.status_code == 200 and "Bean There Cafe" not in r.text)
    r = c.get(f"/admin/new-business/{bean_id}", headers=HTML)
    check("other technician gets 404 for it", r.status_code == 404)

    # The owner uses the set-password link, then logs in with their phone.
    owner_client = TestClient(server.app)
    token = m.group(1)
    r = owner_client.post(f"/owner/reset/{token}", data={"new_password": "beanpass123", "confirm_password": "beanpass123"},
                          follow_redirects=False)
    r = owner_client.post("/owner/login", data={"identifier": "98000 11111", "password": "beanpass123"}, follow_redirects=False)
    check("owner sets password from the link and logs in by phone", r.status_code == 303 and r.cookies.get(SESSION_COOKIE_NAME),
          r.status_code)

    # ---------------- technician: own password ----------------
    login(c, "9800000009", "rahul-pass-123")
    old_cookie = c.cookies.get(STAFF_COOKIE)
    r = c.post("/admin/me/password", data={"current_password": "nope", "new_password": "rahul-new-pass", "confirm_password": "rahul-new-pass"}, headers=HTML)
    check("wrong current password refused", "isn't right" in html.unescape(r.text))
    r = c.post("/admin/me/password", data={"current_password": "rahul-pass-123", "new_password": "rahul-new-pass",
                                           "confirm_password": "rahul-new-pass"}, headers=HTML, follow_redirects=False)
    new_cookie = r.cookies.get(STAFF_COOKIE)
    check("technician changes own password", r.status_code == 303 and new_cookie and new_cookie != old_cookie)
    c.cookies.clear(); c.cookies.set(STAFF_COOKIE, old_cookie)
    r = c.get("/admin/my", headers=HTML, follow_redirects=False)
    check("old session signed out after password change", r.status_code == 303 and "/admin/login" in r.headers["location"])
    c.cookies.clear(); c.cookies.set(STAFF_COOKIE, new_cookie)
    check("new session works", c.get("/admin/my", headers=HTML).status_code == 200)

    # ---------------- founder: sees everything, switches Rahul off ----------------
    login(c, "admin", "verzio-dev-admin")
    r = c.get("/admin/my", headers=HTML)
    check("founder's setup tracker shows all businesses", "Bean There Cafe" in r.text and "Glow Salon" in r.text and "by Rahul" in r.text)
    r = c.get(f"/admin/new-business/{bean_id}", headers=HTML)
    check("founder opens any setup page", r.status_code == 200)
    r = c.get("/admin/staff", headers=HTML)
    check("activity log shows who did what", "Rahul added Bean There Cafe (Loyalty, Pilot)" in r.text
          and "Rahul created a WhatsApp connect link" in r.text and "Rahul signed in" in r.text)
    check("staff list counts businesses added", re.search(r"Rahul</?.*?</td>\s*<td>919800000009</td>\s*<td>1</td>", r.text, re.S) is not None)
    c.post(f"/admin/staff/{rahul.id}/toggle", headers=HTML)
    rahul_client = TestClient(server.app)
    rahul_client.cookies.set(STAFF_COOKIE, new_cookie)
    r = rahul_client.get("/admin/my", headers=HTML, follow_redirects=False)
    check("switched-off technician is signed out at once", r.status_code == 303 and "/admin/login" in r.headers["location"])
    r = login(rahul_client, "9800000009", "rahul-new-pass")
    check("switched-off technician can't sign in", r.status_code == 401)
    c.post(f"/admin/staff/{rahul.id}/toggle", headers=HTML)
    c.post(f"/admin/staff/{rahul.id}/password", data={"password": "set-by-founder-1"}, headers=HTML)
    r = login(rahul_client, "9800000009", "set-by-founder-1")
    check("switched back on with a new password from the founder", r.status_code == 303)

    # Founder adds a Book business: no loyalty, no staff owner row.
    r = c.post("/admin/new-business", data=NEW | {"name": "Smile Dental", "kind": "clinic", "owner_phone": "98000 22222",
                                                   "product": "book", "plan": "monthly", "avg_bill": ""},
               headers=HTML, follow_redirects=False)
    smile_id = int(r.headers["location"].rsplit("/", 1)[1])
    db.expire_all()
    smile_loy = db.get(LoyaltySettings, smile_id)
    check("founder adds a Book clinic (no loyalty)", r.status_code == 303 and (smile_loy is None or not smile_loy.enabled)
          and db.get(BusinessPlan, smile_id).price == 1499 and db.get(StaffBusiness, smile_id) is None)

    # Scripts with Basic auth are the founder; logout clears the staff cookie.
    import base64
    auth = {"Authorization": "Basic " + base64.b64encode(b"admin:verzio-dev-admin").decode()}
    script = TestClient(server.app)
    check("Basic-auth scripts still reach founder pages", script.get("/admin/staff", headers=auth).status_code == 200)
    r = rahul_client.post("/admin/logout", follow_redirects=False)
    check("logout clears the staff cookie", STAFF_COOKIE in r.headers.get("set-cookie", "") and 'Max-Age=0' in r.headers.get("set-cookie", "").replace("max-age", "Max-Age"))

print("\nALL PASSED" if fails == 0 else f"\n{fails} FAILED")
