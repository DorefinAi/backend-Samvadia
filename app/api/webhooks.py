"""WhatsApp Cloud API webhook. Meta calls this; nothing here trusts a request before the signature check.

Nothing missed (owner, 2 Dec 2026): each message of a delivery is stored in its own savepoint. One that fails is kept
in intake_failures (app/services/missed.py) and retried, so it never takes the rest of the delivery down with it.
Only a failure of the whole request (the database down) answers 500, and then Meta sends the delivery again.
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.config import get_settings
from app.db import session_scope
from app.events import item_changed
from app.intake import add_media, add_message, find_reporter, record_fetch, schedule_finalize
from app.jobs import enqueue
from app.models import KV, Item, Message
from app.services import message_edits, missed, whatsapp

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
log = logging.getLogger("webhooks")

# The newsroom's replies (smb_message_echoes) and their ticks
ECHO_LOOKBACK = timedelta(hours=24)  # a reply joins the reporter's story with a message within this time of it
ECHO_CLOCK_SLACK = timedelta(minutes=2)  # a story "started after the reply" only beyond this (phone clocks differ)
MAX_MERGE_HOPS = 5
PENDING_TICK_PREFIX = "wa_tick:"  # kv: a tick that came before its reply, until the reply comes
PENDING_TICK_HOURS = 6  # tasks.cleanup drops older ones (a reply never stored: no story for it)


@router.get("/whatsapp", response_class=PlainTextResponse)
def verify(mode: str = Query("", alias="hub.mode"), token: str = Query("", alias="hub.verify_token"),
           challenge: str = Query("", alias="hub.challenge")):
    """Meta's one-time check when the webhook URL is saved in the app dashboard."""
    expected = get_settings().whatsapp_verify_token
    if mode == "subscribe" and expected and token == expected:
        return challenge
    raise HTTPException(403, "Verification failed.")


@router.post("/whatsapp")
async def receive(request: Request):
    raw = await request.body()
    if not whatsapp.verify_signature(get_settings().whatsapp_app_secret, raw, request.headers.get("X-Hub-Signature-256")):
        # Logged as an error: a wrong WHATSAPP_APP_SECRET would refuse every real message, and Meta gives up on them
        log.error("WhatsApp webhook refused: bad signature (check WHATSAPP_APP_SECRET); %s bytes", len(raw))
        raise HTTPException(401, "Bad signature.")
    await run_in_threadpool(_store, json.loads(raw))
    return {"ok": True}


def _store(payload: dict) -> None:
    with session_scope() as db:
        _store_messages(db, payload)


def _store_messages(db: Session, payload: dict) -> None:
    new_titles: list[str] = []
    for msg in whatsapp.parse_webhook(payload):
        try:
            with db.begin_nested():  # this message only: a failure here leaves the others stored
                title = store_one(db, msg)
        except Exception as e:
            missed.record(db, source="whatsapp", external_id=msg.id, raw=msg.raw, error=f"{type(e).__name__}: {e}",
                          sender_contact=msg.wa_id, sender_name=msg.sender_name, received_at=msg.received_at)
            continue
        if title:
            new_titles.append(title)
    # The newsroom's replies and their ticks are a record for the desk, never news. A database error (down, a lock
    # timeout) fails the whole delivery so it is stored again (the spool keeps it, Meta resends); a bad record is logged.
    for echo in whatsapp.parse_echoes(payload):
        try:
            with db.begin_nested():
                store_echo(db, echo)
        except IntegrityError:  # the same reply stored by a delivery running alongside: already there
            log.info("WhatsApp reply %s already stored", echo.id)
        except (OperationalError, InterfaceError):
            raise
        except Exception:
            log.exception("WhatsApp reply %s from the newsroom not stored", echo.id)
    for status in whatsapp.parse_statuses(payload):
        try:
            with db.begin_nested():
                store_status(db, status)
        except (OperationalError, InterfaceError):
            raise
        except Exception:
            log.exception("WhatsApp status %s for %s not stored", status.status, status.message_id)
    record_fetch(db, "whatsapp", new_titles)


def _desk_only(db: Session, item: Item) -> None:
    """A reply or a tick changes the conversation only: the desk is told, never the reporter or the cloud portal."""
    item_changed(db, item, "item.updated", reporter=False, portal=False)


def store_status(db: Session, status: whatsapp.Status) -> bool:
    """The ticks of a reply the newsroom sent (whatsapp.tick_moves_on: forward only, failed until read). A status
    that comes before its reply is stored (Meta sends them separately) is kept for PENDING_TICK_HOURS and applied when
    the reply arrives. True if a stored reply changed."""
    m = db.scalar(select(Message).where(Message.source == "whatsapp", Message.external_id == status.message_id,
                                        Message.direction == "out").with_for_update())
    if m is None:
        _keep_early_tick(db, status)
        return False
    if not whatsapp.tick_moves_on(m.delivery_status, status.status):
        return False
    m.delivery_status, m.delivery_status_at = status.status, status.at
    item = db.get(Item, m.item_id)
    if item is not None:
        _desk_only(db, item)
    return True


def _keep_early_tick(db: Session, status: whatsapp.Status) -> None:
    key = PENDING_TICK_PREFIX + status.message_id
    row = db.get(KV, key, with_for_update=True)
    if row is None:
        db.add(KV(key=key, value={"status": status.status, "at": status.at.isoformat()}))
    elif whatsapp.tick_moves_on(row.value.get("status"), status.status):
        row.value = {"status": status.status, "at": status.at.isoformat()}


def _apply_early_tick(db: Session, message: Message) -> None:
    row = db.get(KV, PENDING_TICK_PREFIX + message.external_id, with_for_update=True)
    if row is None:
        return
    early = row.value or {}
    if whatsapp.tick_moves_on(message.delivery_status, early.get("status")):
        message.delivery_status = early["status"]
        try:
            message.delivery_status_at = datetime.fromisoformat(early["at"])
        except (KeyError, TypeError, ValueError):
            message.delivery_status_at = message.received_at
    db.delete(row)


def _echo_story(db: Session, msg: whatsapp.IncomingMessage) -> Item | None:
    """The reporter's story the reply belongs to: the one with the latest message from that number within
    ECHO_LOOKBACK of the reply, started no later than the reply (plus a little clock slack). Followed, under a lock,
    into the story it was merged into, so a merge running now is waited for and seen. None: no such story."""
    item_id = db.scalar(
        select(Item.id).where(Item.source == "whatsapp", Item.conversation_key == msg.wa_id,
                              Item.last_message_at >= msg.received_at - ECHO_LOOKBACK,
                              Item.received_at <= msg.received_at + ECHO_CLOCK_SLACK)
        .order_by(Item.last_message_at.desc()).limit(1))
    for _ in range(MAX_MERGE_HOPS + 1):
        if item_id is None:
            return None
        item = db.get(Item, item_id, with_for_update=True, populate_existing=True)
        if item is None or item.merged_into is None:
            return item
        item_id = item.merged_into
    return None  # a merge chain deeper than MAX_MERGE_HOPS: not guessed


def store_echo(db: Session, msg: whatsapp.IncomingMessage) -> bool:
    """A reply the newsroom sent from its WhatsApp Business app, under that reporter's current story (_echo_story).
    Shown in the conversation only: the story's text, headline, state, window and unread count are not touched. No
    story: not kept (a reply never starts one). True if stored."""
    if db.scalar(select(Message.id).where(Message.source == "whatsapp", Message.external_id == msg.id)):
        return False  # Meta delivered it before
    if msg.changes:
        how = message_edits.apply(db, msg)
        if how != "missing" or msg.deletes:
            return how in ("edited", "deleted")
    elif message_edits.replaced(db, msg):
        return False
    item = _echo_story(db, msg)
    if item is None:
        log.info("WhatsApp reply %s: no story from that number in the last 24 hours, not kept", msg.id)
        return False
    message = Message(item_id=item.id, source="whatsapp", external_id=msg.id, direction="out",
                      sender_contact=(msg.raw or {}).get("from"), text=msg.text, raw=msg.raw,
                      received_at=msg.received_at)
    # No ticks of its own: Meta sends no status updates for a reply typed in the Business app (tested 18 Dec 2026),
    # so the desk shows none rather than a grey tick that never moves. A status Meta does send still sets them.
    if msg.changes:  # its original is not here: this stands for it
        message.edited_at = msg.received_at
        message_edits.came_first(db, msg)
    db.add(message)
    db.flush()
    _apply_early_tick(db, message)
    _desk_only(db, item)
    return True


def store_one(db: Session, msg: whatsapp.IncomingMessage) -> str | None:
    """Store one WhatsApp message (also the retry of a kept failure). Returns the title when it started a story."""
    if msg.changes:
        how = message_edits.apply(db, msg)
        if how != "missing":
            return None
        log.info("WhatsApp %s of a message not here: %s", "delete" if msg.deletes else "edit", msg.changes)
        if msg.deletes:
            message_edits.deleted_first(db, msg)
            return None
        message_edits.came_first(db, msg)  # kept as a message of its own, below
    elif message_edits.replaced(db, msg):
        return None
    result = add_message(
        db, source="whatsapp", external_id=msg.id, sender_contact=msg.wa_id, sender_name=msg.sender_name,
        text=msg.text, received_at=msg.received_at, raw=msg.raw, conversation_key=msg.wa_id,
        reporter=find_reporter(db, phone=msg.wa_id), in_body=not msg.note_only,
    )
    if result is None:
        return None  # Meta delivered this message before
    item, message, created = result
    if msg.changes:
        message.edited_at = msg.received_at
    else:
        message_edits.delete_waiting(db, message)
    if msg.media_id:
        media = add_media(db, item, source="whatsapp", state="downloading", message=message,
                          original_name=msg.filename, content_type=msg.mime_type, external_ref=msg.media_id,
                          received_at=msg.received_at)
        enqueue(db, "fetch_whatsapp_media", {"media_id": str(media.id)})
    # Texts, photos and a voice note sent within the window from the story's first message become one item; it closes
    # when that window ends (finalize_item's "after" skips this job if a later message scheduled its own).
    schedule_finalize(db, item, delay=finalize_delay(item))
    item_changed(db, item, "item.created" if created else "item.updated")
    return (item.headline or msg.sender_name or msg.wa_id) if created else None


def finalize_delay(item, at: datetime | None = None) -> float:
    """Seconds until the story's window (WHATSAPP_MERGE_SECONDS) ends, counted from when WE got its first message
    (items.created_at), not from WhatsApp's timestamp on it: a burst Meta delivers late (the phone was offline, a
    webhook retry) still gets its full window for the rest of the burst, instead of closing at once. A timestamp later
    than our own clock (a phone ahead of time) counts as the start instead. 0 once the window has passed."""
    window = get_settings().whatsapp_merge_seconds
    start = max(item.received_at, getattr(item, "created_at", None) or item.received_at)
    elapsed = ((at or datetime.now(timezone.utc)) - start).total_seconds()
    return max(0.0, window - elapsed)
