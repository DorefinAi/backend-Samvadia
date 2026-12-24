"""Newsroom figures for the Sentry control centre (dev-docs/ops-status-contract.md section 7).

Read-only. GET /owner/ops/analytics (app/api/owner.py) serves them. Counts and reporter names only: no phone numbers,
no addresses, no story text.

A story here is an item a reporter sent: kind "story" from WhatsApp, Outlook or the portal. Bounced mail, press
releases, day plans and stories typed in by the desk are left out. Days and hours are IST.
"""
from datetime import date, timedelta

from sqlalchemy import and_, case, distinct, exists, func, or_, select
from sqlalchemy.orm import Session

from app.jobs import now
from app.models import Decision, Item, Job, Location, Media, Reporter
from app.opsstatus import IST_SHIFT, day_bounds, iso, today

SOURCES = ("whatsapp", "outlook", "portal")
DAYS_DEFAULT, DAYS_MAX = 30, 366
LATE_AFTER = timedelta(minutes=5)
NOT_A_FILE = ("failed", "skipped", "link_only")  # media rows with no file behind them


def _ist(col):
    return func.timezone("UTC", col) + IST_SHIFT


def _n(where=None):
    return func.count() if where is None else func.count().filter(where)


def analytics(db: Session, start: date, end: date) -> dict:
    """Every figure for the IST days start to end, both included."""
    lo, hi = day_bounds(start)[0], day_bounds(end)[1]
    t_lo, t_hi = day_bounds(today())
    story = and_(Item.kind == "story", Item.source.in_(SOURCES))
    sent = and_(story, Item.received_at >= lo, Item.received_at < hi)
    is_today = and_(Item.received_at >= t_lo, Item.received_at < t_hi)
    by_source = [_n(Item.source == s) for s in SOURCES]
    day = func.date(_ist(Item.received_at))

    days = {d: (n, *rest) for d, n, *rest in db.execute(select(
        day, _n(), *by_source, func.count(distinct(Item.reporter_id)), _n(Item.reporter_id.is_(None)),
        _n(Item.district_code.is_not(None))).where(sent).group_by(day))}
    approve_day = func.date(_ist(Decision.created_at))
    approvals = dict(db.execute(select(approve_day, func.count(distinct(Decision.item_id)))
        .join(Item, Item.id == Decision.item_id).where(
        story, Decision.action == "approve", Decision.created_at >= lo, Decision.created_at < hi).group_by(approve_day)).all())

    names = dict(db.execute(select(Location.code, Location.name)).all())
    districts = [{"name": names.get(code) if code else None, "stories": n, "today": t, "reporters": r, "approved": a}
                 for code, n, t, r, a in db.execute(select(
                     Item.district_code, _n(), _n(is_today), func.count(distinct(Item.reporter_id)),
                     _n(Item.review_state == "approved")).where(sent).group_by(Item.district_code))]
    districts.sort(key=lambda d: (d["name"] is None, -d["stories"], d["name"] or ""))
    seen = {d["name"] for d in districts}
    empty = [n for n in db.scalars(select(Location.name).where(Location.active).order_by(Location.name)) if n not in seen]

    mostly: dict = {}
    for rid, code in db.execute(select(Item.reporter_id, Item.district_code).where(sent, Item.reporter_id.is_not(None))
                                .join(Location, Location.code == Item.district_code)
                                .group_by(Item.reporter_id, Item.district_code, Location.name)
                                .order_by(_n().desc(), Location.name)):
        mostly.setdefault(rid, names.get(code))
    # A merge moves files to another story: they still count for the story they came with. So do files the desk took off.
    has_file = exists().where(Media.state.not_in(NOT_A_FILE), or_(
        and_(Media.item_id == Item.id, Media.origin_item_id.is_(None)), Media.origin_item_id == Item.id))
    reporters = [{"name": name, "code": code, "stories": n, "today": t, "daysActive": d, "whatsapp": w, "outlook": o,
                  "portal": p, "withFiles": f, "mostlyFrom": mostly.get(rid)}
                 for rid, name, code, n, t, d, w, o, p, f in db.execute(select(
                     Reporter.id, Reporter.name, Reporter.slug_code, _n(), _n(is_today), func.count(distinct(day)),
                     *by_source, func.sum(case((has_file, 1), else_=0))).join(Item, Item.reporter_id == Reporter.id)
                     .where(sent).group_by(Reporter.id, Reporter.name, Reporter.slug_code)
                     .order_by(_n().desc(), Reporter.name))]
    silent = db.scalars(select(Reporter.name).where(
        Reporter.active, ~exists().where(and_(sent, Item.reporter_id == Reporter.id))).order_by(Reporter.name)).all()

    unmatched = [{"source": s, "stories": n, "senders": c} for s, n, c in db.execute(select(
        Item.source, _n(), func.count(distinct(Item.sender_contact))).where(sent, Item.reporter_id.is_(None))
        .group_by(Item.source).order_by(_n().desc()))]

    # Today is not a full day, so it would pull the later hours down
    hour = func.extract("hour", _ist(Item.received_at))
    hours = {int(h): n for h, n in db.execute(select(hour, _n()).where(sent, Item.received_at < t_lo).group_by(hour))}
    full_days = max(0, (min(end, today() - timedelta(days=1)) - start).days + 1)

    zero = (0,) * 7
    span = [end - timedelta(days=k) for k in range((end - start).days + 1)]
    return {
        "generatedAt": iso(now()), "from": start.isoformat(), "to": end.isoformat(), "today": today().isoformat(),
        "days": [dict(zip(("stories", "whatsapp", "outlook", "portal", "reporters", "unmatched", "districtKnown"),
                          days.get(d, zero)), date=d.isoformat(), approved=approvals.get(d, 0)) for d in span],
        "districts": districts, "emptyDistricts": empty,
        "reporters": reporters, "silentReporters": list(silent),
        "unmatched": unmatched,
        "hours": [{"hour": h, "stories": hours.get(h, 0)} for h in range(24)], "fullDays": full_days,
        "load": {"lateJobs": db.scalar(select(_n()).select_from(Job).where(
                     Job.status == "pending", Job.run_after < now() - LATE_AFTER)),
                 "databaseBytes": db.scalar(select(func.pg_database_size(func.current_database())))},
    }
