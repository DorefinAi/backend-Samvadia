"""Ops status for the Sentry control centre (dev-docs/ops-status-contract.md), pipeline "assignment".

Read-only: every function here only reads. GET /owner/ops/* (app/api/owner.py) serves them.

Stages, in pipeline order, and where each is read from:
    intake   items (received_at, intake_state collecting)
    desk     items.review_state / reviewed_at, decisions (approve, reject) for the day's count
    ftp      items.intake_state uploading / on_ftp / ftp_failed, media on_ftp, ftp_upload jobs
    feed     stories (waiting until the files are on FTP, then ready with published_at)
    octopus  feed_log: a story is collected by the first 200/304 feed fetch at or after its published_at
             (app.stories.collected_at_subquery, the same rule the desk's feed page uses)

A "day" is the IST day. "Waiting" and "stuck" are always now, whatever the day asked for.
not_a_story items (bounces, newsletters; the desk hides them) are left out of the summary; search and the story
trace still find them.
"""
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from sqlalchemy import and_, distinct, func, literal_column, or_, select, union
from sqlalchemy.orm import Session

from app.config import get_settings
from app.jobs import now
from app.models import (
    KV, QUEUES, Decision, FeedLog, Item, Job, Location, LoginEvent, Media, OpsHeartbeat, OpsLog, Story, User,
    UserSession,
)
from app.opslog import redact_text
from app.services.slug import IST
from app.stories import collected_at_subquery

PIPELINE = ("intake", "desk", "ftp", "feed", "octopus")
# Contract 1.2: an item waiting in one stage longer than this many minutes is reported in `stuck`. Change them here.
STUCK_MINUTES = {"intake": 10, "desk": 30, "ftp": 15, "feed": 10, "octopus": 30}
STUCK_MAX = 50
STORIES_LIMIT, STORIES_LIMIT_MAX = 20, 50
LOGINS_MAX = 2000
# Only stories that went live this recently are looked at for "in the feed, not yet collected" (keeps it cheap)
UNCOLLECTED_WINDOW = timedelta(days=2)
SESSIONS_MAX = 2000
HIDDEN_KINDS = ("not_a_story",)
COLLECTED = (200, 304)  # feed_log statuses that prove Octopus has the feed
API, WORKER = "samvadia-api", "samvadia-worker"
MAX_ERROR = 300
IST_SHIFT = literal_column("interval '5 hours 30 minutes'")

SOURCE_LABELS = {"whatsapp": "Received on WhatsApp", "outlook": "Received by email",
                 "portal": "Sent from the reporter portal", "desk": "Typed in by the desk"}
# Failed jobs, by kind (summary.failures), and which stage's `failed` count each feeds
JOB_LABELS = {"ftp_upload": "FTP upload", "ftp_rename": "FTP folder rename",
              "fetch_whatsapp_media": "WhatsApp file download", "fetch_mail_attachment": "Email attachment download",
              "fetch_portal_media": "Portal file download",
              "fetch_mail": "Outlook mailbox poll", "finalize_item": "Slug and intake",
              "purge_storage": "Storage clean-up", "footage_scan": "FTP footage scan", "cleanup": "Clean-up",
              "purge_previews": "Preview clean-up", "footage_previews": "FTP footage previews",
              "desk_media_previews": "Desk file previews"}
STAGE_JOBS = {"intake": ("fetch_whatsapp_media", "fetch_mail_attachment", "fetch_portal_media", "fetch_mail",
                         "finalize_item"),
              "ftp": ("ftp_upload", "ftp_rename")}


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(IST).isoformat() if dt is not None else None


def day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time(0), IST)
    return start, start + timedelta(days=1)


def today() -> date:
    return now().astimezone(IST).date()


def _error_text(value: str | None) -> str | None:
    if not value:
        return None
    return redact_text(value.strip().splitlines()[0] if value.strip() else value)[:MAX_ERROR]


# --- one item's trace -----------------------------------------------------------------------------------------------

@dataclass
class Step:
    stage: str
    label: str
    system: str
    state: str  # done | waiting | failed | skipped
    at: datetime | None = None
    detail: str | None = None
    since: datetime | None = None  # set while the item is actually waiting in this stage (the stuck clock)

    def out(self) -> dict:
        return {"stage": self.stage, "label": self.label, "system": self.system, "state": self.state,
                "at": iso(self.at), "detail": self.detail}


@dataclass
class Trace:
    item: Item
    steps: list[Step]
    state: str = "on_track"
    stuck_at: str | None = None
    stage: str = "intake"
    stuck: list[Step] = field(default_factory=list)


@dataclass
class _Facts:
    """What the trace needs beyond the item row, loaded for many items at once."""
    files: int = 0
    size: int = 0
    failed_files: int = 0
    ftp_files: int = 0
    ftp_at: datetime | None = None
    story: Story | None = None
    collected_at: datetime | None = None
    upload_since: datetime | None = None
    upload_failed_at: datetime | None = None
    reviewer: str | None = None
    merged_into_slug: str | None = None  # review_state merged: the target's slug (or headline, while it has none)


def _load_facts(db: Session, items: list[Item]) -> dict[uuid.UUID, _Facts]:
    ids = [i.id for i in items]
    facts = {i: _Facts() for i in ids}
    if not ids:
        return facts
    on_ftp = Media.state == "on_ftp"
    for item_id, files, size, failed, ftp_files, ftp_at in db.execute(
            select(Media.item_id, func.count(), func.coalesce(func.sum(Media.size_bytes), 0),
                   func.count().filter(Media.state == "failed"), func.count().filter(on_ftp),
                   func.max(Media.updated_at).filter(on_ftp))
            .where(Media.item_id.in_(ids)).group_by(Media.item_id)):
        f = facts[item_id]
        f.files, f.size, f.failed_files, f.ftp_files, f.ftp_at = files, int(size), failed, ftp_files, ftp_at
    # the latest version of each item's story (an UPDATE or KILL is a new feed item that must be collected too)
    latest = (select(Story.item_id, func.max(Story.version).label("version")).where(Story.item_id.in_(ids))
              .group_by(Story.item_id).subquery())
    for story, collected in db.execute(
            select(Story, collected_at_subquery())
            .join(latest, and_(Story.item_id == latest.c.item_id, Story.version == latest.c.version))):
        facts[story.item_id].story, facts[story.item_id].collected_at = story, collected
    keys = [str(i) for i in ids]
    job_item = Job.payload["item_id"].astext
    for key, since in db.execute(
            select(job_item, func.min(Job.created_at))
            .where(Job.type == "ftp_upload", Job.status.in_(("pending", "running")), job_item.in_(keys))
            .group_by(job_item)):
        facts[uuid.UUID(key)].upload_since = since
    for key, at in db.execute(
            select(job_item, func.max(Job.updated_at))
            .where(Job.type == "ftp_upload", Job.status == "failed", job_item.in_(keys)).group_by(job_item)):
        facts[uuid.UUID(key)].upload_failed_at = at
    reviewers = {i.reviewed_by for i in items if i.reviewed_by}
    if reviewers:
        names = dict(db.execute(select(User.id, User.name).where(User.id.in_(reviewers))).all())
        for i in items:
            facts[i.id].reviewer = names.get(i.reviewed_by)
    targets = {i.merged_into for i in items if i.merged_into}
    if targets:
        shown = {t: slug or (headline or "")[:60] or str(t) for t, slug, headline in
                 db.execute(select(Item.id, Item.slug, Item.headline).where(Item.id.in_(targets)))}
        for i in items:
            if i.merged_into:
                facts[i.id].merged_into_slug = shown.get(i.merged_into, str(i.merged_into))
    return facts


def _size(n: int) -> str:
    if n >= 10_000_000:
        return f"{n / 1_000_000:.0f} MB"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f} MB"
    return f"{round(n / 1000)} KB"


def _files_detail(f: _Facts) -> str:
    if not f.files:
        return "no files"
    text = f"{f.files} file{'s' if f.files != 1 else ''}, {_size(f.size)}"
    if f.failed_files:
        text += f", {f.failed_files} failed"
    return text


def _steps(item: Item, f: _Facts) -> list[Step]:
    received = SOURCE_LABELS.get(item.source, "Received")
    intake_system = WORKER if item.source == "outlook" else API
    if item.intake_state == "collecting":
        intake = Step("intake", received, intake_system, "waiting", item.received_at,
                      f"still collecting messages and files; {_files_detail(f)}", since=item.received_at)
    else:
        intake = Step("intake", received, intake_system, "done", item.received_at, _files_detail(f))

    rs, by = item.review_state, (f" by {f.reviewer}" if f.reviewer else "")
    ended = False
    if rs == "approved":
        desk = Step("desk", f"Approved{by}", API, "done", item.reviewed_at)
    elif rs in ("rejected", "duplicate"):
        ended = True
        desk = Step("desk", f"{'Rejected' if rs == 'rejected' else 'Marked duplicate'}{by}", API, "done",
                    item.reviewed_at, item.reject_reason)
    elif rs == "merged":  # part of another story now: that one is reviewed, uploaded and published (merge.py)
        ended = True
        desk = Step("desk", f"Merged into {f.merged_into_slug or item.merged_into}", API, "done", item.updated_at)
    elif rs == "held":
        desk = Step("desk", f"Held{by}", API, "waiting", item.reviewed_at)
    elif rs == "sent_back":
        desk = Step("desk", f"Sent back to the reporter{by}", API, "waiting", item.reviewed_at)
    elif item.kind in HIDDEN_KINDS:
        ended = True
        desk = Step("desk", "Sorted as not a story (hidden from the desk)", API, "skipped")
    elif item.intake_state == "collecting":
        desk = Step("desk", "Waiting for the desk", API, "waiting")  # not in the desk's list until intake ends
    else:
        since = item.reviewed_at or item.received_at  # reviewed_at: reopened since
        note = _error_text(item.intake_note) if item.intake_state == "needs_desk" else None
        desk = Step("desk", "Waiting for the desk", API, "waiting", since, note, since=since)

    st = item.intake_state
    if rs == "merged":
        ftp = Step("ftp", "Files moved to the story it was merged into", WORKER, "skipped")
    elif st == "on_ftp":
        folder = item.ftp_folder or item.slug or ""
        ftp = Step("ftp", "Files on FTP" if f.ftp_files else "Nothing to upload", WORKER, "done", f.ftp_at,
                   f"{folder}, {f.ftp_files} file{'s' if f.ftp_files != 1 else ''}" if f.ftp_files else None)
    elif st == "ftp_failed":
        ftp = Step("ftp", "FTP upload failed", WORKER, "failed", f.upload_failed_at or item.updated_at,
                   _error_text(item.intake_note))
    elif st == "uploading":
        since = f.upload_since or item.updated_at
        ftp = Step("ftp", "Uploading to FTP", WORKER, "waiting", since, item.ftp_folder, since=since)
    elif st == "needs_desk":
        ftp = Step("ftp", "Waiting for a slug", WORKER, "waiting")
    else:
        ftp = Step("ftp", "Not started", WORKER, "waiting")

    story = f.story
    if ended:
        feed = Step("feed", "Not sent to the feed", API, "skipped")
        octopus = Step("octopus", "Not sent to Octopus", API, "skipped")
    elif story is None:
        feed = Step("feed", "Not in the feed yet", API, "waiting")
        octopus = Step("octopus", "Not in the feed yet", API, "waiting")
    elif story.state == "waiting":
        feed = Step("feed", "Approved, waiting for the files on FTP", API, "waiting", story.created_at,
                    f"{story.kind} v{story.version}", since=story.created_at)
        octopus = Step("octopus", "Not in the feed yet", API, "waiting")
    else:
        feed = Step("feed", "In the RSS feed", API, "done", story.published_at, f"{story.kind} v{story.version}")
        if f.collected_at is not None:
            octopus = Step("octopus", "Collected by Octopus", API, "done", f.collected_at)
        elif not get_settings().feed_secret:  # no feed to collect from: not waiting on Octopus, never stuck
            octopus = Step("octopus", "Octopus is not configured", API, "waiting", story.published_at)
        else:
            octopus = Step("octopus", "Waiting for Octopus to collect it", API, "waiting", story.published_at,
                           since=story.published_at)
    return [intake, desk, ftp, feed, octopus]


def fair_stuck(rows: list[dict]) -> list[dict]:
    """At most STUCK_MAX of the stuck rows, oldest first. Every stage gets its share before the oldest rows take what
    is left, so a long backlog in one stage never hides a stuck item in another (contract 1.2)."""
    rows = sorted(rows, key=lambda r: r["since"])
    stages = {r["stage"] for r in rows}
    if len(rows) <= STUCK_MAX:
        return rows
    share, taken, picked = STUCK_MAX // len(stages), dict.fromkeys(stages, 0), set()
    for i, r in enumerate(rows):
        if taken[r["stage"]] < share:
            taken[r["stage"]] += 1
            picked.add(i)
    for i in range(len(rows)):
        if len(picked) >= STUCK_MAX:
            break
        picked.add(i)
    return [rows[i] for i in sorted(picked)]


def _limit(stage: str) -> timedelta:
    return timedelta(minutes=STUCK_MINUTES[stage])


def trace(item: Item, f: _Facts, at: datetime) -> Trace:
    steps = _steps(item, f)
    t = Trace(item, steps)
    t.stuck = [s for s in steps if s.state == "waiting" and s.since is not None and at - s.since > _limit(s.stage)]
    failed = next((s for s in steps if s.state == "failed"), None)
    if failed:
        t.state, t.stage = "failed", failed.stage
    elif t.stuck:
        t.state, t.stuck_at = "stuck", t.stuck[0].stage
        t.stage = t.stuck_at
    elif all(s.state in ("done", "skipped") for s in steps):
        t.state = "done"
        t.stage = [s for s in steps if s.state == "done"][-1].stage
    else:
        active = next((s for s in steps if s.state == "waiting" and s.since is not None), None)
        t.stage = (active or next(s for s in steps if s.state == "waiting")).stage
    return t


def traces(db: Session, items: list[Item], at: datetime) -> list[Trace]:
    facts = _load_facts(db, items)
    return [trace(i, facts[i.id], at) for i in items]


def _city(db: Session, item: Item) -> str | None:
    code = item.city_code or (item.reporter.city_code if item.reporter else None) or item.district_code
    if item.district is not None and (code is None or code == item.district_code):
        return item.district.name
    loc = db.get(Location, code) if code else None
    return loc.name if loc else code


# --- GET /owner/ops/story/{slug} ------------------------------------------------------------------------------------

def find_item(db: Session, slug: str) -> Item | None:
    """Several items can share a slug (one slug, one FTP folder): the newest one received. Any letter case. A story with
    no slug yet is asked for by its id."""
    try:
        return db.get(Item, uuid.UUID(slug))
    except ValueError:
        pass
    return db.scalar(select(Item).where(func.lower(Item.slug) == slug.lower())
                     .order_by(Item.received_at.desc(), Item.id.desc()).limit(1))


def story_detail(db: Session, item: Item) -> dict:
    t = traces(db, [item], now())[0]
    reporter = item.reporter.name if item.reporter else item.sender_name
    return {"id": str(item.id), "slug": item.slug, "headline": item.headline, "reporter": reporter or None, "city": _city(db, item),
            "source": item.source, "state": t.state, "stuckAt": t.stuck_at, "steps": [s.out() for s in t.steps]}


# --- GET /owner/ops/stories -----------------------------------------------------------------------------------------

def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def search(db: Session, q: str | None, day: date | None, limit: int) -> dict:
    """day None: every day still stored (date=all)."""
    stmt = select(Item)
    if day is not None:
        start, end = day_bounds(day)
        stmt = stmt.where(Item.received_at >= start, Item.received_at < end)
    if q:
        like = _like(q)
        stmt = stmt.where(or_(Item.slug.ilike(like, escape="\\"), Item.headline.ilike(like, escape="\\")))
    items = db.scalars(stmt.order_by(Item.received_at.desc(), Item.id.desc()).limit(limit)).all()
    return {"items": [{"id": str(t.item.id), "slug": t.item.slug, "headline": t.item.headline, "receivedAt": iso(t.item.received_at),
                       "stage": t.stage, "state": t.state} for t in traces(db, items, now())]}


# --- GET /owner/ops/summary -----------------------------------------------------------------------------------------

def _shown():
    return Item.kind.notin_(HIDDEN_KINDS)


def _in_progress(db: Session) -> list[Item]:
    """Every item that is waiting somewhere now: the only ones that can count as waiting or stuck."""
    parts = [
        select(Item.id).where(or_(Item.intake_state.in_(("collecting", "uploading")), Item.review_state == "pending")),
        select(Story.item_id).where(Story.state == "waiting"),
    ]
    if get_settings().feed_secret:  # Octopus not configured: nothing waits on it
        last_collect = select(func.max(FeedLog.at)).where(FeedLog.status.in_(COLLECTED)).scalar_subquery()
        parts.append(select(Story.item_id).where(
            Story.state == "ready", Story.published_at >= now() - UNCOLLECTED_WINDOW,
            or_(last_collect.is_(None), Story.published_at > last_collect)))
    ids = union(*parts).subquery()
    return db.scalars(select(Item).where(Item.id.in_(select(ids.c[0])), _shown())).all()


def _failed_jobs(db: Session, start: datetime, end: datetime) -> dict[str, int]:
    return dict(db.execute(select(Job.type, func.count()).where(
        Job.status == "failed", Job.updated_at >= start, Job.updated_at < end).group_by(Job.type)).all())


def _last_collect_before(db: Session, at: datetime) -> datetime | None:
    return db.scalar(select(func.max(FeedLog.at)).where(FeedLog.status.in_(COLLECTED), FeedLog.at < at))


def _counts(db: Session, start: datetime, end: datetime) -> dict:
    day_items = and_(Item.received_at >= start, Item.received_at < end, _shown())
    by_source = dict(db.execute(select(Item.source, func.count()).where(day_items).group_by(Item.source)).all())
    decided = dict(db.execute(
        select(Decision.action, func.count(distinct(Decision.item_id)))
        .where(Decision.action.in_(("approve", "reject")), Decision.created_at >= start, Decision.created_at < end)
        .group_by(Decision.action)).all())
    # an item's upload is done when its last file reached FTP (rows before `start` cannot be that last file)
    uploaded = (select(Media.item_id).where(Media.state == "on_ftp", Media.updated_at >= start)
                .group_by(Media.item_id).having(func.max(Media.updated_at) < end).subquery())
    in_feed = db.scalar(select(func.count()).select_from(Story).where(
        Story.state == "ready", Story.published_at >= start, Story.published_at < end))
    # a story's first collection falls on the day exactly when it went live after the last collection before the
    # day started and no later than the last collection before the day ended
    before, until = _last_collect_before(db, start), _last_collect_before(db, end)
    collected = 0
    if until is not None:
        cond = [Story.state == "ready", Story.published_at <= until]
        if before is not None:
            cond.append(Story.published_at > before)
        collected = db.scalar(select(func.count()).select_from(Story).where(*cond))
    minutes = db.scalar(
        select(func.percentile_cont(0.5).within_group(
            func.extract("epoch", Story.published_at - Item.received_at) / 60))
        .select_from(Story).join(Item, Item.id == Story.item_id)
        .where(Story.kind == "original", Story.state == "ready", Story.published_at >= start,
               Story.published_at < end))
    return {"stories_in": sum(by_source.values()), "by_source": by_source,
            "approved": decided.get("approve", 0), "rejected": decided.get("reject", 0),
            "uploaded": db.scalar(select(func.count()).select_from(uploaded)), "in_feed": in_feed,
            "collected": collected, "median": round(float(minutes)) if minutes is not None else None}


def _hourly(db: Session, start: datetime, end: datetime) -> list[dict]:
    def by_hour(col, *where) -> dict[int, int]:
        hour = func.extract("hour", func.timezone("UTC", col) + IST_SHIFT)
        return {int(h): n for h, n in db.execute(select(hour, func.count()).where(col >= start, col < end, *where)
                                                 .group_by(hour)).all()}
    stories = by_hour(Item.received_at, _shown())
    errors = by_hour(OpsLog.at, OpsLog.level == "error")
    return [{"hour": h, "storiesIn": stories.get(h, 0), "errors": errors.get(h, 0)} for h in range(24)]


def _check(id_: str, label: str, ok_at: datetime | None, error_at: datetime | None, error: str | None,
           detail: str | None = None, configured: bool = True) -> dict:
    """ok: null when never checked (or not set up), else whether the latest result was good."""
    if not configured or (ok_at is None and error_at is None):
        ok = None
    elif error_at is None:
        ok = True
    elif ok_at is None:
        ok = False
    else:
        ok = ok_at >= error_at
    return {"id": id_, "label": label, "ok": ok, "lastOkAt": iso(ok_at),
            "lastError": _error_text(error) if error_at is not None else None, "detail": detail}


def _last_job_error(db: Session, types: tuple[str, ...]) -> tuple[datetime | None, str | None]:
    """The newest failed job, or retry of a job that raised (attempts >= 1 with an error), of these types."""
    row = db.execute(select(Job.updated_at, Job.last_error).where(
        Job.type.in_(types), Job.last_error.isnot(None),
        or_(Job.status == "failed", and_(Job.status == "pending", Job.attempts >= 1)))
        .order_by(Job.updated_at.desc()).limit(1)).first()
    return (row[0], row[1]) if row else (None, None)


def _checks(db: Session, at: datetime) -> list[dict]:
    s = get_settings()
    checks = [{"id": "db", "label": "Database", "ok": True, "lastOkAt": iso(at), "lastError": None, "detail": None}]

    ftp_ok = db.scalar(select(func.max(Media.updated_at)).where(Media.state == "on_ftp"))
    ftp_err_at, ftp_err = _last_job_error(db, STAGE_JOBS["ftp"])
    checks.append(_check("ftp", "FTP uploads", ftp_ok, ftp_err_at, ftp_err,
                         None if s.ftp_host else "FTP_HOST is not set: uploads wait", configured=bool(s.ftp_host)))

    mail_ok = db.scalar(select(func.max(Job.updated_at)).where(Job.type == "fetch_mail", Job.status == "done"))
    mail_err_at, mail_err = _last_job_error(db, ("fetch_mail",))
    retry = db.get(KV, "mail_retry")
    retrying = len(retry.value) if retry and isinstance(retry.value, dict) else 0
    mail_detail = (f"{retrying} email(s) waiting to be fetched again" if retrying else None) if s.mail_enabled \
        else "Outlook is not set up"
    checks.append(_check("outlook", "Outlook mailbox", mail_ok, mail_err_at, mail_err, mail_detail,
                         configured=s.mail_enabled))

    wa_ok = db.scalar(select(func.max(Item.last_message_at)).where(Item.source == "whatsapp"))
    wa_err_at, wa_err = _last_job_error(db, ("fetch_whatsapp_media",))
    checks.append(_check("whatsapp", "WhatsApp messages", wa_ok, wa_err_at, wa_err,
                         None if s.whatsapp_enabled else "WhatsApp is not set up", configured=s.whatsapp_enabled))

    octo_ok = db.scalar(select(func.max(FeedLog.at)).where(FeedLog.status.in_(COLLECTED)))
    refused = db.scalar(select(func.count()).select_from(FeedLog).where(
        FeedLog.status == 404, FeedLog.at >= at - timedelta(hours=24)))
    octo_detail = (f"{refused} refused feed request(s) in 24 h" if refused else None) if s.feed_secret \
        else "The feed is off (FEED_SECRET is not set)"
    checks.append(_check("octopus", "Octopus feed fetch", octo_ok, None, None, octo_detail,
                         configured=bool(s.feed_secret)))
    return checks


def _queues(db: Session, start: datetime, end: datetime, at: datetime) -> list[dict]:
    live = {(q, st): (n, oldest) for q, st, n, oldest in db.execute(
        select(Job.queue, Job.status, func.count(), func.min(Job.created_at))
        .where(Job.status.in_(("pending", "running"))).group_by(Job.queue, Job.status))}
    failed = dict(db.execute(select(Job.queue, func.count()).where(
        Job.status == "failed", Job.updated_at >= start, Job.updated_at < end).group_by(Job.queue)).all())
    out = []
    for q in QUEUES:
        pending, oldest = live.get((q, "pending"), (0, None))
        out.append({"name": q, "pending": pending, "running": live.get((q, "running"), (0, None))[0],
                    "failed": failed.get(q, 0),
                    "oldestPendingSec": max(0, int((at - oldest).total_seconds())) if oldest else None})
    return out


def summary(db: Session, day: date) -> dict:
    at = now()
    start, end = day_bounds(day)
    counts = _counts(db, start, end)
    failed_jobs = _failed_jobs(db, start, end)
    current = traces(db, _in_progress(db), at)

    waiting: dict[str, list[datetime]] = {s: [] for s in PIPELINE}
    for t in current:
        for step in t.steps:
            if step.state == "waiting" and step.since is not None:
                waiting[step.stage].append(step.since)
    waiting["intake"] = []  # contract 1.1: intake has no waiting count (its stuck items are still reported)

    s = get_settings()
    parked = dict(db.execute(select(Item.review_state, func.count()).where(
        Item.review_state.in_(("held", "sent_back")), _shown()).group_by(Item.review_state)).all())
    desk_note = ", ".join(f"{n} {label}" for key, label in (("held", "held"), ("sent_back", "sent back to reporters"))
                          if (n := parked.get(key, 0))) or None
    notes = {
        "intake": None if (s.mail_enabled or s.whatsapp_enabled) else "Outlook and WhatsApp are not set up",
        "desk": desk_note,
        "ftp": None if s.ftp_host else "FTP_HOST is not set: uploads wait",
        "feed": None,
        "octopus": None if s.feed_secret else "Octopus is not configured (FEED_SECRET is not set)",
    }
    stage_count = {"intake": counts["stories_in"], "desk": counts["approved"] + counts["rejected"],
                   "ftp": counts["uploaded"], "feed": counts["in_feed"], "octopus": counts["collected"]}
    stuck = []
    for t in current:
        if t.stuck:
            step = t.stuck[0]
            stuck.append({"id": str(t.item.id), "slug": t.item.slug, "headline": t.item.headline, "stage": step.stage,
                          "since": step.since, "minutes": int((at - step.since).total_seconds() // 60)})
    # Contract 1.2: `stuck` on a stage is the true number, however many of them fit in the capped list below
    stuck_count = Counter(row["stage"] for row in stuck)
    stages = [{"id": st, "count": stage_count[st], "waiting": len(waiting[st]),
               "oldestWaitingAt": iso(min(waiting[st])) if waiting[st] else None, "stuck": stuck_count[st],
               "failed": sum(failed_jobs.get(j, 0) for j in STAGE_JOBS.get(st, ())), "note": notes[st]}
              for st in PIPELINE]
    stuck = fair_stuck(stuck)
    for row in stuck:
        row["since"] = iso(row["since"])

    failures = sorted(({"label": JOB_LABELS.get(t, t), "count": n} for t, n in failed_jobs.items() if n),
                      key=lambda r: (-r["count"], r["label"]))
    beats = db.scalars(select(OpsHeartbeat).order_by(OpsHeartbeat.process)).all()
    src = counts["by_source"]
    return {
        "generatedAt": iso(at),
        "date": day.isoformat(),
        "phase": None,
        "processes": [{"process": b.process, "system": b.system, "host": b.host, "startedAt": iso(b.started_at),
                       "beatAt": iso(b.beat_at)} for b in beats],
        "checks": _checks(db, at),
        "stages": stages,
        "flow": {"storiesIn": counts["stories_in"],
                 "bySource": {"portal": src.get("portal", 0), "outlook": src.get("outlook", 0),
                              "whatsapp": src.get("whatsapp", 0), "share": 0},
                 "approved": counts["approved"], "rejected": counts["rejected"],
                 "inFeed": counts["in_feed"], "collected": counts["collected"],
                 "medianMinutesToFeed": counts["median"], "posts": 0, "recalled": 0},
        "hourly": _hourly(db, start, end),
        "stuck": stuck,
        "failures": failures,
        "queues": _queues(db, start, end, at),
        "brain": _brain_switches(),
    }


def _brain_switches() -> dict:
    """The brain's switches (all off in phase 1) and the prompt version, so the console shows what is on."""
    from app.brain.prompt import PROMPT_VERSION
    s = get_settings()
    return {"promptVersion": PROMPT_VERSION,
            "switches": {"BRAIN_ASSIST_ENABLED": s.brain_assist_enabled,
                         "BRAIN_TAGS_UI_ENABLED": s.brain_tags_ui_enabled,
                         "PORTAL_PULL_ENABLED": s.portal_pull_enabled,
                         "BRAIN_TRAINING_ENABLED": s.brain_training_enabled,
                         "LAYER2_PRODUCER_MEMORY_ENABLED": s.layer2_producer_memory_enabled,
                         "LAYER3_PAST_EXAMPLES_ENABLED": s.layer3_past_examples_enabled,
                         "EDITORIAL_BRAIN_ENABLED": s.editorial_brain_enabled}}


# --- GET /owner/ops/logins ------------------------------------------------------------------------------------------

def _app_for_role(role: str | None) -> str:
    return "reporter-portal" if role == "reporter" else "assignment-desk"


def logins(db: Session, day: date) -> dict:
    start, end = day_bounds(day)
    in_day = (LoginEvent.at >= start, LoginEvent.at < end)
    ok, failed = db.execute(select(func.count().filter(LoginEvent.result == "success"),
                                   func.count().filter(LoginEvent.result != "success")).where(*in_day)).one()
    totals = {"success": ok, "failed": failed}

    def newest(*where, limit: int):
        return db.execute(
            select(LoginEvent, User.name, User.role).outerjoin(User, User.id == LoginEvent.user_id)
            .where(*in_day, *where).order_by(LoginEvent.at.desc(), LoginEvent.id.desc()).limit(limit)).all()
    # Over the cap: every success of the day first (they are few), then the newest failures
    rows = newest(LoginEvent.result == "success", limit=LOGINS_MAX)
    if len(rows) < LOGINS_MAX:
        rows += newest(LoginEvent.result != "success", limit=LOGINS_MAX - len(rows))
    rows.sort(key=lambda r: (r[0].at, r[0].id), reverse=True)
    events = [{"id": str(e.id), "at": iso(e.at), "app": e.app, "user": e.username, "name": name, "role": role,
               "ip": e.ip, "userAgent": e.user_agent, "result": e.result} for e, name, role in rows]
    at = now()
    sessions = db.execute(
        select(UserSession.created_at, User.username, User.role, LoginEvent.ip)
        .join(User, User.id == UserSession.user_id)
        .outerjoin(LoginEvent, LoginEvent.session_id == UserSession.id)
        .where(UserSession.expires_at > at)
        .order_by(UserSession.created_at.desc()).limit(SESSIONS_MAX)).all()
    # lastSeen: sessions do not record later requests, so it is unknown (null)
    active = [{"app": _app_for_role(role), "user": username, "since": iso(created), "lastSeen": None, "ip": ip}
              for created, username, role, ip in sessions]
    return {"events": events, "activeSessions": active, "totals": totals,
            "truncated": totals["success"] + totals["failed"] > len(events)}

