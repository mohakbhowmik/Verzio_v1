"""
test_delete.py: Admin -> business -> Delete for good (business_delete.py). Throwaway database:

    python test_delete.py
"""
import os, tempfile, html
tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False); tmp.close()
bdir = tempfile.mkdtemp()
from cryptography.fernet import Fernet
os.environ.update(
    SCHEDULER="off", DATABASE_URL=f"sqlite:///{tmp.name}", META_APP_SECRET="s", META_ACCESS_TOKEN="x", META_APP_ID="1",
    META_ES_CONFIG_ID="c", TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(), VERZIO_ENV="development",
    VERZIO_SECRET_KEY="test-only-secret-key-not-for-production-use", ADMIN_USERNAME="admin",
    ADMIN_PASSWORD="verzio-dev-admin", COOKIE_SECURE="false", PUBLIC_BASE_URL="https://verzio.codes", BACKUP_DIR=bdir)
os.environ.pop("DELETE_PASSWORD", None)
from fastapi.testclient import TestClient
import server, business_delete
from database import SessionLocal, Business
from loyalty.models import LoyaltyMember
from whatsapp_accounts import WhatsAppAccount
from sales.models import SalesLead
from staff_access import StaffAccount

fails = 0
def check(label, ok, extra=""):
    global fails; fails += 0 if ok else 1
    print(("PASS " if ok else "FAIL ") + label + (f"  [{extra}]" if not ok and extra else ""))
HTML = {"Accept": "text/html"}

def login(c, u, p):
    c.cookies.clear()
    return c.post("/admin/login", data={"username": u, "password": p, "next": "/admin"}, headers=HTML, follow_redirects=False)

with TestClient(server.app) as c:
    db = SessionLocal()
    login(c, "admin", "verzio-dev-admin")
    biz = Business(name="Verzio Test", manager_phone_number="919800000001", whatsapp_business_phone_number_id="PNID-1", operational_hours={})
    db.add(biz); db.commit()
    bid = biz.id
    db.add(WhatsAppAccount(business_id=bid, phone_number_id="PNID-1", status="connected"))
    for i in range(3):
        db.add(LoyaltyMember(business_id=bid, phone=f"91980000010{i}", wallet_token=f"tok{i}x" * 4))
    db.add(SalesLead(name="Verzio Test", business_id=bid, stage="pilot"))
    other = Business(name="Other Cafe", manager_phone_number="919800000009", whatsapp_business_phone_number_id="PNID-2", operational_hours={})
    db.add(other); db.commit()
    oid = other.id
    db.add(LoyaltyMember(business_id=oid, phone="919811111111", wallet_token="othertoken" * 3)); db.commit()

    r = c.get(f"/admin/businesses/{bid}/edit", headers=HTML)
    check("business page has the Danger zone link", "Delete for good" in r.text and f"/admin/businesses/{bid}/delete-forever" in r.text)
    r = c.get(f"/admin/businesses/{bid}/delete-forever", headers=HTML)
    t = html.unescape(r.text)
    check("confirm page lists what goes", r.status_code == 200 and "Loyalty members" in t and "WhatsApp connection" in t, r.status_code)
    check("asks for the admin password (no DELETE_PASSWORD set)", "Your admin password" in t)

    r = c.post(f"/admin/businesses/{bid}/delete-forever", data={"confirm_name": "Verzio", "password": "verzio-dev-admin"},
               headers=HTML, follow_redirects=True)
    check("wrong name refused", "doesn't match" in html.unescape(r.text) and db.get(Business, bid) is not None)
    for i in range(5):
        r = c.post(f"/admin/businesses/{bid}/delete-forever", data={"confirm_name": "Verzio Test", "password": "nope"},
                   headers=HTML, follow_redirects=True)
    check("5 wrong passwords lock it", "Locked for 15 minutes" in html.unescape(r.text) or "Too many" in html.unescape(r.text))
    r = c.post(f"/admin/businesses/{bid}/delete-forever", data={"confirm_name": "Verzio Test", "password": "verzio-dev-admin"},
               headers=HTML, follow_redirects=True)
    db.expire_all()
    check("while locked, even the right password is refused", "Too many" in html.unescape(r.text) and db.get(Business, bid) is not None)
    business_delete._fails.clear()

    # technicians can't reach it
    c.post("/admin/staff", data={"name": "Om", "phone": "98000 00011", "password": "om-pass-12345"}, headers=HTML)
    login(c, "98000 00011", "om-pass-12345")
    r = c.get(f"/admin/businesses/{bid}/delete-forever", headers=HTML, follow_redirects=False)
    r2 = c.post(f"/admin/businesses/{bid}/delete-forever", data={"confirm_name": "Verzio Test", "password": "om-pass-12345"},
                headers=HTML, follow_redirects=False)
    check("staff blocked", r.status_code in (403, 303) and r2.status_code in (403, 303) and db.get(Business, bid) is not None,
          (r.status_code, r2.status_code))
    login(c, "admin", "verzio-dev-admin")

    r = c.post(f"/admin/businesses/{bid}/delete-forever", data={"confirm_name": " verzio test ", "password": "verzio-dev-admin"},
               headers=HTML, follow_redirects=True)
    db.expire_all()
    check("right name + password deletes it", db.get(Business, bid) is None and "deleted for good" in html.unescape(r.text))
    check("its members and WhatsApp link are gone", db.query(LoyaltyMember).filter_by(business_id=bid).count() == 0
          and db.query(WhatsAppAccount).filter_by(business_id=bid).count() == 0)
    lead = db.query(SalesLead).filter_by(name="Verzio Test").first()
    check("the sales lead is kept, unlinked", lead is not None and lead.business_id is None)
    check("other businesses untouched", db.get(Business, oid) is not None
          and db.query(LoyaltyMember).filter_by(business_id=oid).count() == 1)
    check("number is free again", db.query(Business).filter(Business.whatsapp_business_phone_number_id == "PNID-1").count() == 0)
    check("a backup was saved first", any(f.startswith(f"before-delete-{bid}-") for f in os.listdir(bdir)), os.listdir(bdir))

    os.environ["DELETE_PASSWORD"] = "only-mohak-knows"
    r = c.get(f"/admin/businesses/{oid}/delete-forever", headers=HTML)
    check("with DELETE_PASSWORD set, the page asks for the delete password", "Delete password" in r.text)
    r = c.post(f"/admin/businesses/{oid}/delete-forever", data={"confirm_name": "Other Cafe", "password": "verzio-dev-admin"},
               headers=HTML, follow_redirects=True)
    db.expire_all()
    check("then the admin password no longer works", db.get(Business, oid) is not None)
    r = c.post(f"/admin/businesses/{oid}/delete-forever", data={"confirm_name": "Other Cafe", "password": "only-mohak-knows"},
               headers=HTML, follow_redirects=True)
    db.expire_all()
    check("and the delete password does", db.get(Business, oid) is None)
    db.close()

print("\nALL DELETE TESTS PASSED" if not fails else f"\n{fails} FAILED")
raise SystemExit(1 if fails else 0)
