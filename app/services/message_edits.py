"""A reporter edits or deletes a WhatsApp message they sent (owner, 24 Dec 2026: the desk sees the new message only,
marked as edited). WhatsApp sends the edit as a message of its own that names the original:

- an edit: the original message gets the new text, and keeps the earlier one in messages.edits. A story still to be
  decided gets it too, as long as its text still has the earlier words as the reporter sent them. Words the desk
  changed, and a story already decided, are left alone; the desk is told (left_out_of_story).
- a delete: the original is marked. Nothing is removed: whether the story stays is the desk's decision.
"""
import logging
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope
from app.events import item_changed
from app.jobs import enqueue, now
from app.models import KV, Audit, Item, Message
from app.services import districts as district_service
from app.services import duplicates, footage
from app.services.whatsapp import IncomingMessage, is_label, is_note, message_from_raw

log = logging.getLogger("whatsapp")

CHANGEABLE = ("pending", "held", "sent_back", "merged")  # merged: un-merge gives the story back with its new text
# changed_at is on the database clock, the one read marks use (app/services/reads.py)
FIRST_PREFIX = "wa_edit_first:"  # kv, + sender and the original's id: its edit came first and stands for it
DELETED_PREFIX = "wa_deleted_first:"  # kv, likewise: deleted before it came
KEEP_DAYS = 30  # tasks.cleanup drops both kinds after this; WhatsApp takes edits for 15 minutes, deletes for about 2 days


def apply(db: Session, msg: IncomingMessage, *, quiet: bool = False) -> str:
    """msg.changes: the id of the message it edits or deletes. Returns "edited", "deleted", "known" (this edit was
    taken in before) or "missing" (no such message here). quiet: an old message put right, not news to the desk."""
    found = _locked(db, msg)
    if found is None:
        return "missing"
    m, stories = found
    shown = stories[m.item_id]
    if msg.deletes:
        if m.deleted_at is not None:
            return "known"
        m.deleted_at, m.changed_at = msg.received_at, m.changed_at if quiet else func.clock_timestamp()
        if shown.review_state in CHANGEABLE:
            shown.version += 1  # someone about to approve it is told
        _tell(db, m, shown)
        return "deleted"
    if m.external_id == msg.id:  # this very edit, standing for its original (came_first)
        return "known"
    earlier = list(m.edits or [])
    if any(e.get("id") == msg.id for e in earlier):
        return "known"
    entry = {"id": msg.id, "at": msg.received_at.isoformat(), "raw": msg.raw,
             # the newest audit row then: a merge, holding the same story lock, is before or after it, never at a tie
             "audit": db.scalar(select(func.max(Audit.id))) or 0}
    if m.edited_at is not None and msg.received_at < m.edited_at:  # an older edit that came late: only kept
        m.edits = [*earlier, {**entry, "text": msg.text, "late": True}]
        return "edited"
    old, m.text = m.text, msg.text
    m.edited_at, m.changed_at = msg.received_at, m.changed_at if quiet else func.clock_timestamp()
    applied = True
    if m.direction == "in" and old.strip() != msg.text.strip():
        for story in stories.values():
            done = _put_in_story(db, story, m, old, msg.text)
            if story.id == m.item_id:
                applied = done
        if not applied and shown.review_state in CHANGEABLE:
            shown.version += 1  # the desk's words stay, but it is told the reporter's changed
    m.edits = [*earlier, {**entry, "text": old, "applied": applied}]
    _tell(db, m, shown)
    return "edited"


def _locked(db: Session, msg: IncomingMessage) -> tuple[Message, dict] | None:
    """The original message with its story (and the one it came from, when merged), locked in id order as merge and
    un-merge lock them. Read again under the locks: a merge may have moved the message meanwhile."""
    for _ in range(5):
        stands = db.get(KV, _first_key(msg.raw, msg.changes))
        m = db.scalar(select(Message).where(Message.source == "whatsapp", Message.external_id.in_(
            [msg.changes, *([stands.value["message"]] if stands else [])])).order_by(Message.created_at).limit(1)
            .execution_options(populate_existing=True))
        sender = (msg.raw or {}).get("from")
        if m is None or (sender and m.sender_contact and sender != m.sender_contact):
            return None  # only who sent a message can change it
        ids = {i for i in (m.item_id, m.origin_item_id) if i}
        stories = {i.id: i for i in db.scalars(select(Item).where(Item.id.in_(ids)).order_by(Item.id).with_for_update()
                                               .execution_options(populate_existing=True))}
        db.refresh(m, with_for_update=True)
        if {i for i in (m.item_id, m.origin_item_id) if i} == ids:
            return m, stories
    raise RuntimeError("the story kept being merged while its message was edited")  # kept and tried again


def _tell(db: Session, m: Message, item: Item) -> None:
    mine = m.direction == "in"  # the newsroom's own reply: only the desk's conversation changes
    item_changed(db, item, reporter=mine, portal=mine)


def _places(body: str, text: str) -> list[int]:
    """Where text stands in body as a whole piece, as add_message joined them."""
    found, at = [], body.find(text) if text else -1
    while at >= 0:
        end = at + len(text)
        if (not body[:at].strip() or body[:at].endswith("\n\n")) and (not body[end:].strip() or body[end:].startswith("\n\n")):
            found.append(at)
        at = body.find(text, at + 1)
    return found


def swap(body: str, old: str, new: str, nth: int = 0) -> str | None:
    """body with one message's text replaced (nth: which one, when the same words stand there twice). None: not there."""
    old, new = old.strip(), new.strip()
    places = _places(body, old)
    if not places:
        return None
    at = places[min(nth, len(places) - 1)]
    before, after = body[:at], body[at + len(old):]
    return before + new + after if new else "\n\n".join(x for x in (before.strip(), after.strip()) if x)


def _swapped(item: Item, m: Message, messages: list[Message], old: str, new: str) -> str | None:
    """The story's text with m's old words replaced by the new ones; None when the desk changed them."""
    body = item.body or ""
    others = [o for o in messages if o.id != m.id and o.direction == "in"]
    if old.strip():
        before = [o for o in others if (o.received_at, o.created_at) < (m.received_at, m.created_at)]
        return swap(body, old, new, nth=sum(o.text.strip() == old.strip() for o in before))
    # Nothing to replace (a caption added later): goes at the end, unless the desk wrote the story itself
    rest: str | None = body
    for text in (o.text for o in others if o.text.strip() and not is_note(o.text)):
        rest = swap(rest, text, "") if rest is not None else None
    if rest is None or rest.strip():
        return None
    return "\n\n".join(x for x in (body.strip(), new.strip()) if x)


def _put_in_story(db: Session, item: Item, m: Message, old: str, new: str) -> bool:
    from app.intake import HEADLINE_MAX, first_line

    if item.review_state not in CHANGEABLE:
        return False
    db.flush()
    own = Message.item_id == item.id if m.item_id == item.id else Message.origin_item_id == item.id
    body = _swapped(item, m, list(db.scalars(select(Message).where(own))), old, new)
    if body is None:
        return False
    before = {"headline": item.headline, "body": item.body, "slug": item.slug}
    if not (item.headline or "").strip() or item.headline == first_line(old)[:HEADLINE_MAX]:
        item.headline = first_line(new or body)[:HEADLINE_MAX]
    item.body = body
    item.version += 1  # someone about to approve the earlier text is told it changed
    if item.review_state != "merged":
        _slug(db, item, old, new)
    db.add(Audit(actor_id=None, action="item.reporter_edit", target_type="item", target_id=str(item.id), before=before,
                 after={"headline": item.headline, "body": item.body, "slug": item.slug}))
    duplicates.queue(db, item, delay=5)
    if get_settings().brain_embeddings_enabled:
        enqueue(db, "brain_embed", {"item_id": str(item.id)}, dedupe_key=f"brain_embed:{item.id}", delay=5)
    return True


def _slug(db: Session, item: Item, old: str, new: str) -> None:
    """The slug the reporter typed in the message, when the edit adds or corrects it. One the desk typed or chose, and
    a story already on the FTP or in the feed, keep theirs."""
    from app.intake import IST, first_line, safe_annotate, schedule_finalize
    from app.services.reporter_slug import parse
    from app.stories import latest_story

    if item.slug_edited or item.ftp_folder or item.intake_state not in ("collecting", "needs_desk", "ready") \
            or latest_story(db, item) is not None:
        return
    places = district_service.load(db)

    def typed(text: str) -> str | None:
        found = parse(None, first_line(text), received=item.received_at.astimezone(IST).date(),
                      aliases=district_service.all_aliases(places), hindi=district_service.hindi_names(places))
        return found.reporter_slug if found else None

    was = item.reporter_slug
    if was and typed(old) == was and typed(new) != was:
        item.reporter_slug = item.slug_key = item.parsed = None
    if item.reporter_slug != was and item.footage_status in ("waiting", "not_found", "found"):
        # looked for under the slug that was wrong: annotate starts the search again. A folder picked by hand stays
        item.footage_status, item.footage_path, item.footage_files, item.footage_bytes = "not_checked", None, [], 0
        item.footage_wait_until = item.footage_left_out = None
    if not item.reporter_slug:
        safe_annotate(db, item, subject=None, text=new, sender_address=item.sender_contact, sender_name=item.sender_name,
                      created=False)
    if item.footage_status == "waiting" and item.reporter_slug != was:
        item.footage_wait_until = now() + footage.wait_hours()  # a full search, counted from the new slug
    if item.reporter_slug != was and item.intake_state != "collecting":  # collecting: its own finalize comes
        item.slug, item.intake_state = None, "needs_desk"
        schedule_finalize(db, item)


def came_first(db: Session, msg: IncomingMessage) -> None:
    """An edit whose original is not here is kept as a message of its own and stands for it: later edits and deletes
    of the original reach that message, and the original, should it still come, is the same words before the edit."""
    db.merge(KV(key=_first_key(msg.raw, msg.changes), value={"message": msg.id}))


def _first_key(raw: dict | None, original_id: str) -> str:
    return f"{FIRST_PREFIX}{(raw or {}).get('from') or ''}:{original_id}"  # by sender: nobody else's edit stands for it


def replaced(db: Session, msg: IncomingMessage) -> bool:
    return db.get(KV, _first_key(msg.raw, msg.id)) is not None


def deleted_first(db: Session, msg: IncomingMessage) -> None:
    """A delete that came before its message: kept until the message comes (delete_waiting)."""
    db.merge(KV(key=f"{DELETED_PREFIX}{(msg.raw or {}).get('from') or ''}:{msg.changes}",
                value={"at": msg.received_at.isoformat()}))


def delete_waiting(db: Session, m: Message) -> None:
    kept = db.get(KV, f"{DELETED_PREFIX}{m.sender_contact or ''}:{m.external_id}")
    if kept is not None:
        m.deleted_at = datetime.fromisoformat(kept.value["at"])
        db.delete(kept)


def replay(target: Item, messages: list[Message], since: int) -> None:
    """An un-merge gave the story its text from before the merge: the edits that came after it
    (since: the merge's audit row) go in again."""
    from app.intake import HEADLINE_MAX, first_line

    for m in messages:
        if m.direction != "in" or not m.edits:
            continue
        steps = [e for e in m.edits if not e.get("late")]
        done = {}
        for n, e in enumerate(steps):
            if e.get("audit", 0) < since:
                continue
            old, new = e.get("text", ""), steps[n + 1].get("text", "") if n + 1 < len(steps) else m.text
            body = _swapped(target, m, messages, old, new)
            if body is None:
                continue
            if target.headline == first_line(old)[:HEADLINE_MAX]:
                target.headline = first_line(new or body)[:HEADLINE_MAX]
            target.body = body
            done[e["id"]] = True
        if done:
            m.edits = [{**e, "applied": True} if e["id"] in done else e for e in m.edits]


def reread_slug(db: Session, item: Item, messages: list[Message], since: int) -> None:
    """After an un-merge: a slug the reporter corrected or added while the story was merged (_slug waited for this)."""
    for m in messages:
        steps = [e for e in m.edits or [] if not e.get("late")] if m.direction == "in" else []
        for n, e in enumerate(steps):
            if e.get("audit", 0) >= since:
                _slug(db, item, e.get("text", ""), steps[n + 1].get("text", "") if n + 1 < len(steps) else m.text)


def headline_after_edits(db: Session, item: Item, after_audit_id: int, headline: str | None) -> str | None:
    """What the reporter's edits since that audit row made of a headline nobody else has touched."""
    for row in db.scalars(select(Audit).where(Audit.action == "item.reporter_edit", Audit.target_type == "item",
                                              Audit.target_id == str(item.id), Audit.id > after_audit_id).order_by(Audit.id)):
        if (row.before or {}).get("headline") == headline:
            headline = (row.after or {}).get("headline")
    return headline


def _words(text: str) -> str:
    return " ".join(text.split())


def left_out_of_story(m: Message, item: Item) -> bool:
    """The story's text does not have the reporter's new words: the desk had changed it, it was decided, or the
    earlier words came back. Not once the desk has put the new ones in, nor when it rewrote them after seeing them."""
    last = next((e for e in reversed(m.edits or []) if not e.get("late")), None)
    if m.direction != "in" or last is None:
        return False
    old, new, body = _words(last.get("text", "")), _words(m.text), _words(item.body or "")
    if old == new:
        return False
    # The earlier words still stand there and the edit took some of them out ("two hurt, one dead" -> "two hurt").
    # Another message may say the same: that many of them are its own
    if old and old not in new and body.count(old) > sum(
            _words(o.text).count(old) for o in item.messages if o.id != m.id and o.direction == "in"):
        return True
    if new in body:
        return False
    return not last.get("applied", True) or bool(_places(item.body or "", last.get("text", "").strip()))


def repair(save: bool) -> dict:
    """The edits, deletes and labels taken in before 24 Dec 2026 as "[WhatsApp ... message: its content did not come
    through]", put right the same way. A card that held nothing else moves to "Not a story". One message, one short
    transaction, so the desk never waits for it. Safe to run again. save=False: only the counts."""
    done = dict.fromkeys(("edited", "deleted", "known", "missing", "own_text", "reworded", "cards_moved"), 0)

    def step(fn) -> None:
        with session_scope() as db:
            for name in fn(db):
                done[name] += 1
            if not save:
                db.rollback()

    with session_scope() as db:
        notes = db.execute(select(Message.id, Message.item_id).where(
            Message.source == "whatsapp", Message.text.startswith("[WhatsApp "))
            .order_by(Message.received_at, Message.created_at)).all()
    given_text = set()  # cards that got their edit's own words: never label-only, also when only counting
    for note_id, item_id in notes:
        had = done["own_text"]
        step(lambda db, note_id=note_id: _repair_note(db, note_id))
        if done["own_text"] > had:
            given_text.add(item_id)
    for item_id in sorted({i for _, i in notes} - given_text):
        step(lambda db, item_id=item_id: _repair_card(db, item_id))
    return done


def _repair_note(db: Session, note_id) -> list[str]:
    note = db.get(Message, note_id)
    msg = message_from_raw(note.raw or {}) if note is not None else None
    if msg is None:
        return []
    if not msg.changes:
        if not msg.note_only or note.text == msg.text:
            return []
        note.text = msg.text
        return ["reworded"]
    how = apply(db, msg, quiet=True)
    if how != "missing" or msg.deletes or note.direction != "in":
        return [how]
    item = db.get(Item, note.item_id, with_for_update=True, populate_existing=True)
    came_first(db, msg)  # the only copy of it there is
    note.text, note.edited_at = msg.text, msg.received_at
    _put_in_story(db, item, note, "", msg.text)
    return [how, "own_text"]


def _repair_card(db: Session, item_id) -> list[str]:
    item = db.get(Item, item_id, with_for_update=True)
    if item is None or item.review_state != "pending" or item.kind != "story" or item.merged_into is not None \
            or (item.body or "").strip() or item.slug or item.media \
            or not all(is_label(m) for m in item.messages if m.direction == "in"):
        return []
    db.add(Audit(actor_id=None, action="item.kind", target_type="item", target_id=str(item.id),
                 before={"kind": item.kind}, after={"kind": "not_a_story", "why": "only a WhatsApp label"}))
    item.kind = "not_a_story"
    item.version += 1
    item_changed(db, item, reporter=False, portal=False)
    return ["cards_moved"]
