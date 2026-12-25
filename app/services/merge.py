"""Merge stories by hand (desk module B, 8 Dec 2026): a reporter sends one story in pieces (WhatsApp messages minutes
apart, a second email) and the desk joins them into one.

    merge([{id, version}, ...])   two or more pending stories of one sender become one: the target
    unmerge(target)               puts every merged story back as it was

The target is the earliest story (received_at). The others' messages and files move to it, each row keeping where it
came from (messages.origin_item_id / media.origin_item_id); the others keep their rows with review_state 'merged' and
merged_into = the target, so the desk list hides them and an un-merge can bring them back. The target's body becomes
every story's current body in received_at order, a blank line between; its headline stays, unless it is empty: then
the first headline of the others, in time order (owner, 19 Dec 2026). A target with no slug yet keeps none:
the desk makes it (22 Dec 2026); a slug it has is kept. Approving the target
uploads every file and publishes ONE story; the merged ones never reach the feed.

Not a desk decision (no decisions row, no training label): audit rows only.
    item.merge        on the target: before = its headline, body, slug fields and footage, each story's earlier
                      review state, and the target's own message ids; after = the merged text and the ids merged
    item.merged_into  on each merged story: its earlier review state and version
    item.unmerge      on the target and on each story it gives back

Un-merge gives the target back its headline, body, footage and slug fields from the FIRST item.merge row since its
last un-merge: desk edits made after the merge are lost (the API says so). What the reporter sent after the merge is
never lost: a message that joined the target since (an email reply in its thread; origin_item_id NULL, not one of its
own messages at the merge) stays on it, and its text is added after the restored body, as add_message added it.

Locks: every story's row FOR UPDATE, in id order (two merges, or a merge and an un-merge, of overlapping stories cannot
deadlock), then duplicates.LOCK, which allows items locks first (app/services/duplicates.py).
"""
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.events import item_changed
from app.jobs import enqueue
from app.models import Audit, DuplicateMatch, Item, Media, Message
from app.services import district_suggest, duplicates, footage, footage_previews, ftp, message_edits
from app.services.whatsapp import digits
from app.stories import latest_story

log = logging.getLogger("merge")

# Not decided yet (the same states approve and reject take: app/api/desk.py UNDECIDED)
UNDECIDED = ("pending", "held", "sent_back")
# Undecided but parked: refused by merge (code = the state), in this order
MERGE_PARKED = {"held": "held", "sent_back": "sent back to the reporter"}
FOOTAGE_FIELDS = ("footage_status", "footage_path", "footage_files", "footage_bytes", "footage_checked_at",
                  "footage_wait_until", "footage_left_out")
SLUG_FIELDS = ("reporter_slug", "slug_key", "parsed")
LOST_EDITS = ("Un-merged: every story is back as it was before the merge. Edits made to the merged story after the "
              "merge are lost; messages the reporter sent since are kept.")
KEPT_MERGED = ("Rejected together with the stories merged into it: it was in the feed, or its files are on the FTP or "
               "going there, so they were not given back.")


@dataclass
class MergeError(Exception):
    """Refused. status 404 (a story not found) or 409; code: stale, different_sender, decided, held, sent_back,
    already_merged, collecting, on_ftp, not_merged."""
    status: int
    code: str
    message: str

    def detail(self) -> dict | str:
        return self.message if self.status == 404 else {"code": self.code, "message": self.message}


def lock(db: Session, ids, org_id: uuid.UUID | None = None) -> dict[uuid.UUID, Item]:
    """The rows FOR UPDATE, in id order (every lock of several stories takes them this way: merge, un-merge, reject of
    a merge target), read again (not from the session's cache). org_id: only that organisation's stories; another's
    are left out, as if missing."""
    q = select(Item).where(Item.id.in_(sorted(set(ids))))
    if org_id is not None:
        q = q.where(Item.org_id == org_id)
    rows = db.scalars(q.order_by(Item.id).with_for_update().execution_options(populate_existing=True)).all()
    return {i.id: i for i in rows}


_lock = lock


def _short(item: Item) -> str:
    """How a 409 names a story: its slug, else the reporter's slug, else the start of its id (never its text)."""
    return item.slug or item.reporter_slug or f"story {str(item.id)[:8]}"


def members_of(db: Session, target_id: uuid.UUID) -> list[uuid.UUID]:
    """The stories merged into this one, in id order."""
    return list(db.scalars(select(Item.id).where(Item.merged_into == target_id).order_by(Item.id)))


def files_on_ftp(db: Session, item: Item) -> bool:
    """The story's files are going to the FTP now or some are there: they can no longer move to other stories."""
    return item.intake_state in ("uploading", "on_ftp") or db.scalar(
        select(func.count()).select_from(Media).where(Media.item_id == item.id, Media.state == "on_ftp")) > 0


def _contact(value: str | None) -> str:
    """A sender's address in one form: an email lower case, a phone number its digits."""
    value = (value or "").strip()
    return value.lower() if "@" in value else digits(value)


def _same_sender(items: list[Item]) -> bool:
    """One reporter (the same reporters row on every story), or, when no story has a reporter, one sender address."""
    reporters = {i.reporter_id for i in items}
    if reporters != {None}:
        return len(reporters) == 1
    contacts = {_contact(i.sender_contact) for i in items}
    return len(contacts) == 1 and "" not in contacts


def _on_ftp(db: Session, item: Item) -> bool:
    """Files on the FTP or going there, or a story already made for the feed: moving files now would split them."""
    return latest_story(db, item) is not None or files_on_ftp(db, item)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _footage_state(item: Item) -> dict:
    return {"footage_status": item.footage_status, "footage_path": item.footage_path,
            "footage_files": list(item.footage_files or []), "footage_bytes": int(item.footage_bytes or 0),
            "footage_checked_at": _iso(item.footage_checked_at), "footage_wait_until": _iso(item.footage_wait_until),
            "footage_left_out": item.footage_left_out}


def _target_state(item: Item) -> dict:
    return {"headline": item.headline, "body": item.body, "intake_note": item.intake_note,
            "reporter_slug": item.reporter_slug,
            "slug_key": item.slug_key, "parsed": item.parsed, "review_state": item.review_state,
            "version": item.version, **_footage_state(item)}


_members_of = members_of


def _check(db: Session, items: list[Item], versions: dict[uuid.UUID, int]) -> None:
    """409 with the first reason found, in this order: stale, already_merged, decided, held, sent_back, collecting,
    on_ftp, has_duplicates, different_sender. Only pending stories merge: a held or sent-back story is parked for a
    reason the desk gave (the desk UI blocks them too). items: oldest first (items[0] becomes the target)."""
    for i in items:
        if versions[i.id] != i.version:
            raise MergeError(409, "stale", f"Someone else changed {_short(i)}. Reload it and try again.")
    for i in items:
        if i.review_state == "merged" or i.merged_into is not None:
            raise MergeError(409, "already_merged", f"{_short(i)} is already merged into another story.")
    for i in items:
        if i.review_state not in UNDECIDED:
            raise MergeError(409, "decided", f"{_short(i)} is {i.review_state}; only undecided stories can be merged.")
    for state, says in MERGE_PARKED.items():
        for i in items:
            if i.review_state == state:
                raise MergeError(409, state, f"{_short(i)} is {says}; only pending stories can be merged. "
                                             "Reopen it first.")
    for i in items:
        if i.intake_state == "collecting":
            raise MergeError(409, "collecting", f"{_short(i)} is still receiving messages. Try again in a few "
                                                "minutes.")
    for i in items:
        if _on_ftp(db, i):
            raise MergeError(409, "on_ftp", f"{_short(i)} already has files on the FTP or a story in the feed, so it "
                                            "cannot be merged.")
    # A story the desk marked a duplicate OF one that would become merged would point at a hidden story
    others = [i.id for i in items[1:]]
    pointing = db.execute(select(Item.duplicate_of, Item.id, Item.slug).where(Item.duplicate_of.in_(others))
                          .order_by(Item.id).limit(1)).first()
    if pointing is not None:
        source = next(i for i in items if i.id == pointing.duplicate_of)
        raise MergeError(409, "has_duplicates", f"{pointing.slug or 'story ' + str(pointing.id)[:8]} is marked a "
                                                f"duplicate of {_short(source)}. Reopen it first, or merge without "
                                                f"{_short(source)}.")
    if not _same_sender(items):
        raise MergeError(409, "different_sender", "Only stories from the same sender can be merged.")


def _combine_footage(target: Item, others: list[Item]) -> None:
    """The others' FTP footage joins the target's, each file once, unless the desk picked the target's by hand. A story
    with none takes the first other's; files under another folder are left out (a file is named inside its folder).
    What the desk took off a story stays off in the story they become."""
    off = set(footage.left_out(target))
    if target.footage_status not in ("manual", "none"):  # "none": the desk said there is none
        for other in others:
            if other.footage_status not in ("found", "manual") or not other.footage_path:
                continue
            if target.footage_status not in ("found", "manual") or not target.footage_path:
                target.footage_status, target.footage_path = other.footage_status, other.footage_path
                target.footage_files, target.footage_bytes = list(other.footage_files or []), other.footage_bytes
                target.footage_checked_at, target.footage_wait_until = other.footage_checked_at, None
                off = set()  # of the folder it had before
            elif ftp.clean_path(target.footage_path).lower() == ftp.clean_path(other.footage_path).lower():
                names = {f.get("name") for f in target.footage_files or [] if isinstance(f, dict)}
                extra = [f for f in other.footage_files or [] if isinstance(f, dict) and f.get("name") not in names]
                target.footage_files = [*(target.footage_files or []), *extra]
                target.footage_bytes = int(target.footage_bytes or 0) + sum(int(f.get("size") or 0) for f in extra)
    folder = target.footage_path
    if folder:
        for other in others:
            if other.footage_path and ftp.clean_path(folder).lower() == ftp.clean_path(other.footage_path).lower():
                off.update(footage.left_out(other))
    if off:
        target.footage_left_out = {"path": folder, "names": sorted(off)}
    if target.footage_status not in ("found", "manual"):
        footage.start(target)  # start looking (a reporter's slug may have come with the merge); found footage stays


def _requeue(db: Session, items: list[Item]) -> None:
    """The duplicate check (and the brain's embedding when on) for each story whose text or files changed."""
    for item in items:
        duplicates.queue(db, item, delay=5)
        if get_settings().brain_embeddings_enabled:
            enqueue(db, "brain_embed", {"item_id": str(item.id)}, dedupe_key=f"brain_embed:{item.id}", delay=5)


def merge(db: Session, user_id: uuid.UUID, refs: list[tuple[uuid.UUID, int]],
          org_id: uuid.UUID | None = None) -> tuple[Item, list[Item]]:
    """refs: (id, version) of 2 or more different stories (the endpoint checks that). org_id: the caller's
    organisation; a story of another one is "not found" like a missing one. Returns (target, merged).
    The caller commits."""
    from app.intake import assign_district, schedule_finalize  # late: intake imports the services this one does

    versions = dict(refs)
    rows = lock(db, versions, org_id)
    if len(rows) != len(versions):
        raise MergeError(404, "not_found", "Story not found.")
    items = sorted(rows.values(), key=lambda i: (i.received_at, i.id))
    _check(db, items, versions)
    target, others = items[0], items[1:]
    holding = [o for o in others if _members_of(db, o.id)]
    if holding:
        raise MergeError(409, "already_merged", f"Other stories are merged into {_short(holding[0])}, which is newer "
                                                "than the story they would join. Un-merge it first.")

    before = {**_target_state(target), "members": {str(i.id): {"review_state": i.review_state, "version": i.version}
                                                   for i in items},
              # what the target held itself: a message not in this list that joins it later is the reporter's
              # reply after the merge, which an un-merge keeps (_later_text)
              "messages": [str(m) for m in db.scalars(select(Message.id).where(Message.item_id == target.id,
                                                                                Message.origin_item_id.is_(None)))]}
    other_ids = [o.id for o in others]
    db.flush()
    for model in (Message, Media):  # every row keeps the story it first came with
        db.execute(update(model).where(model.item_id.in_(other_ids))
                   .values(item_id=target.id, origin_item_id=func.coalesce(model.origin_item_id, model.item_id))
                   .execution_options(synchronize_session=False))
    db.expire(target, ["messages", "media"])
    for o in others:
        db.expire(o, ["messages", "media"])

    target.body = "\n\n".join(b for b in ((i.body or "").strip() for i in items) if b)
    if not (target.headline or "").strip():
        # Owner, 19 Dec 2026: the desk clubs WhatsApp messages by hand, and the first one is often only a photo. The
        # story then takes the first headline of the stories merged into it, in time order; un-merge gives the empty
        # one back (the item.merge row keeps it).
        target.headline = next((o.headline for o in others if (o.headline or "").strip()), target.headline)
    copied_slug = None
    if not target.slug and not target.reporter_slug:
        source = next((o for o in others if o.reporter_slug), None)
        if source is not None:
            target.reporter_slug, target.slug_key, target.parsed = source.reporter_slug, source.slug_key, source.parsed
            copied_slug = str(source.id)
            assign_district(db, target)
    _combine_footage(target, others)
    footage_previews.queue(db, target)
    district_suggest.refresh(db, target)  # the text changed
    if copied_slug and target.intake_state in ("collecting", "needs_desk"):
        schedule_finalize(db, target)  # builds the slug from the copied reporter's slug
    # the desk list places the target at its newest piece (models.Item.last_piece_at)
    newest = max(i.last_piece_at or i.received_at for i in items)
    target.last_piece_at = newest if newest > target.received_at else None
    target.version += 1
    for o in others:
        db.add(Audit(actor_id=user_id, action="item.merged_into", target_type="item", target_id=str(o.id),
                     before={"review_state": o.review_state, "version": o.version, "merged_into": None},
                     after={"review_state": "merged", "merged_into": str(target.id)}))
        o.review_state, o.merged_into = "merged", target.id
        o.version += 1
    db.add(Audit(actor_id=user_id, action="item.merge", target_type="item", target_id=str(target.id), before=before,
                 after={"headline": target.headline, "body": target.body, "merged": [str(i) for i in other_ids],
                        "slug_copied_from": copied_slug, **_footage_state(target)}))

    ids = [i.id for i in items]
    db.execute(duplicates.LOCK)  # items locked first, then the duplicate lock: the order duplicates.py allows
    db.execute(delete(DuplicateMatch).where(DuplicateMatch.item_id.in_(ids), DuplicateMatch.other_id.in_(ids))
               .execution_options(synchronize_session=False))
    _requeue(db, [target])
    for item in items:
        item_changed(db, item)
    db.flush()
    log.info("merged %s stories into %s", len(others), target.id, extra={"item_id": str(target.id),
                                                                          "slug": target.slug})
    return target, others


def _first_merge(db: Session, target_id: uuid.UUID) -> Audit | None:
    """The target's first item.merge row since its last un-merge: its `before` is the story as it was."""
    last_unmerge = db.scalar(select(func.max(Audit.id)).where(
        Audit.action == "item.unmerge", Audit.target_type == "item", Audit.target_id == str(target_id)))
    q = select(Audit).where(Audit.action == "item.merge", Audit.target_type == "item",
                            Audit.target_id == str(target_id))
    if last_unmerge is not None:
        q = q.where(Audit.id > last_unmerge)
    return db.scalar(q.order_by(Audit.id).limit(1))


def _earlier_state(db: Session, member_id: uuid.UUID) -> str:
    row = db.scalar(select(Audit).where(Audit.action == "item.merged_into", Audit.target_type == "item",
                                        Audit.target_id == str(member_id)).order_by(Audit.id.desc()).limit(1))
    state = (row.before or {}).get("review_state") if row is not None else None
    return state if state in UNDECIDED else "pending"


def _when(value) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) and value else None


def _later_text(db: Session, target: Item, first: Audit) -> list[str]:
    """The text of every message that joined the target after its first merge (called once the merged stories'
    messages went back, so only the target's own are left), oldest first. A merge row without the message list (none
    in use; kept safe) counts what came in after it."""
    own = (first.before or {}).get("messages")
    q = select(Message).where(Message.item_id == target.id, Message.origin_item_id.is_(None),
                              Message.direction == "in")  # the newsroom's replies were never story text
    if isinstance(own, list):
        q = q.where(Message.id.not_in([uuid.UUID(m) for m in own])) if own else q
    else:
        q = q.where(Message.created_at > first.created_at)
    rows = db.scalars(q.order_by(Message.received_at, Message.created_at)).all()
    return [t for t in ((m.text or "").strip() for m in rows) if t]


def unmerge(db: Session, user_id: uuid.UUID, target_id: uuid.UUID, version: int | None, *,
            to_pending: bool = False, org_id: uuid.UUID | None = None) -> tuple[Item, list[tuple[Item, str]]]:
    """Give back every story merged into target_id. version None: not checked (reject, which holds the locks already).
    to_pending: the stories go back pending (reject of a target), else to their earlier review state. org_id: the
    caller's organisation (another's story is "not found").
    Returns (target, [(story, its review state now)]). The caller commits."""
    member_ids = _members_of(db, target_id)  # read first, then everything locked in id order
    rows = lock(db, {target_id, *member_ids}, org_id)
    target = rows.get(target_id)
    if target is None:
        raise MergeError(404, "not_found", "Story not found.")
    if version is not None and version != target.version:
        raise MergeError(409, "stale", "Someone else changed this story. Reload it and try again.")
    members = [rows[i] for i in _members_of(db, target_id) if i in rows]  # again, under the locks
    if not members or len(members) != len(member_ids):
        if not members:
            raise MergeError(409, "not_merged", "No stories are merged into this one.")
        raise MergeError(409, "stale", "The merged stories changed. Reload and try again.")
    if target.review_state not in UNDECIDED:
        raise MergeError(409, "decided", f"This story is {target.review_state}; only an undecided story can be "
                                         "un-merged.")
    if latest_story(db, target) is not None or files_on_ftp(db, target):
        raise MergeError(409, "on_ftp", "This story is in the feed, or its files are on the FTP or going there now, "
                                        "so the stories merged into it cannot be given back.")

    first = _first_merge(db, target.id)
    was = (first.before or {}) if first is not None else {}
    rebuild = False
    before = {**_target_state(target), "merged": [str(m.id) for m in members]}
    ids = [m.id for m in members]
    db.flush()
    for model in (Message, Media):
        db.execute(update(model).where(model.item_id == target.id, model.origin_item_id.in_(ids))
                   .values(item_id=model.origin_item_id, origin_item_id=None)
                   .execution_options(synchronize_session=False))
    for item in (target, *members):
        db.expire(item, ["messages", "media"])

    if was:
        later = _later_text(db, target, first)  # the reporter's replies since the merge: never dropped
        if isinstance(was.get("headline"), str):
            set_by_merge = (first.after or {}).get("headline")
            filled = not was["headline"].strip() and isinstance(set_by_merge, str) and set_by_merge != was["headline"]
            # An empty headline the merge filled from another story comes back only while the story still has the one
            # the merge set: a headline the desk typed after the merge stays (review, 19 Dec 2026). Any other headline
            # is restored as before (edits after a merge are lost, LOST_EDITS).
            if not filled or target.headline == message_edits.headline_after_edits(db, target, first.id, set_by_merge):
                target.headline = was["headline"]
        body = was.get("body", target.body) or ""
        target.body = "\n\n".join(x for x in (body.strip(), *later) if x) if later else body
        message_edits.replay(target, list(db.scalars(select(Message).where(Message.item_id == target.id))), first.id)
        copied = (first.after or {}).get("slug_copied_from")
        if copied:  # only what the merge set; a slug found or typed since stays
            for field in SLUG_FIELDS:
                setattr(target, field, was.get(field))
        if (first.after or {}).get("slug_built") and not target.slug_edited and target.intake_state in (
                "needs_desk", "ready"):
            # the slug the merge had built from the merged text: built again from the story's own text (or parked
            # for the desk as before). A slug the desk typed since stays.
            target.slug, target.intake_state = None, "needs_desk"
            target.intake_note = was.get("intake_note") or "Building the slug again after the un-merge."
            rebuild = True
        if "footage_status" in was:
            target.footage_status, target.footage_path = was["footage_status"], was.get("footage_path")
            target.footage_files, target.footage_bytes = list(was.get("footage_files") or []), \
                int(was.get("footage_bytes") or 0)
            target.footage_checked_at = _when(was.get("footage_checked_at"))
            target.footage_wait_until = _when(was.get("footage_wait_until"))
            target.footage_left_out = was.get("footage_left_out")
    district_suggest.refresh(db, target)
    target.last_piece_at = None  # every merged story went back: the target is placed at its own received_at again
    target.version += 1

    restored: list[tuple[Item, str]] = []
    for m in members:
        state = "pending" if to_pending else _earlier_state(db, m.id)
        db.add(Audit(actor_id=user_id, action="item.unmerge", target_type="item", target_id=str(m.id),
                     before={"review_state": m.review_state, "merged_into": str(target.id)},
                     after={"review_state": state, "merged_into": None}))
        m.review_state, m.merged_into = state, None
        m.version += 1
        restored.append((m, state))
    db.add(Audit(actor_id=user_id, action="item.unmerge", target_type="item", target_id=str(target.id),
                 before=before, after={**_target_state(target), "restored": [str(m.id) for m in members]}))
    if first is not None:
        db.flush()
        for item in (target, *members):
            message_edits.reread_slug(db, item, list(db.scalars(select(Message).where(Message.item_id == item.id)
                                                                .order_by(Message.received_at, Message.created_at))), first.id)
    _requeue(db, [target, *members])
    if rebuild:
        from app.intake import schedule_finalize  # late: intake imports the services this one does
        schedule_finalize(db, target)
    for item in (target, *members):
        item_changed(db, item)
    db.flush()
    log.info("un-merged %s stories from %s", len(members), target.id, extra={"item_id": str(target.id),
                                                                              "slug": target.slug})
    return target, restored
