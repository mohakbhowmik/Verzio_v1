"""
sales/models.py: the tables behind Admin -> Sales. New tables only; safe on a live database.

A rep is identified by a short key: "founder" or "staff:<admin_staff.id>".
"""
from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, Float, ForeignKey, Integer, JSON, String, Text, UniqueConstraint

from database import Base, engine


class SalesLead(Base):
    __tablename__ = "sales_leads"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    category = Column(String, nullable=True)            # Cafe, Bakery, Salon...
    area = Column(String, nullable=True, index=True)
    phone = Column(String, nullable=True)               # digits with country code
    priority = Column(String, nullable=True)            # A | B | C
    rating = Column(Float, nullable=True)
    reviews = Column(Integer, nullable=True)
    address = Column(Text, nullable=True)
    maps_url = Column(String, nullable=True)
    website = Column(String, nullable=True)
    place_id = Column(String, nullable=True, unique=True, index=True)   # Google's id: no duplicates
    owner_name = Column(String, nullable=True)
    assigned_to = Column(String, nullable=True, index=True)             # rep key, None = unassigned
    # new | trying | followup | demo_booked | demo_held | pilot | cooling | unreachable | lost
    # | disqualified | archived.  "Ready again" = cooling/unreachable/lost whose next_at has passed.
    stage = Column(String, default="new", nullable=False, index=True)
    next_at = Column(DateTime, nullable=True, index=True)               # UTC; when to call next / rest ends
    tries = Column(Integer, default=0, nullable=False)                  # no-answer tries in this round
    round_started_at = Column(DateTime, nullable=True)                  # first try of this round
    comebacks = Column(Integer, default=0, nullable=False)              # times it came back from resting
    no_shows = Column(Integer, default=0, nullable=False)
    last_outcome = Column(String, nullable=True)
    last_call_at = Column(DateTime, nullable=True)
    last_reason = Column(String, nullable=True)         # why they said no / why disqualified
    notes = Column(Text, nullable=True)                 # running notes, newest last
    tags = Column(JSON, default=list)                   # quick facts: "Uses Petpooja", "~40 customers/day"
    source = Column(String, nullable=True)              # "cafes in Kothrud, Pune" / "Imported" / "By hand"
    business_id = Column(Integer, ForeignKey("businesses.id"), nullable=True)   # once signed up
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class SalesCall(Base):
    __tablename__ = "sales_calls"
    id = Column(Integer, primary_key=True)
    lead_id = Column(Integer, ForeignKey("sales_leads.id"), nullable=False, index=True)
    rep = Column(String, nullable=False, index=True)
    outcome = Column(String, nullable=False)
    reached = Column(Boolean, default=False, nullable=False)     # spoke to the owner
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


class SalesDemo(Base):
    __tablename__ = "sales_demos"
    id = Column(Integer, primary_key=True)
    lead_id = Column(Integer, ForeignKey("sales_leads.id"), nullable=False, index=True)
    rep = Column(String, nullable=False, index=True)
    slot_at = Column(DateTime, nullable=False, index=True)      # India time, naive
    # booked | signed | thinking | not_interested | no_show | cancelled
    status = Column(String, default="booked", nullable=False)
    confirmed = Column(Boolean, default=False, nullable=False)
    price_told = Column(Boolean, default=False, nullable=False)
    price = Column(Integer, nullable=True)                      # ₹ collected when signed
    payment_ref = Column(String, nullable=True)                 # Razorpay payment id
    setup_at = Column(DateTime, nullable=True)                  # India time, naive
    avg_bill = Column(Integer, nullable=True)
    customers_per_day = Column(Integer, nullable=True)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    done_at = Column(DateTime, nullable=True)


class SalesPoints(Base):
    """Points ledger: every reward the app gives, so totals and leaderboards add up."""
    __tablename__ = "sales_points"
    id = Column(Integer, primary_key=True)
    rep = Column(String, nullable=False, index=True)
    kind = Column(String, nullable=False)       # call | reached | demo_booked | demo_held | pilot | setup | daily
    points = Column(Integer, nullable=False)
    lead_id = Column(Integer, nullable=True)
    day = Column(String, nullable=False, index=True)          # India date YYYY-MM-DD
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class SalesBadge(Base):
    """Badges a rep has earned (kept, so a badge never disappears and "New badge!" shows once)."""
    __tablename__ = "sales_badges"
    __table_args__ = (UniqueConstraint("rep", "key", name="uq_sales_badge"),)
    id = Column(Integer, primary_key=True)
    rep = Column(String, nullable=False, index=True)
    key = Column(String, nullable=False)
    earned_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class SalesArea(Base):
    __tablename__ = "sales_areas"
    name = Column(String, primary_key=True)
    owner = Column(String, nullable=True)       # rep key


class SalesSearch(Base):
    __tablename__ = "sales_searches"
    id = Column(Integer, primary_key=True)
    query = Column(String, nullable=False)
    area = Column(String, nullable=True)
    category = Column(String, nullable=True)
    results = Column(JSON, default=list)        # preview rows until added
    found = Column(Integer, default=0, nullable=False)
    added = Column(Integer, nullable=True)      # None = not added yet
    by = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class SalesConfig(Base):
    """One row of settings (targets, points, rest days, demo slots, the push goal)."""
    __tablename__ = "sales_config"
    id = Column(Integer, primary_key=True)
    data = Column(JSON, default=dict, nullable=False)


TABLES = [SalesLead.__table__, SalesCall.__table__, SalesDemo.__table__, SalesPoints.__table__,
          SalesBadge.__table__, SalesArea.__table__, SalesSearch.__table__, SalesConfig.__table__]
Base.metadata.create_all(bind=engine, tables=TABLES)
