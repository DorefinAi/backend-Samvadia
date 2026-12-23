"""A small Postgres job queue (the jobs table), shared by the API and the worker.

Why not a library: this is ~100 lines, needs no extra service, and works through
Supabase's session pooler. Retries: 10 s, 60 s, 5 min, then the job is `failed`
with the error kept on the row and the task's on_failure hook called.
"""
import contextvars
import logging
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db import session_scope
from app.models import Item, Job, Media

log = logging.getLogger("jobs")
BACKOFF_SECONDS = [10, 60, 300]
# default: metadata and database work · media: downloads, FTP · previews: thumbnails and 480p clips of FTP footage
# (minutes of ffmpeg each, kept apart so they never delay an intake download or FTP upload)
# gpu / cloud: AI steps (box first, API fallback)
# portal_media: reporters' portal files from Cloudflare R2 (up to 5 GB each), in a loop of their own so a long download
# never holds up WhatsApp, mail or the FTP uploads
QUEUE_FOR = {
    "fetch_whatsapp_media": "media", "fetch_mail_attachment": "media", "fetch_portal_media": "portal_media",
    "ftp_upload": "media",
    "ftp_rename": "media", "portal_move": "media", "purge_storage": "media", "purge_previews": "media",
    "footage_previews": "previews",
    "desk_media_previews": "previews",  # a file the desk attached: its thumbnail/preview (minutes of ffmpeg for a video)
    "duplicate_check": "checks",
    "brain_embed": "gpu",
}
ALL_QUEUES = ["default", "media", "previews", "gpu", "cloud", "checks", "portal_media"]
STALE_AFTER = timedelta(minutes=30)
# The job this thread is running (run_one sets it), for heartbeat() and current_job_started()
_current: contextvars.ContextVar[tuple[int, datetime] | None] = contextvars.ContextVar("current_job", default=None)


class RetryLater(Exception):
    """Not ready yet (e.g. files still downloading). Reschedules without using up an attempt."""

    def __init__(self, seconds: int = 15, reason: str = ""):
        super().__init__(reason)
        self.seconds = seconds


class GiveUp(Exception):
    """Can never work (e.g. a file over the size limit). Fails the job now, without the retries."""


def now() -> datetime:
    return datetime.now(timezone.utc)


def enqueue(db: Session, type_: str, payload: dict, *, delay: float = 0, dedupe_key: str | None = None,
            max_attempts: int = 4, queue: str | None = None) -> None:
    """Add a job in the caller's transaction. With dedupe_key, a second pending copy is skipped."""
    stmt = insert(Job).values(
        type=type_, queue=queue or QUEUE_FOR.get(type_, "default"), payload=payload,
        run_after=now() + timedelta(seconds=delay),
        dedupe_key=dedupe_key, max_attempts=max_attempts,
    )
    if dedupe_key:
        stmt = stmt.on_conflict_do_nothing(index_elements=["dedupe_key"], index_where=text("status IN ('pending', 'running')"))
    db.execute(stmt)


def _claim(queues: list[str]) -> Job | None:
    with session_scope() as db:
        job_id = db.execute(text("""
            UPDATE jobs SET status = 'running', locked_at = now(), attempts = attempts + 1, updated_at = now()
            WHERE id = (
                SELECT id FROM jobs WHERE status = 'pending' AND run_after <= now() AND queue = ANY(:queues)
                ORDER BY run_after, id FOR UPDATE SKIP LOCKED LIMIT 1
            )
            RETURNING id
        """), {"queues": queues}).scalar()
        return db.get(Job, job_id) if job_id else None


def _finish(job_id: int, **values) -> None:
    with session_scope() as db:
        db.execute(update(Job).where(Job.id == job_id).values(**values))


def heartbeat() -> None:
    """A long job says it is alive: locked_at moves to now, so reset_stale (STALE_AFTER) never hands a job that is
    still running to another worker. Its own short transaction; a no-op outside a job."""
    job = _current.get()
    if job is not None:
        with session_scope() as db:
            db.execute(update(Job).where(Job.id == job[0], Job.status == "running").values(locked_at=now()))


def current_job_started() -> datetime | None:
    """When the running job was first queued (jobs.created_at): how long a retrying job has been trying."""
    job = _current.get()
    return job[1] if job else None


def story_ids(payload: dict) -> dict:
    """extra= for a job's log lines (ops_log slug / item_id): the story the payload names, directly (item_id) or
    through one of its files (media_id). Only called when a job fails; never raises."""
    item_id = payload.get("item_id") if isinstance(payload, dict) else None
    try:
        with session_scope() as db:
            if not item_id and payload.get("media_id"):
                item_id = db.scalar(select(Media.item_id).where(Media.id == uuid.UUID(str(payload["media_id"]))))
            if not item_id:
                return {}
            slug = db.scalar(select(Item.slug).where(Item.id == uuid.UUID(str(item_id))))
            return {"item_id": str(item_id), "slug": slug}
    except Exception:
        return {"item_id": str(item_id)} if item_id else {}


def run_one(queues: list[str] | None = None) -> bool:
    """Run the next due job from these queues. Returns False when there was nothing to do."""
    from app.tasks import HANDLERS  # late import: tasks import this module

    job = _claim(queues or ALL_QUEUES)
    if job is None:
        return False
    handler, on_failure = HANDLERS[job.type]
    token = _current.set((job.id, job.created_at))
    try:
        with session_scope() as db:
            handler(db, job.payload)
        _finish(job.id, status="done", last_error=None)
    except RetryLater as e:
        _finish(job.id, status="pending", attempts=job.attempts - 1, last_error=str(e) or None,
                run_after=now() + timedelta(seconds=e.seconds))
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        ids = story_ids(job.payload)
        log.warning("job %s %s attempt %s failed: %s", job.id, job.type, job.attempts, error, extra=ids)
        if job.attempts < job.max_attempts and not isinstance(e, GiveUp):
            wait = BACKOFF_SECONDS[min(job.attempts - 1, len(BACKOFF_SECONDS) - 1)]
            _finish(job.id, status="pending", last_error=error, run_after=now() + timedelta(seconds=wait))
        else:
            _finish(job.id, status="failed", last_error=error + "\n" + traceback.format_exc()[-2000:])
            if on_failure:
                try:
                    with session_scope() as db:
                        on_failure(db, job.payload, error)
                except Exception:
                    log.exception("on_failure for job %s failed", job.id, extra=ids)
    finally:
        _current.reset(token)
    return True


def reset_stale() -> None:
    """A worker that died mid-job leaves it 'running'; put it back in the queue."""
    with session_scope() as db:
        db.execute(update(Job).where(Job.status == "running", Job.locked_at < now() - STALE_AFTER)
                   .values(status="pending", run_after=now()))


class Stop:
    """Set by SIGTERM: Render sends it on every deploy. The loop finishes the job in hand, then exits."""
    requested = False


_loop_ticks: dict[int, float] = {}  # thread id -> when its work_forever last came round (time.monotonic)


def loop_quiet_for(thread_id: int | None) -> float | None:
    """Seconds since that thread's work_forever last came round (a job it is busy with counts); None: no such loop."""
    tick = _loop_ticks.get(thread_id) if thread_id is not None else None
    return None if tick is None else time.monotonic() - tick


def work_forever(periodic: list[tuple[float, callable]], queues: list[str], idle_sleep: float = 1.0) -> None:
    """Worker main loop. periodic: [(every_seconds, fn)], each fn runs in the loop when due."""
    last_run = {fn: 0.0 for _, fn in periodic}
    while not Stop.requested:
        _loop_ticks[threading.get_ident()] = time.monotonic()
        for every, fn in periodic:
            if time.monotonic() - last_run[fn] >= every:
                last_run[fn] = time.monotonic()
                try:
                    fn()
                except Exception:
                    log.exception("periodic %s failed", fn.__name__)
        try:
            busy = run_one(queues)
        except Exception:
            log.exception("worker loop error")
            busy = False
        if not busy:
            time.sleep(idle_sleep)
