"""What each person did on the desk: GET /desk/profile, GET /desk/leaderboard and, for admins, GET /admin/log.

Read-only, worked out from what is recorded anyway (decisions, audit, login_event); nothing new is stored. Each is asked
once, when its page is opened. A story counts for one person: whoever approved it last. A story that is no longer
approved, or was withdrawn (KILL), counts for nobody.
"""
import uuid
from datetime import date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, distinct, func, literal, or_, select, tuple_
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session, aliased

from app.db import get_db
from app.models import Audit, Decision, Item, Location, LoginEvent, Reporter, Story, User
from app.opsstatus import IST_SHIFT, day_bounds, today
from app.security import ANY_DESK_PAGE, DESK_READ, ITEM_PAGES, Caller, effective, load_overrides, require

router = APIRouter(tags=["people"])

Period = Literal["today", "week", "month", "all"]
TOP_DISTRICTS, RECENT, CHART_DAYS = 5, 10, 30
LOG_PAGE = 50
DAY_MIN, DAY_MAX = date(2000, 1, 1), date(2100, 1, 1)


def period_start(period: str) -> date | None:
    """today, this week (from Monday), this month; None = from the beginning. IST days."""
    day = today()
    return {"today": day, "week": day - timedelta(days=day.weekday()), "month": day.replace(day=1)}.get(period)


def _credit():
    """One row per approved story: the item and its last approve decision."""
    last = (select(Decision.item_id, Decision.user_id, Decision.created_at)
            .where(Decision.action == "approve").ext(distinct_on(Decision.item_id))
            .order_by(Decision.item_id, Decision.created_at.desc(), Decision.id.desc()).subquery())
    newest = (select(Story.item_id, Story.kind).ext(distinct_on(Story.item_id))
              .order_by(Story.item_id, Story.version.desc()).subquery())
    return (select(Item.id.label("item_id"), Item.slug, Item.headline, Item.district_code, Item.received_at,
                   last.c.user_id, last.c.created_at.label("at"))
            .join(last, last.c.item_id == Item.id).outerjoin(newest, newest.c.item_id == Item.id)
            .where(Item.review_state == "approved", or_(newest.c.kind.is_(None), newest.c.kind != "kill")).subquery())


# A sender given to a reporter writes one row for every story waiting from them: that is one click, told by its own row
ONE_BY_ONE = func.coalesce(Audit.after["by_sender"].as_boolean(), False).is_(False)


def _since(column, start: date | None):
    return literal(True) if start is None else column >= day_bounds(start)[0]


def _ranking(db: Session, start: date | None) -> list[dict]:
    """Everybody who can approve, and everybody who did; equal counts share a place."""
    credit = _credit()
    counts = dict(db.execute(select(credit.c.user_id, func.count()).where(_since(credit.c.at, start))
                             .group_by(credit.c.user_id)).all())
    rows = []
    for u in db.scalars(select(User).where(User.active, User.role.in_(DESK_READ))):
        n = counts.get(u.id, 0)
        if n or effective(u.role, load_overrides(db, u.id), "desk.review"):
            rows.append({"user_id": str(u.id), "name": u.name, "role": u.role, "approved": n})
    rows.sort(key=lambda r: (-r["approved"], r["name"].lower()))
    for i, r in enumerate(rows):
        r["place"] = rows[i - 1]["place"] if i and rows[i - 1]["approved"] == r["approved"] else i + 1
    return rows


@router.get("/desk/leaderboard")
def leaderboard(period: Period = "week", caller: Caller = Depends(require("desk.view", ANY_DESK_PAGE)),
                db: Session = Depends(get_db)):
    start = period_start(period)
    return {"period": period, "from": start.isoformat() if start else None, "me": str(caller.user.id),
            "people": _ranking(db, start)}


@router.get("/desk/profile")
def profile(user_id: uuid.UUID | None = None, period: Period = "month",
            caller: Caller = Depends(require("desk.view", ANY_DESK_PAGE)), db: Session = Depends(get_db)):
    """One's own, or somebody else's for whoever manages users."""
    if user_id and user_id != caller.user.id and not caller.can("users.manage"):
        raise HTTPException(403, "You can only see your own profile.")
    user = db.get(User, user_id or caller.user.id)
    if user is None or user.role not in DESK_READ:
        raise HTTPException(404, "User not found.")
    start, credit = period_start(period), _credit()
    mine = and_(credit.c.user_id == user.id, _since(credit.c.at, start))

    approved, minutes = db.execute(select(func.count(), func.percentile_cont(0.5).within_group(
        func.extract("epoch", credit.c.at - credit.c.received_at) / 60)).where(mine)).one()
    decided = dict(db.execute(select(Decision.action, func.count(distinct(Decision.item_id)))
                              .where(Decision.user_id == user.id, _since(Decision.created_at, start))
                              .group_by(Decision.action)).all())
    did = dict(db.execute(select(Audit.action, func.count(distinct(Audit.target_id)))
                          .where(Audit.actor_id == user.id, _since(Audit.created_at, start),
                                 ONE_BY_ONE, Audit.action.in_(("item.edit", "item.merge", "story.kill"))).group_by(Audit.action)).all())

    last_day = today()
    first_day = last_day - timedelta(days=CHART_DAYS - 1)
    day = func.date(func.timezone("UTC", credit.c.at) + IST_SHIFT)
    per_day = dict(db.execute(select(day, func.count()).where(
        credit.c.user_id == user.id, credit.c.at >= day_bounds(first_day)[0]).group_by(day)).all())
    districts = db.execute(select(Location.name, func.count()).join(credit, credit.c.district_code == Location.code)
                           .where(mine).group_by(Location.name).order_by(func.count().desc(), Location.name)
                           .limit(TOP_DISTRICTS)).all()
    recent = db.execute(select(credit, Location.name).outerjoin(Location, Location.code == credit.c.district_code)
                        .where(credit.c.user_id == user.id).order_by(credit.c.at.desc(), credit.c.item_id).limit(RECENT)).all() \
        if caller.can_open(ITEM_PAGES) else []  # slugs and headlines only for who may see the story list
    ranking = _ranking(db, start)
    place = next((r["place"] for r in ranking if r["user_id"] == str(user.id) and r["approved"]), None)
    return {
        "user": {"id": str(user.id), "name": user.name, "username": user.username, "role": user.role,
                 "active": user.active, "since": user.created_at.isoformat()},
        "period": period, "from": start.isoformat() if start else None,
        "approved": approved, "rejected": decided.get("reject", 0), "edited": did.get("item.edit", 0),
        "merged": did.get("item.merge", 0), "withdrawn": did.get("story.kill", 0),
        "minutes_to_approve": round(minutes) if minutes is not None else None,
        "place": place, "of": sum(1 for r in ranking if r["approved"]),
        "days": [{"date": d.isoformat(), "approved": per_day.get(d, 0)}
                 for d in (first_day + timedelta(days=k) for k in range(CHART_DAYS))],
        "districts": [{"name": n, "approved": c} for n, c in districts],
        "recent": [{"item_id": str(r.item_id), "slug": r.slug, "headline": r.headline, "district": r.name,
                    "at": r.at.isoformat()} for r in recent],
    }


# --- the log ------------------------------------------------------------------------------------

# A row's place among rows of the same moment (one transaction writes several): newest first needs one fixed order
SIGN_IN, AUDIT, DECISION = 1, 2, 3
CHANGED = {"name": "name", "username": "username"}


def _cursor(raw: str | None) -> tuple[datetime, int, str] | None:
    if not raw:
        return None
    try:
        at, source, row_id = raw.split("|")
        when = datetime.fromisoformat(at)
        source = int(source)
        row_id = str(uuid.UUID(row_id)) if source == DECISION else str(int(row_id))
        if when.tzinfo is None or source not in (SIGN_IN, AUDIT, DECISION) or (source != DECISION and abs(int(row_id)) >= 2**63):
            raise ValueError
    except ValueError:
        raise HTTPException(422, "before: not a place in the log.") from None
    return when, source, row_id


def _older(at, source: int, row_id, cursor):
    """Rows after the cursor in the order newest first: time, then source, then id."""
    if cursor is None:
        return literal(True)
    when, c_source, c_id = cursor
    if source != c_source:
        return at <= when if source < c_source else at < when
    return tuple_(at, row_id) < tuple_(literal(when), literal(uuid.UUID(c_id) if source == DECISION else int(c_id)))


def _user_change(before: dict | None, after: dict | None) -> str:
    """What was changed on a login, never a password. Plain words, for the line in the log."""
    b, a = before or {}, after or {}
    out = [f"{word}: {b.get(k) or 'none'} to {a.get(k) or 'none'}" for k, word in CHANGED.items() if k in b and b.get(k) != a.get(k)]
    if "email" in b and b.get("email") != a.get("email"):
        out.append("email changed")  # not which: no addresses in the log
    if b.get("role") != a.get("role") and a.get("role"):
        out.append(f"role: {b.get('role')} to {a.get('role')}")
    if b.get("active") is True and a.get("active") is False:
        out.append("removed")
    if b.get("active") is False and a.get("active") is True:
        out.append("restored")
    if a.get("password_changed"):
        out.append("new password")
    return ", ".join(out)


@router.get("/admin/log")
def activity_log(user_id: uuid.UUID | None = None, kind: Literal["stories", "users", "signins"] | None = None,
                 from_day: date | None = Query(None, alias="from", ge=DAY_MIN, le=DAY_MAX),
                 to_day: date | None = Query(None, alias="to", ge=DAY_MIN, le=DAY_MAX),
                 before: str | None = Query(None, max_length=120),
                 caller: Caller = Depends(require("users.manage", ("page.access",))), db: Session = Depends(get_db)):
    """Everything people did, newest first, LOG_PAGE at a time: decisions on stories, other changes, sign-ins. What
    Samvadia does by itself is left out. Contacts and addresses are never in it, and a name typed at a failed sign-in
    that is nobody's is not shown: people type passwords there."""
    if not caller.can("desk.view"):  # it names stories and reporters
        raise HTTPException(403, "Your role cannot do this.")
    cursor = _cursor(before)
    lo = day_bounds(from_day)[0] if from_day else None
    hi = day_bounds(to_day)[1] if to_day else None

    def span(at):
        return and_(literal(True) if lo is None else at >= lo, literal(True) if hi is None else at < hi)

    who = aliased(User)
    rows: list[tuple] = []  # (at, source, id to sort by, entry)
    if kind in (None, "stories"):
        for d, item, name in db.execute(
                select(Decision, Item, who.name).join(Item, Item.id == Decision.item_id).join(who, who.id == Decision.user_id)
                .where(span(Decision.created_at), _older(Decision.created_at, DECISION, Decision.id, cursor),
                       Decision.user_id == user_id if user_id else literal(True))
                .order_by(Decision.created_at.desc(), Decision.id.desc()).limit(LOG_PAGE + 1)):
            rows.append((d.created_at, DECISION, d.id, {
                "who": name, "user_id": str(d.user_id), "kind": "stories", "action": f"decision.{d.action}",
                "what": item.slug or item.headline[:120], "item_id": str(item.id), "detail": d.reject_reason or ""}))
    if kind in (None, "stories", "users"):
        about_users = Audit.target_type == "user"
        wanted = {None: literal(True), "users": about_users, "stories": ~about_users}[kind]
        found = db.execute(
            select(Audit, who.name).outerjoin(who, who.id == Audit.actor_id)
            .where(or_(Audit.actor_id.is_not(None), Audit.actor.is_not(None)), ONE_BY_ONE, wanted, span(Audit.created_at),
                   _older(Audit.created_at, AUDIT, Audit.id, cursor), Audit.actor_id == user_id if user_id else literal(True))
            .order_by(Audit.created_at.desc(), Audit.id.desc()).limit(LOG_PAGE + 1)).all()
        names = _targets(db, [a for a, _ in found])
        for a, name in found:
            what, item_id = names.get((a.target_type, a.target_id), ("", None))
            rows.append((a.created_at, AUDIT, a.id, {
                "who": name or ("Owner console" if a.actor else "Someone"), "user_id": str(a.actor_id) if a.actor_id else None,
                "kind": "users" if a.target_type == "user" else "stories", "action": a.action, "what": what,
                "item_id": item_id, "detail": _user_change(a.before, a.after) if a.action == "user.edit" else ""}))
    if kind in (None, "signins"):
        for e, name in db.execute(
                select(LoginEvent, who.name).outerjoin(who, who.id == LoginEvent.user_id)
                .where(span(LoginEvent.at), _older(LoginEvent.at, SIGN_IN, LoginEvent.id, cursor),
                       LoginEvent.user_id == user_id if user_id else literal(True))
                .order_by(LoginEvent.at.desc(), LoginEvent.id.desc()).limit(LOG_PAGE + 1)):
            rows.append((e.at, SIGN_IN, e.id, {
                "who": name or "Unknown username", "user_id": str(e.user_id) if e.user_id else None, "kind": "signins",
                "action": f"signin.{e.result}", "what": "", "item_id": None, "detail": ""}))
    # each list is newest first already; ids compare only inside one source
    rows.sort(key=lambda r: (r[0], r[1], r[2].int if isinstance(r[2], uuid.UUID) else r[2]), reverse=True)
    page = rows[:LOG_PAGE]
    at, source, row_id, _ = page[-1] if page else (None, None, None, None)
    return {"entries": [{"id": f"{s}-{i}", "at": t.isoformat(), **entry} for t, s, i, entry in page],
            "next": f"{at.isoformat()}|{source}|{row_id}" if len(rows) > LOG_PAGE else None}


def _targets(db: Session, audits: list[Audit]) -> dict[tuple[str, str], tuple[str, str | None]]:
    """What each row is about, in words: a story's slug or headline, a person's or reporter's name."""
    ids: dict[str, set[uuid.UUID]] = {}
    for a in audits:
        try:
            ids.setdefault(a.target_type, set()).add(uuid.UUID(a.target_id))
        except ValueError:
            continue
    out: dict[tuple[str, str], tuple[str, str | None]] = {}
    if ids.get("item"):
        for i, slug, headline, into in db.execute(select(Item.id, Item.slug, Item.headline, Item.merged_into).where(Item.id.in_(ids["item"]))):
            out["item", str(i)] = (slug or headline[:120], str(into or i))  # a merged story opens where it went
    if ids.get("story"):
        for i, slug, item_id in db.execute(select(Story.id, Story.slug, Story.item_id).where(Story.id.in_(ids["story"]))):
            out["story", str(i)] = (slug, str(item_id))
    for kind, model in (("user", User), ("reporter", Reporter)):
        if ids.get(kind):
            for i, name in db.execute(select(model.id, model.name).where(model.id.in_(ids[kind]))):
                out[kind, str(i)] = (name, None)
    return out
