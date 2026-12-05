"""
sales/importer.py: bring the old Google Sheet's leads into Verzio Sales (Sales -> Leads -> Import).

Takes the "Leads" tab saved as CSV (File -> Download -> .csv), or the whole sheet exported as
text with "## Sheet name: Leads" sections. Leads already here (same Google place id or phone)
are skipped, so importing twice is safe.
"""
from __future__ import annotations

import csv
import io
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from sales import engine as E
from sales.models import SalesArea, SalesLead

STATUS = {
    "new": ("new", None),
    "no answer": ("trying", "no_answer"),
    "busy - call back": ("followup", "busy"),
    "busy": ("followup", "busy"),
    "gatekeeper": ("followup", "gatekeeper"),
    "owner: call later": ("followup", "call_later"),
    "whatsapp demo sent": ("followup", "whatsapp"),
    "wrong number": ("disqualified", "wrong_number"),
    "not interested": ("cooling", "not_interested"),
    "demo booked": ("followup", "demo_booked"),
    "signed up": ("pilot", "signed"),
    "thinking": ("demo_held", "thinking"),
    "no-show": ("followup", "no_show"),
    "rescheduled": ("followup", "demo_booked"),
}


def _date(raw: str):
    raw = (raw or "").strip()
    for fmt in ("%d-%b-%y", "%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y", "%d %b %Y"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def _num(raw, kind=float):
    try:
        return kind(str(raw).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _leads_section(text: str) -> str:
    if "## Sheet name: Leads" not in text:
        return text
    lines = text.split("\n")
    start = lines.index(next(l for l in lines if l.strip() == "## Sheet name: Leads")) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## Sheet name")), len(lines))
    return "\n".join(lines[start:end])


def parse_csv(text: str) -> list[dict]:
    text = _leads_section(text)
    reader = csv.DictReader(io.StringIO(text))
    cols = {(c or "").strip().lower(): c for c in (reader.fieldnames or [])}

    def col(row, *names):
        for n in names:
            c = cols.get(n.lower())
            if c and row.get(c) not in (None, ""):
                return str(row[c]).strip()
        return ""

    if "business name" not in cols and "name" not in cols:
        raise ValueError("Couldn't find a 'Business Name' column. Download the Leads tab as CSV and try again.")
    out = []
    for row in reader:
        name = col(row, "Business Name", "Name")
        if not name:
            continue
        status = col(row, "Status").lower()
        notfit = col(row, "Not a Fit?", "Not a fit")
        stage, outcome = STATUS.get(status, ("new", None))
        reason = None
        if notfit:
            stage, reason = "disqualified", notfit if notfit in E.DQ_REASONS else ("Do not call" if "call" in notfit.lower() else "Not a fit")
        elif outcome == "wrong_number":
            reason = "Wrong number"
        last_call = _date(col(row, "Last Call"))
        nxt = _date(col(row, "Next Follow-up"))
        demo = _date(col(row, "Demo Date"))
        out.append({
            "ref": col(row, "Lead ID"), "name": name[:120], "category": col(row, "Category") or None,
            "area": col(row, "Area") or None, "phone": E.digits(col(row, "Phone")) or None,
            "priority": col(row, "Priority") or None, "rating": _num(col(row, "Rating")),
            "reviews": _num(col(row, "Reviews"), int), "address": col(row, "Address") or None,
            "maps_url": col(row, "Maps Link") or None, "website": col(row, "Website") or None,
            "rep": col(row, "Assigned To") or None, "owner_name": col(row, "Owner Name") or None,
            "source": col(row, "Source") or "Imported from the sheet", "place_id": col(row, "Place ID") or None,
            "added": (_date(col(row, "Added On")) or E.now()).isoformat(),
            "stage": stage, "outcome": outcome, "reason": reason,
            "last_call": last_call.isoformat() if last_call else None,
            "next": nxt.isoformat() if nxt else None, "demo": demo.date().isoformat() if demo else None,
            "tries": _num(col(row, "Calls Made"), int) or 0,
        })
    if not out:
        raise ValueError("No leads found in that file.")
    return out


def apply_import(db, rows: list[dict], mapping: dict) -> dict:
    """mapping: sheet rep name -> rep key ("founder", "staff:3") or "" for unassigned."""
    cfg = E.settings(db)
    r = cfg["rules"]
    have_place = {p for (p,) in db.query(SalesLead.place_id).filter(SalesLead.place_id.isnot(None))}
    have_phone = {p for (p,) in db.query(SalesLead.phone).filter(SalesLead.phone.isnot(None))}
    # each area goes to whoever had most of its leads in the sheet
    by_area = defaultdict(Counter)
    for row in rows:
        if row.get("area") and row.get("rep") and mapping.get(row["rep"]):
            by_area[row["area"]][mapping[row["rep"]]] += 1
    areas = 0
    for area, c in by_area.items():
        if not db.get(SalesArea, area):
            db.add(SalesArea(name=area, owner=c.most_common(1)[0][0]))
            areas += 1
    added = skipped = 0
    t = E.now()
    for row in rows:
        if (row.get("place_id") and row["place_id"] in have_place) or (row.get("phone") and row["phone"] in have_phone):
            skipped += 1
            continue
        stage = row["stage"]
        last_call = datetime.fromisoformat(row["last_call"]) if row.get("last_call") else None
        nxt = datetime.fromisoformat(row["next"]) + timedelta(hours=11) if row.get("next") else None
        next_at = None
        if stage in ("trying", "followup", "demo_held"):
            next_at = nxt or t
        elif stage == "cooling":
            next_at = (last_call or t) + timedelta(days=r["not_interested_rest"])
        notes = None
        if row.get("outcome") == "demo_booked":
            notes = f"{t:%d %b} · Imported: a demo was booked in the sheet{(' for ' + row['demo']) if row.get('demo') else ''}. Book the slot here."
        lead = SalesLead(
            name=row["name"], category=row.get("category"), area=row.get("area"), phone=row.get("phone"),
            priority=row.get("priority"), rating=row.get("rating"), reviews=row.get("reviews"),
            address=row.get("address"), maps_url=row.get("maps_url"), website=row.get("website"),
            place_id=row.get("place_id"), owner_name=row.get("owner_name"), source=row.get("source"),
            assigned_to=(mapping.get(row.get("rep") or "") or E.area_owner(db, row.get("area")) or None),
            stage=stage, next_at=next_at, tries=row.get("tries") if stage == "trying" else 0,
            last_outcome=row.get("outcome"), last_call_at=last_call, last_reason=row.get("reason"),
            notes=notes, created_at=datetime.fromisoformat(row["added"]) if row.get("added") else t,
        )
        db.add(lead)
        if row.get("place_id"):
            have_place.add(row["place_id"])
        if row.get("phone"):
            have_phone.add(row["phone"])
        added += 1
        if added % 200 == 0:
            db.flush()
    db.commit()
    return {"added": added, "skipped": skipped, "areas": areas}
