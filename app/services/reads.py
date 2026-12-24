"""Per-person read / unread for desk stories, like WhatsApp: each desk user sees which stories they have opened.

unread_count for one user and one item:
  - marked unread                    max(new, 1)
  - otherwise                        new = the item's messages received after seen_at (no row: all of them)
  - an item with no messages         1 when the user has no row, else 0 (portal stories)
Baseline (migration 0012): kv unread_cutoff {"at": ...} is when the feature shipped. For a user with no row, a story
received before the cutoff counts as seen at the cutoff: old stories are not lit up, but a message that arrives on
one later still counts as new. No cutoff row (a database emptied by the tests): no baseline.

Personal: nothing here emits an event (other users never see it). New messages already emit item events; the desk's
next refetch of the list carries the new counts.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import bindparam, false, func, literal, select, text
from sqlalchemy.dialects.postgresql import ARRAY, UUID, insert
from sqlalchemy.orm import Session

from app.models import ItemRead, Message

CUTOFF_KEY = "unread_cutoff"

# One query for a page of items: the caller's row per item (LEFT JOIN on the primary key), the effective seen time,
# and per item one lateral count of its messages (all, and those after seen) through ix_messages_item_id: an item has a
# handful of messages, so this is one index probe per row of the page, never a scan of messages.
_COUNTS = text("""
    WITH cutoff AS (SELECT (value->>'at')::timestamptz AS at FROM kv WHERE key = :cutoff_key)
    SELECT i.id,
           coalesce(r.marked_unread, false) AS marked_unread,
           s.seen,
           c.new,
           c.total > 0 AS has_messages
      FROM items i
      LEFT JOIN item_reads r ON r.user_id = :user_id AND r.item_id = i.id
     CROSS JOIN LATERAL (
           SELECT CASE WHEN r.user_id IS NOT NULL THEN r.seen_at
                       WHEN i.created_at < (SELECT at FROM cutoff) THEN (SELECT at FROM cutoff)
                  END AS seen) s
     CROSS JOIN LATERAL (
           SELECT count(*) AS total,
                  count(*) FILTER (WHERE s.seen IS NULL OR greatest(m.created_at, m.changed_at) > s.seen) AS new
             FROM messages m WHERE m.item_id = i.id AND m.direction = 'in') c
     WHERE i.id = ANY(:ids)
""").bindparams(bindparam("ids", type_=ARRAY(UUID(as_uuid=True))), bindparam("user_id", type_=UUID(as_uuid=True)))


def _count(marked_unread: bool, seen, new: int, has_messages: bool) -> int:
    if marked_unread:
        return max(new, 1) if has_messages else 1
    if not has_messages:
        return 1 if seen is None else 0
    return int(new)


def unread_counts(db: Session, user_id: uuid.UUID, item_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """unread_count per item for this user: one query, whatever the page size."""
    if not item_ids:
        return {}
    rows = db.execute(_COUNTS, {"ids": list(item_ids), "user_id": user_id, "cutoff_key": CUTOFF_KEY}).all()
    return {r.id: _count(r.marked_unread, r.seen, r.new, r.has_messages) for r in rows}


def mark_read(db: Session, user_id: uuid.UUID, item_id: uuid.UUID) -> None:
    """Every message so far is read: seen_at = the database's now(), or the newest message's created_at if that is
    later. One statement on the database clock, the clock unread_counts compares with (messages.created_at); seen_at
    never moves back. Never the sender's received_at: an email dated an hour ahead would hide the next hour's
    messages."""
    newest = select(func.max(Message.created_at)).where(Message.item_id == item_id).scalar_subquery()
    seen = func.greatest(func.now(), newest)  # greatest() skips the NULL of an item with no messages
    stmt = insert(ItemRead).from_select(
        ["user_id", "item_id", "seen_at", "marked_unread"],
        select(literal(user_id, UUID(as_uuid=True)), literal(item_id, UUID(as_uuid=True)), seen, false()))
    db.execute(stmt.on_conflict_do_update(
        index_elements=["user_id", "item_id"],
        set_={"seen_at": func.greatest(ItemRead.seen_at, stmt.excluded.seen_at), "marked_unread": False}))


def mark_unread(db: Session, user_id: uuid.UUID, item_id: uuid.UUID) -> None:
    """Marked unread; seen_at stays (a story never opened is seen at the epoch, so all its messages count)."""
    db.execute(insert(ItemRead).values(user_id=user_id, item_id=item_id,
                                       seen_at=datetime(1970, 1, 1, tzinfo=timezone.utc), marked_unread=True)
               .on_conflict_do_update(index_elements=["user_id", "item_id"], set_={"marked_unread": True}))
