"""WhatsApp Cloud API webhook. Meta calls this; nothing here trusts a request before the signature check.

Nothing missed (owner, 2 Dec 2026): each message of a delivery is stored in its own savepoint. One that fails is kept
in intake_failures (app/services/missed.py) and retried, so it never takes the rest of the delivery down with it.
Only a failure of the whole request (the database down) answers 500, and then Meta sends the delivery again.
"""
import json
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.config import get_settings
from app.db import session_scope
from app.events import item_changed
from app.intake import add_media, add_message, find_reporter, record_fetch, schedule_finalize
from app.jobs import enqueue
from app.services import missed, whatsapp

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
log = logging.getLogger("webhooks")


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
    record_fetch(db, "whatsapp", new_titles)


def store_one(db: Session, msg: whatsapp.IncomingMessage) -> str | None:
    """Store one WhatsApp message (also the retry of a kept failure). Returns the title when it started a story."""
    result = add_message(
        db, source="whatsapp", external_id=msg.id, sender_contact=msg.wa_id, sender_name=msg.sender_name,
        text=msg.text, received_at=msg.received_at, raw=msg.raw, conversation_key=msg.wa_id,
        reporter=find_reporter(db, phone=msg.wa_id), in_body=not msg.note_only,
    )
    if result is None:
        return None  # Meta delivered this message before
    item, message, created = result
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
