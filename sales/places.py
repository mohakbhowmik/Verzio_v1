"""
sales/places.py: Find leads on Google Maps (Places API "Text Search (New)").

Needs GOOGLE_MAPS_API_KEY in the server's .env (Google Cloud -> APIs & Services -> enable
"Places API (New)" -> Credentials -> API key, restricted to that API). Without a key the
Find leads page says so and nothing else breaks.

Every result is checked before anything is added:
  - already in Verzio (same Google place id, or same phone number)
  - looks like a chain (a known brand, or the same name more than once)
  - no phone number
  - closed for good on Google
  - disqualified before (kept: the earlier reason is shown)
"""
from __future__ import annotations

import os
import re

from sales.engine import digits
from sales.models import SalesLead

SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
FIELDS = ",".join([
    "places.id", "places.displayName", "places.formattedAddress", "places.nationalPhoneNumber",
    "places.internationalPhoneNumber", "places.rating", "places.userRatingCount", "places.googleMapsUri",
    "places.websiteUri", "places.businessStatus", "nextPageToken",
])

CHAINS = [
    "starbucks", "cafe coffee day", "ccd", "third wave", "blue tokai", "chaayos", "theobroma", "monginis",
    "barista", "costa coffee", "tim hortons", "dunkin", "mcdonald", "kfc", "subway", "burger king", "pizza hut",
    "domino", "haldiram", "wow! momo", "wow momo", "faasos", "behrouz", "natural ice cream", "naturals ice",
    "keventers", "frozen bottle", "belgian waffle", "baskin", "cream stone", "havmor", "amul", "bikanervala",
    "chai point", "chai sutta bar", "tea villa", "yewale", "ylg", "toni & guy", "toni and guy", "enrich",
    "lakme salon", "lakmé", "jawed habib", "green trends", "looks salon", "bodycraft", "naturals salon",
    "geetanjali salon", "the belgian", "mad over donuts", "krispy kreme", "german bakery wunderbar",
    "burger singh", "la pino'z", "la pinoz", "taco bell", "wendy", "irani cafe chain",
]


def api_key() -> str:
    return os.getenv("GOOGLE_MAPS_API_KEY", "").strip()


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", (name or "").lower()).strip()


def is_chain(name: str) -> bool:
    n = (name or "").lower()
    return any(c in n for c in CHAINS)


def priority(rating: float | None, reviews: int | None) -> str:
    rating, reviews = rating or 0, reviews or 0
    if rating >= 4.3 and reviews >= 100:
        return "A"
    if rating >= 4.0 or reviews >= 50:
        return "B"
    return "C"


async def search(query: str, max_results: int = 20) -> list[dict]:
    """Up to 60 places for a text query, e.g. "cafes in Kothrud, Pune"."""
    import httpx
    key = api_key()
    if not key:
        raise RuntimeError("GOOGLE_MAPS_API_KEY is not set in the server's .env")
    out, token = [], None
    async with httpx.AsyncClient(timeout=20) as client:
        while len(out) < max_results:
            body = {"textQuery": query, "pageSize": min(20, max_results - len(out)), "regionCode": "IN",
                    "languageCode": "en"}
            if token:
                body["pageToken"] = token
            r = await client.post(SEARCH_URL, json=body,
                                  headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": FIELDS})
            if r.status_code != 200:
                try:
                    msg = r.json().get("error", {}).get("message", "")
                except ValueError:
                    msg = r.text[:200]
                raise RuntimeError(f"Google said: {msg or r.status_code}")
            data = r.json()
            for p in data.get("places", []):
                out.append({
                    "place_id": p.get("id"),
                    "name": (p.get("displayName") or {}).get("text", ""),
                    "address": p.get("formattedAddress", ""),
                    "phone": digits(p.get("internationalPhoneNumber") or p.get("nationalPhoneNumber")),
                    "rating": p.get("rating"),
                    "reviews": p.get("userRatingCount"),
                    "maps_url": p.get("googleMapsUri", ""),
                    "website": p.get("websiteUri", ""),
                    "closed": p.get("businessStatus") == "CLOSED_PERMANENTLY",
                })
            token = data.get("nextPageToken")
            if not token:
                break
    return out[:max_results]


def check(db, results: list[dict]) -> list[dict]:
    """Tag each result: new | dup | chain | nophone | closed | dq. Only "new" ones are added."""
    ids = [r["place_id"] for r in results if r.get("place_id")]
    phones = [r["phone"] for r in results if r.get("phone")]
    by_place = {l.place_id: l for l in db.query(SalesLead).filter(SalesLead.place_id.in_(ids))} if ids else {}
    by_phone = {}
    if phones:
        for l in db.query(SalesLead).filter(SalesLead.phone.in_(phones)):
            by_phone[l.phone] = l
    counts = {}
    for r in results:
        counts[_norm(r["name"])] = counts.get(_norm(r["name"]), 0) + 1
    for r in results:
        old = by_place.get(r.get("place_id")) or (by_phone.get(r["phone"]) if r.get("phone") else None)
        r["priority"] = priority(r.get("rating"), r.get("reviews"))
        r["existing_id"] = old.id if old else None
        if old and old.stage == "disqualified":
            r["tag"], r["why"] = "dq", f"Disqualified before: {old.last_reason or 'not a fit'}"
        elif old:
            r["tag"], r["why"] = "dup", "Already in Verzio"
        elif r.get("closed"):
            r["tag"], r["why"] = "closed", "Closed for good on Google"
        elif is_chain(r["name"]) or counts[_norm(r["name"])] > 1:
            r["tag"], r["why"] = "chain", "Looks like a chain"
        elif not r.get("phone"):
            r["tag"], r["why"] = "nophone", "No phone number on Google"
        else:
            r["tag"], r["why"] = "new", "New"
    return results
