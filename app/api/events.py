"""GET /events?app=desk|reporter: Server-Sent Events.

One poller per API process reads new rows from the events table every second and hands them
to every open stream, so 50 open browsers cost one query a second, not fifty.
The browser opens the stream with EventSource (withCredentials). On reconnect it sends
Last-Event-ID and we replay what it missed (the table keeps 24 hours).
Desk streams also carry `presence` and `activity` (app/live.py): no id, never in the table, never replayed.
"""
import asyncio
import json
import logging
import time

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select, text
from starlette.concurrency import run_in_threadpool

from app import live
from app.config import get_settings
from app.db import SessionLocal
from app.models import Event
from app.security import ANY_DESK_PAGE, load_caller

log = logging.getLogger(__name__)
router = APIRouter(tags=["live updates"])
POLL_SECONDS = 1.0
PING_SECONDS = 25.0
FETCH_MAX = 500  # events read at once
RECHECK_SECONDS = 15.0  # how often an open stream re-checks the session and permissions


class Hub:
    def __init__(self):
        self.subscribers: set[asyncio.Queue] = set()
        self.last_id: int | None = None
        self.task: asyncio.Task | None = None

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=1001)  # 1000 stories and one wake-up (live.Listener.wake)
        self.subscribers.add(queue)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._poll())
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self.subscribers.discard(queue)

    async def _poll(self) -> None:
        if self.last_id is None:
            self.last_id = await run_in_threadpool(_latest_id)
        while self.subscribers:
            try:
                rows = await run_in_threadpool(_fetch, None, self.last_id)
            except Exception:
                rows = []  # database blip: try again next tick
            for row in rows:
                self.last_id = row["id"]
                for queue in list(self.subscribers):
                    if not queue.full():
                        queue.put_nowait(row)
            await asyncio.sleep(POLL_SECONDS)


hub = Hub()


def _fetch(app: str | None, after: int) -> list[dict]:
    with SessionLocal() as db:
        q = select(Event).where(Event.id > after)
        if app:
            q = q.where(Event.app == app)
        return [{"id": e.id, "app": e.app, "type": e.type, "payload": e.payload}
                for e in db.scalars(q.order_by(Event.id).limit(FETCH_MAX))]


def _before(seconds: int) -> int:
    """The id just before the first event of the last `seconds`."""
    with SessionLocal() as db:
        first = db.scalar(select(func.min(Event.id)).where(Event.created_at >= func.now() - text(":s * interval '1 second'").bindparams(s=seconds)))
        return first - 1 if first is not None else db.scalar(select(func.coalesce(func.max(Event.id), 0)))


def _latest_id() -> int:
    with SessionLocal() as db:
        return db.scalar(select(func.coalesce(func.max(Event.id), 0)))


@router.get("/events")
async def stream(request: Request, app: str = Query(..., pattern="^(desk|reporter)$"),
                 recent: int = Query(0, ge=0, le=120)):
    """recent: on a first connection, also send the events of the last so many seconds: whatever happened while the page
    was reading its list, so it need not read the list twice."""
    # Own short session: a stream stays open for hours and must not hold a pooled connection.
    def auth():
        with SessionLocal() as db:
            return load_caller(db, request)

    def may_listen(c) -> bool:
        if app == "desk":
            return c.can("desk.view") and c.can_open(ANY_DESK_PAGE)
        return c.reporter is not None

    people: live.Listener | None = None  # live people, desk streams only

    def still_allowed() -> bool:
        """Re-read the session and permissions: a disabled user, a deleted session or a removed permission ends
        the stream. A database blip does not."""
        try:
            c = auth()
            if people is not None:
                people.may_watch = c.can("page.live")
            return may_listen(c)
        except HTTPException:
            return False
        except Exception:
            return True

    caller = await run_in_threadpool(auth)
    if app == "desk" and not may_listen(caller):
        raise HTTPException(403, "Your role cannot see the desk.")
    if app == "reporter" and not may_listen(caller):
        raise HTTPException(403, "This login is not linked to a reporter.")
    reporter_id = str(caller.reporter.id) if caller.reporter else None
    header = request.headers.get("Last-Event-ID", "")

    def visible(row: dict) -> bool:
        if row["app"] != app:
            return False
        return app != "reporter" or row["payload"].get("reporter_id") == reporter_id  # only their own stories

    def frame(row: dict) -> str:
        return f"id: {row['id']}\nevent: {row['type']}\ndata: {json.dumps(row['payload'], ensure_ascii=False)}\n\n"

    def live_frames() -> list[str]:
        """Extra to the stories: when it fails, the stream goes on without it."""
        nonlocal people
        try:
            return people.frames() if people is not None else []
        except Exception:
            log.exception("live people: left out of one stream")
            people.close()
            people = None
            return []

    async def gen():
        nonlocal people
        queue = hub.subscribe()
        try:
            yield "retry: 3000\n\n"
            seen = 0
            after = int(header) if header.isdigit() else await run_in_threadpool(_before, recent) if recent else None
            if after is not None:  # replay what this browser missed
                while rows := await run_in_threadpool(_fetch, app, after):
                    for row in rows:
                        seen = row["id"]
                        if visible(row):
                            yield frame(row)
                    if len(rows) < FETCH_MAX or header.isdigit():
                        break  # all of it; after a break the desk reads its whole list again anyway
                    after = seen
            if app == "desk" and get_settings().live_people:
                try:
                    people = live.board.listen(queue, str(caller.user.id), caller.can("page.live"))
                except Exception:
                    log.exception("live people: left out of one stream")
            for part in live_frames():
                yield part
            checked = pinged = time.monotonic()
            while not await request.is_disconnected():
                try:
                    row = await asyncio.wait_for(queue.get(), timeout=min(PING_SECONDS, RECHECK_SECONDS))
                except asyncio.TimeoutError:
                    row = None  # and None from the queue: only live people changed
                t = time.monotonic()
                if t - checked >= RECHECK_SECONDS:
                    checked = t
                    if not await run_in_threadpool(still_allowed):
                        return  # signed out or no longer allowed: close; the browser's retry then gets 401/403
                for part in live_frames():
                    yield part
                if row is None:
                    if t - pinged >= PING_SECONDS:
                        pinged = t
                        yield ": ping\n\n"
                    continue
                if row["id"] > seen and visible(row):
                    yield frame(row)
        finally:
            hub.unsubscribe(queue)
            if people is not None:
                people.close()

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
