"""
test_guarantee.py: the pilot guarantee counts only the visits the Verzio Pilot Agreement
names (clause 2.3), and customers are asked once whether it is their first time.
Throwaway database; safe to run anytime:

    python test_guarantee.py
"""
import os, sys, json, hmac, hashlib, tempfile, itertools
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False); tmp.close()
os.environ.update(SCHEDULER="off", DATABASE_URL=f"sqlite:///{tmp.name}", META_APP_SECRET="test-secret",
                  META_ACCESS_TOKEN="x", VERZIO_ENV="development",
                  VERZIO_SECRET_KEY="test-only-secret-key-not-for-production-use", ADMIN_USERNAME="admin",
                  ADMIN_PASSWORD="verzio-dev-admin", COOKIE_SECURE="false", PUBLIC_BASE_URL="https://verzio.codes")
os.environ.pop("LOYALTY_PLUS", None)
os.environ.pop("VERZIO_PREVIEW", None)
sys.path.insert(0, os.getcwd())
from datetime import date, datetime, timedelta
from fastapi.testclient import TestClient
import server, whatsapp_client
import admin_data as A
from database import SessionLocal, Business
from loyalty import engine as L
from loyalty.models import LoyaltyMember, LoyaltyEntry, LoyaltyReferral
from staff_access import BusinessPlan

outbox = []
async def fake_post(recipient, pnid, payload, token=None):
    outbox.append({"to": recipient, "payload": payload}); return None
whatsapp_client._post = fake_post

fails = 0
def check(label, ok, extra=""):
    global fails; fails += 0 if ok else 1
    print(("PASS " if ok else "FAIL ") + label + (f"  [{extra}]" if (extra and not ok) else ""))

ids = itertools.count(1)
def webhook(client, sender, msg, name="Riya Shah"):
    m = {"id": f"wamid.g{next(ids)}", "from": sender, **msg}
    body = json.dumps({"entry": [{"changes": [{"value": {"metadata": {"phone_number_id": "PN_G"},
            "contacts": [{"wa_id": sender, "profile": {"name": name}}], "messages": [m]}}]}]}).encode()
    sig = "sha256=" + hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
    outbox.clear()
    client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"})
    return [x["payload"] for x in outbox if x["to"] == sender]
text = lambda t: {"type": "text", "text": {"body": t}}
btn = lambda i: {"type": "interactive", "interactive": {"type": "button_reply", "button_reply": {"id": i, "title": "x"}}}
ALL = {d: ["00:00", "23:59"] for d in ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]}

with TestClient(server.app) as client:
    db = SessionLocal()
    biz = Business(name="Guarantee Cafe", whatsapp_business_phone_number_id="PN_G", manager_phone_number="919800055501",
                   timezone="Asia/Kolkata", operational_hours=ALL, holidays=[], is_active=True, accepting_bookings=True)
    db.add(biz); db.commit()
    s = L.ensure_settings(db, biz)
    s.enabled, s.mode, s.whatsapp_number, s.avg_bill = True, "only", "919800055502", 400
    db.commit()

    # ------------------------------------------------ the counting rules, on known history
    now = datetime.utcnow()
    def mem(phone, new=None):
        m = LoyaltyMember(business_id=biz.id, phone=phone, wallet_token=f"t{phone}", new_when_joined=new)
        db.add(m); db.commit(); return m
    def visit(m, days_ago, kind="visit"):
        db.add(LoyaltyEntry(business_id=biz.id, member_id=m.id, delta=10, kind=kind, balance_after=10,
                            created_at=now - timedelta(days=days_ago)))
        db.commit()
    regular = mem("919811100001", new=False)          # a regular: never counts
    for d in (40, 35, 30, 25, 20, 15, 10, 5):
        visit(regular, d)
    newbie = mem("919811100002", new=True)            # new when joined: repeats count, the first doesn't
    for d in (20, 10, 3):
        visit(newbie, d)
    silent = mem("919811100003")                      # never answered: treated as not new
    for d in (12, 6):
        visit(silent, d)
    lapsed = mem("919811100004", new=False)           # back after 30+ days: that visit counts
    visit(lapsed, 80); visit(lapsed, 45); visit(lapsed, 2)
    friend = mem("919811100005")                      # joined through an invite: first visit counts
    db.add(LoyaltyReferral(business_id=biz.id, referrer_id=regular.id, friend_phone=friend.phone,
                           friend_member_id=friend.id, status="rewarded")); db.commit()
    visit(friend, 8); visit(friend, 4)
    offered = mem("919811100006", new=False)          # visit within 7 days of an offer counts
    visit(offered, 30); visit(offered, 22, kind="birthday"); visit(offered, 20); visit(offered, 9)

    since = now - timedelta(days=21)
    c = L.guarantee_visits(db, biz.id, since)
    check("only the 5 visits the agreement names count; regulars' repeat visits don't", c["total"] == 5, c)
    check("invited friend: first visit counts once", c["invite"] == 1, c)
    check("comeback after 30+ days counts (one in the window)", c["comeback"] == 1, c)
    check("visit 2 days after a birthday offer counts; 11 days after doesn't", c["after_offer"] == 1, c)
    check("new-when-joined: 2 repeats count, not the first visit; 'not answered' counts as not new",
          c["new_repeat"] == 2, c)
    check("each visit counts once (total = sum of the four kinds)",
          c["comeback"] + c["invite"] + c["after_offer"] + c["new_repeat"] == c["total"], c)

    # ------------------------------------------------ pilot progress uses the same rules
    plan = BusinessPlan(business_id=biz.id, kind="pilot", products="loyalty", price=5000, avg_bill=500,
                        start_date=(date.today() - timedelta(days=20)).isoformat(),
                        end_date=(date.today() + timedelta(days=70)).isoformat())
    db.add(plan); db.commit()
    p = A.pilot_progress(db, biz, plan)
    expect = L.guarantee_visits(db, biz.id, datetime.combine(date.today() - timedelta(days=20), datetime.min.time())
                                - timedelta(hours=5, minutes=30))["total"]
    check("pilot earned = counted visits × locked bill (not all repeat visits)",
          p["repeat"] == expect and p["earned"] == expect * 500, (p["repeat"], expect))
    check("pilot breakdown lines in the agreement's order", [l for l, _ in p["lines"]] == list(L.GUARANTEE_LABELS.values()))

    # ------------------------------------------------ first scan asks "first time here?"
    code = s.earn_code
    out = webhook(client, "919822200001", text(f"STAMP {code}"))
    first = out[0] if out else {}
    titles = [b["title"] for b in first.get("buttons", [])]
    check("first scan asks 'first time here?' with two buttons + My wallet",
          "first time at Guarantee Cafe?" in (first.get("body") or "") and titles[:2] == ["Yes, first time", "Been here before"],
          (first.get("body"), titles))
    check("button titles fit WhatsApp's 20 characters", all(len(t) <= 20 for t in titles), titles)
    out = webhook(client, "919822200001", btn("loy_new_yes"))
    db.expire_all()
    m1 = db.query(LoyaltyMember).filter_by(business_id=biz.id, phone="919822200001").one()
    check("'Yes, first time' saves new_when_joined = True", m1.new_when_joined is True)
    check("...and replies with a short welcome", out and "Welcome to Guarantee Cafe" in (out[0].get("body") or ""))
    webhook(client, "919822200001", btn("loy_new_no"))
    db.expire_all()
    check("the answer can't be changed afterwards", db.get(LoyaltyMember, m1.id).new_when_joined is True)

    out = webhook(client, "919822200002", text(f"STAMP {code}"))
    webhook(client, "919822200002", btn("loy_new_no"))
    db.expire_all()
    check("'Been here before' saves False",
          db.query(LoyaltyMember).filter_by(business_id=biz.id, phone="919822200002").one().new_when_joined is False)

    # ------------------------------------------------ one-tap wallet flow (preview): asked in chat too
    os.environ["VERZIO_PREVIEW"] = "all"
    out = webhook(client, "919822200009", text(f"STAMP {code}"))
    os.environ["VERZIO_PREVIEW"] = ""
    kinds = [o.get("type") for o in out]
    check("one-tap flow: wallet link first, then the 'first time?' question with two buttons",
          kinds[:2] == ["cta_url", "buttons"] and "first time at Guarantee Cafe?" in (out[1].get("body") or "")
          and [b["id"] for b in out[1]["buttons"]] == ["loy_new_yes", "loy_new_no"], out)
    os.environ["VERZIO_PREVIEW"] = "all"
    out = webhook(client, "919822200009", btn("loy_new_yes"))
    os.environ["VERZIO_PREVIEW"] = ""
    db.expire_all()
    check("...and the answer is saved from chat",
          db.query(LoyaltyMember).filter_by(business_id=biz.id, phone="919822200009").one().new_when_joined is True)

    # ------------------------------------------------ the wallet page asks those who didn't answer
    m3 = mem("919822200003"); m3.visits = 1; db.commit(); visit(m3, 1)
    r = client.get(f"/w/{m3.wallet_token}")
    check("wallet asks the question when unanswered", r.status_code == 200 and "Yes, first time" in r.text)
    r = client.post(f"/w/{m3.wallet_token}/first-time", data={"answer": "yes"}, follow_redirects=False)
    db.expire_all()
    check("wallet answer saved", r.status_code == 303 and db.get(LoyaltyMember, m3.id).new_when_joined is True)
    r = client.get(f"/w/{m3.wallet_token}")
    check("wallet stops asking once answered", "Yes, first time" not in r.text)
    db.close()

print()
print("ALL PASSED" if not fails else f"{fails} FAILED")
