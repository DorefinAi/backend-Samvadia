"""Nothing missed (owner, 2 Dec 2026): a WhatsApp message or email that cannot be stored is never dropped.

    record()        the message failed to store: keep it in intake_failures with its raw content and the error, in
                    its own savepoint, so the rest of the delivery still goes in and Meta gets its 200
    retry_whatsapp  the retry_intake_failures job: open WhatsApp failures are stored again through the normal path;
                    one that still fails after INTAKE_RETRY_HOURS becomes a warning story
    warning_story() a story on the desk that says what could not be read, with whatever text there is, so a person
                    sees it (needs_desk, never uploaded on its own)
    silence_check() no WhatsApp message for WHATSAPP_SILENCE_ALERT_HOURS in the daytime: an error in the ops log
                    (the tunnel or the Meta webhook may be down; Meta cannot resend old messages)

Emails keep their own retry list (app/tasks.py mail_retry); when one is given up it also becomes a warning story
here, and the hourly mailbox check (tasks.mail_reconcile) fetches any email that never reached the database.
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import IntakeFailure, Item, KV, Message
from app.services.slug import IST

log = logging.getLogger("missed")

DAY_START, DAY_END = 7, 23  # IST hours in which a WhatsApp silence is worth an alert


def _now() -> datetime:
    return datetime.now(timezone.utc)


def record(db: Session, *, source: str, external_id: str, raw: dict, error: str, sender_contact: str | None = None,
           sender_name: str | None = None, received_at: datetime | None = None) -> None:
    """Keep a message that failed to store (a second failure of the same message adds an attempt)."""
    stmt = insert(IntakeFailure).values(
        source=source, external_id=external_id, raw=raw or {}, error=error[:2000], sender_contact=sender_contact,
        sender_name=sender_name, received_at=received_at)
    db.execute(stmt.on_conflict_do_update(
        index_elements=["source", "external_id"],
        set_={"error": stmt.excluded.error, "attempts": IntakeFailure.attempts + 1, "last_tried_at": func.now()}))
    log.error("%s message %s could not be stored, kept for retry: %s", source, external_id, error[:300])


def warning_story(db: Session, *, source: str, external_id: str, sender_contact: str | None, sender_name: str | None,
                  received_at: datetime | None, title: str, text: str, error: str) -> Item:
    """A story the desk will see for a message that could not be read. One per message (conversation_key)."""
    from app.events import item_changed
    from app.intake import find_reporter, new_item

    key = f"unread:{source}:{external_id}"[:300]
    existing = db.scalar(select(Item).where(Item.conversation_key == key))
    if existing is not None:
        return existing
    at = received_at or _now()
    reporter = None
    try:
        with db.begin_nested():
            reporter = find_reporter(db, phone=sender_contact) if source == "whatsapp" else \
                find_reporter(db, email=sender_contact)
    except Exception:
        reporter = None
    item = new_item(db, source=source, reporter=reporter, sender_name=sender_name, sender_contact=sender_contact,
                    conversation_key=key, received_at=at, headline=f"Could not read: {title}"[:160],
                    body=(text or "").strip() or "(no text could be read)")
    item.kind, item.intake_state = "story", "needs_desk"
    item.intake_note = (f"This {'WhatsApp message' if source == 'whatsapp' else 'email'} could not be stored "
                        f"automatically ({error[:300]}). Check it in {'WhatsApp' if source == 'whatsapp' else 'Outlook'}.")
    item_changed(db, item, "item.created")
    log.error("%s message %s: warning story %s on the desk", source, external_id, item.id,
              extra={"item_id": str(item.id)})
    return item


def _raw_text(raw: dict) -> str:
    """Whatever text a raw WhatsApp message carries, without parsing it the normal way (that is what failed)."""
    if not isinstance(raw, dict):
        return ""
    kind = raw.get("type")
    body = raw.get(kind) if isinstance(raw.get(kind), dict) else {}
    return str(body.get("body") or body.get("caption") or "")


def retry_whatsapp(db: Session, store_one) -> dict:
    """Store open WhatsApp failures again with store_one(db, msg) (the webhook's own code). Each in a savepoint.
    Returns counts."""
    from app.services.whatsapp import message_from_raw

    give_up = timedelta(hours=get_settings().intake_retry_hours)
    rows = db.scalars(select(IntakeFailure).where(IntakeFailure.resolved_at.is_(None),
                                                  IntakeFailure.source == "whatsapp")
                      .order_by(IntakeFailure.last_tried_at).limit(200).with_for_update(skip_locked=True)).all()
    done = {"stored": 0, "warned": 0, "still_failing": 0}
    for row in rows:
        error = None
        try:
            with db.begin_nested():
                msg = message_from_raw(row.raw, row.sender_name)
                if msg is not None:
                    store_one(db, msg)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
        row.last_tried_at = _now()
        if error is None:
            row.resolved_at, row.resolved_how = _now(), "stored"
            done["stored"] += 1
            continue
        row.attempts += 1
        row.error = error[:2000]
        if _now() - row.created_at >= give_up:
            with db.begin_nested():
                item = warning_story(db, source="whatsapp", external_id=row.external_id,
                                     sender_contact=row.sender_contact, sender_name=row.sender_name,
                                     received_at=row.received_at, title=row.sender_name or row.sender_contact or "?",
                                     text=_raw_text(row.raw), error=error)
            row.resolved_at, row.resolved_how, row.item_id = _now(), "warning_story", item.id
            done["warned"] += 1
        else:
            done["still_failing"] += 1
    return done


def silence_check(db: Session, at: datetime | None = None) -> bool:
    """Log an error (once per silence) when no WhatsApp message has come for WHATSAPP_SILENCE_ALERT_HOURS during the
    day. Returns True when it alerted."""
    hours = get_settings().whatsapp_silence_alert_hours
    at = at or _now()
    if hours <= 0 or not (DAY_START <= at.astimezone(IST).hour < DAY_END):
        return False
    last = db.scalar(select(func.max(Message.created_at)).where(Message.source == "whatsapp",
                                                                Message.direction == "in"))  # a reply sent is no intake
    if last is None or at - last < timedelta(hours=hours):
        return False
    state = db.get(KV, "whatsapp_silence_alert")
    if state is not None and state.value.get("last_message") == last.isoformat():
        return False  # already said for this silence
    db.merge(KV(key="whatsapp_silence_alert", value={"last_message": last.isoformat(), "at": at.isoformat()}))
    log.error("No WhatsApp message for %.1f h (last %s): check the samvadia tunnel and the Meta webhook; Meta cannot "
              "resend messages it gave up on", (at - last).total_seconds() / 3600, last.isoformat())
    return True
