"""Assignment desk: inbox, edit, reporter picker, approve / reject / reopen, retries, districts,
FTP footage (recheck, set by hand, read-only browse), the "+ New story" form and its file uploads."""
import asyncio
import logging
import re
import shutil
import threading
import unicodedata
import uuid
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, distinct, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.db import SessionLocal, get_db
from app.events import emit, item_changed
from app.intake import (HEADLINE_MAX, MagicBusy, SlugAsk, _picked_subject, add_media, finalize, find_reporter, known_name, new_item, slug_choices, slug_idea, slug_magic, clean_tags, reporter_copy, reporter_linked, same_slug_ci, save_path_note, schedule_finalize,
                         slug_for, start_move, start_upload, moves_on_approve, name_in_slug)
from app.jobs import enqueue, now
from app.brain import config as brain_config
from app.brain import tags as brain_tags
from app.models import (
    CATEGORIES, FOOTAGE_STATES, ITEM_KINDS, PRIORITIES, REVIEW_STATES, STORY_TYPES, ApproveReason, Audit, Decision,
    DecisionAction, DeskUpload, FeedLog, FetchRun, Item, Location, Media, RejectReason, Reporter, ReporterEmail, ReporterPhone, Story,
)
from app.opsstatus import IST_SHIFT
from app.security import ANY_DESK_PAGE, ITEM_PAGES, Caller, load_caller, require
from app.serialize import district_out, item_out, merged_from_of, places_of, quoted_of, reporter_out, story_out
from app.services import district_suggest
from app.services import districts as district_service
from app.services import camera, camera_links
from app.services import desk_uploads, duplicates, edits
from app.services import footage, footage_previews, footage_search, ftp, reads
from app.services import merge as merge_service
from app.services.filenames import safe_name
from app.services import same_story, save_place
from app.services.reporter_slug import typed_slug
from app.services.slug import IST, TYPES_MAX, SlugError, house_words, renamed_folder, slug_error, story_types
from app.services.whatsapp import PHONE_TEXT_MAX, digits, phone_with_country
from app.stories import collected_at_subquery, create_story, latest_story

log = logging.getLogger("desk")

router = APIRouter(prefix="/desk", tags=["assignment desk"])


def _item(db: Session, item_id: uuid.UUID, lock: bool = False, caller: Caller | None = None) -> Item:
    """The story; lock=True is for a change (every caller with the lock changes the story), so a merged story is
    refused there (_refuse_merged)."""
    item = db.get(Item, item_id, with_for_update=lock)
    if item is None:
        raise HTTPException(404, "Item not found.")
    if lock:
        _refuse_merged(item, caller)
    return item


def _refuse_merged(item: Item, caller: Caller | None = None) -> None:
    """409 {"code": "merged"}: a story merged into another is part of that one (app/services/merge.py). Edits,
    decisions, slugs, footage and FTP work go to the story it was merged into; un-merge that one to change this.
    merged_into (which story) only for a caller who may open the inbox, like the merge fields of item_out."""
    if item.review_state == "merged" or item.merged_into is not None:
        detail = {"code": "merged", "message": "This story is merged into another one: change that story, or un-merge "
                                               "it first."}
        if caller is not None and caller.can("page.inbox"):
            detail["merged_into"] = str(item.merged_into) if item.merged_into else None
        raise HTTPException(409, detail)


def _snapshot(item: Item) -> dict:
    return item_out(item, full=True)


def _edit_snapshot(item: Item) -> dict:
    """An edit's audit before / after: the story plus its 7 tags, so an edit that only changes tags shows what
    changed (review 22)."""
    return {**_snapshot(item), "brain_tags": brain_tags.tags_out(item)}


def _typed_slug(value: str) -> str:
    """A slug sent by the desk, in any form, made folder-safe. 422 only for one that cannot name a folder."""
    slug = typed_slug(value)
    error = slug_error(slug)
    if error:
        raise HTTPException(422, error)
    return slug


def _refuse_slug_change(db: Session, item: Item, old_slug: str | None) -> None:
    """Once a story exists, Octopus holds (or is about to hold) its slug as the title and the newsroom opens
    the FTP folder of that name, so the slug and the folder are frozen. Text changes go out as an UPDATE."""
    if old_slug and item.slug != old_slug and latest_story(db, item) is not None:
        raise HTTPException(409, f"This story is in the Octopus feed as {old_slug}, so its slug can't change. "
                                 "Send the change as an update instead.")


# --- inbox ------------------------------------------------------------------------------------

def _csv(value: str | None, allowed: tuple[str, ...] | None, name: str, upper: bool = False) -> list[str]:
    """A comma list from the query string; 422 on a value that is not allowed."""
    out = [v.strip().upper() if upper else v.strip() for v in (value or "").split(",") if v.strip()]
    if allowed is not None:
        bad = [v for v in out if v not in allowed]
        if bad:
            raise HTTPException(422, f"{name} must be a comma list of {', '.join(allowed)}; got {', '.join(bad)}.")
    return out


def _aware(dt: datetime | None, name: str) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        raise HTTPException(422, f"{name} needs a time zone offset, e.g. 2026-10-27T00:00:00+05:30.")
    return dt


# A story's place in the desk list (item_out's list_at): its own received_at, or the received_at of the newest story
# merged into it when later (items.last_piece_at, kept by app/services/merge.py). A merge target keeps the earliest
# story's received_at, so a reporter's last piece would otherwise drop out of a short window. Index items_list_at_idx.
LIST_AT = func.coalesce(Item.last_piece_at, Item.received_at)
# What the desk lists and counts: a merged story is shown inside the story it was merged into, never on its own
DESK_STATES = tuple(s for s in REVIEW_STATES if s != "merged")


@router.get("/items")
def list_items(
    review_state: str | None = None, intake_state: str | None = None, source: str | None = None,
    q: str | None = None, before: datetime | None = None, limit: int = Query(50, ge=1, le=200), full: bool = False,
    kind: str | None = Query(None, description="comma list of story, press_release, day_plan, not_a_story, or all; "
                                                 "default story"),
    from_: datetime | None = Query(None, alias="from", description="list_at >= from (ISO with offset): received_at, "
                                                                    "or a later story merged into it"),
    to: datetime | None = Query(None, description="list_at < to (ISO with offset)"),
    district: str | None = Query(None, description="comma list of district codes"),
    footage_status: str | None = Query(None, alias="footage", description="comma list of footage statuses"),
    caller: Caller = Depends(require("desk.view", ITEM_PAGES)), db: Session = Depends(get_db),
):
    """full=true adds each item's text, files and messages, so the desk can open any of them without another call;
    it needs page.inbox (403 otherwise), and so does matching q against the story text (without it q skips the body).
    review_state is one state or a comma list (e.g. pending,held).
    from, to, before and the order (newest first) use each item's list_at (LIST_AT): a merge target is placed by its
    newest piece. Page with before = the last item's list_at (next_before gives exactly that), or a millisecond after
    the oldest list_at seen, never received_at. Merged stories are never listed nor counted ('merged' is not a
    review_state filter or count).
    counts (one per review state, plus all) use the same kind, from, to and district filters;
    kind_counts covers the from/to window only."""
    inbox = caller.can("page.inbox")
    if full and not inbox:
        raise HTTPException(403, "You cannot open the inbox, so full=true (story text, files, messages) is refused.")
    kinds = ITEM_KINDS if (kind or "").strip().lower() == "all" else (_csv(kind, ITEM_KINDS, "kind") or ["story"])
    districts = _csv(district, None, "district", upper=True)
    footages = _csv(footage_status, FOOTAGE_STATES, "footage")
    _aware(from_, "from")
    _aware(to, "to")
    review_states = _csv(review_state, DESK_STATES, "review_state")

    latest = LIST_AT
    base = [Item.intake_state != "collecting" if not intake_state else Item.intake_state == intake_state,
            Item.merged_into.is_(None)]  # a merged story is shown inside the story it was merged into
    if from_:
        base.append(latest >= from_)
    if to:
        base.append(latest < to)
    window = list(base)
    base.append(Item.kind.in_(kinds))
    if districts:
        base.append(Item.district_code.in_(districts))

    stmt = select(Item, latest.label("latest_at")).where(*base)
    if review_states:
        stmt = stmt.where(Item.review_state.in_(review_states))
    if footages:
        stmt = stmt.where(Item.footage_status.in_(footages))
    if source:
        stmt = stmt.where(Item.source == source)
    if q:
        like = f"%{q}%"
        fields = [Item.headline, Item.slug, Item.sender_name, Item.reporter_slug] + ([Item.body] if inbox else [])
        stmt = stmt.where(or_(*(f.ilike(like) for f in fields)))
    if before:
        stmt = stmt.where(latest < before)
    stmt = stmt.options(selectinload(Item.reviewer), selectinload(Item.story_event))  # one query per page, not per row
    if full:
        stmt = stmt.options(selectinload(Item.media), selectinload(Item.messages), selectinload(Item.decisions))
    page = db.execute(stmt.order_by(latest.desc(), Item.id.desc()).limit(limit)).all()
    items = [row[0] for row in page]

    by_state = dict(db.execute(select(Item.review_state, func.count()).where(*base).group_by(Item.review_state)).all())
    by_kind = dict(db.execute(select(Item.kind, func.count()).where(*window).group_by(Item.kind)).all())
    rows = footage_previews.rows_for(db, items) if full else None  # one query for the page's footage previews
    unread = reads.unread_counts(db, caller.user.id, [i.id for i in items])  # one query, the caller's own
    dupes = duplicates.matches_for(db, [i.id for i in items])  # one query: possible duplicates, best first
    cameras = camera_links.of(db, [i.id for i in items]) if full and camera.enabled() else {}  # one query
    merged = merged_from_of(db, [i.id for i in items]) if inbox else {}  # one query: the stories merged into each
    quoted = quoted_of(db, items) if full else None  # two queries: the messages that replies on this page answer
    return {"items": [{**item_out(i, full=full, desk=True, footage_rows=rows, merged_from=merged, inbox=inbox,
                                  cameras=cameras, quoted=quoted),
                       "unread_count": unread.get(i.id, 0),
                       "duplicates": dupes.get(i.id, [])}
                      for i in items],
            "next_before": page[-1].latest_at.isoformat() if len(items) == limit else None,
            "counts": {**{s: by_state.get(s, 0) for s in DESK_STATES}, "all": sum(by_state.values())},
            "kind_counts": {k: by_kind.get(k, 0) for k in ITEM_KINDS}}


@router.get("/items/{item_id}")
def get_item(item_id: uuid.UUID, caller: Caller = Depends(require("desk.view", ("page.inbox",))),
             db: Session = Depends(get_db)):
    return {"item": _item_json(db, caller, _item(db, item_id))}


@router.get("/items/{item_id}/events")
def item_events(item_id: uuid.UUID, q: str = Query("", max_length=80),
                caller: Caller = Depends(require("desk.review")), db: Session = Depends(get_db)):
    """Events the desk can put the story under in Edit tags: the story's district's recent ones, newest first, or
    those whose name has q (review 23: picking an event instead of retyping its name, which made a second one)."""
    return {"events": brain_tags.recent_events(db, _item(db, item_id), q)}


# --- per-person read / unread (app/services/reads.py) ---------------------------------------------------

def _read_state(item_id: uuid.UUID, caller: Caller, db: Session, mark) -> dict:
    item = _item(db, item_id)
    mark(db, caller.user.id, item.id)
    db.commit()
    return {"unread_count": reads.unread_counts(db, caller.user.id, [item.id]).get(item.id, 0)}


@router.post("/items/{item_id}/read")
def mark_read(item_id: uuid.UUID, caller: Caller = Depends(require("desk.view", ("page.inbox",))),
              db: Session = Depends(get_db)):
    """The caller has opened the story: every message so far is read, for them only. Idempotent."""
    return _read_state(item_id, caller, db, reads.mark_read)


@router.post("/items/{item_id}/unread")
def mark_unread(item_id: uuid.UUID, caller: Caller = Depends(require("desk.view", ("page.inbox",))),
                db: Session = Depends(get_db)):
    """The caller marks the story unread (at least 1), for them only, until they read it again. Idempotent."""
    return _read_state(item_id, caller, db, reads.mark_unread)


BODY_MAX = 40000  # characters (owner, 25 Dec 2026); the reporter portal keeps its own limit


def _body_fits(text: str) -> None:
    """422 when the story is too long. It is never cut: the desk shortens it."""
    if len(text) > BODY_MAX:
        raise HTTPException(422, f"The story text is {len(text):,} characters, {len(text) - BODY_MAX:,} over the limit of "
                                 f"{BODY_MAX:,}. Shorten it; nothing was cut.")


class ItemPatch(BaseModel):
    version: int
    headline: str | None = Field(default=None, max_length=160)
    body: str | None = None  # at most BODY_MAX, checked in the endpoint: the desk is told how much is over
    slug_subject: str | None = Field(default=None, max_length=80)
    story_type: str | None = None
    reporter_id: uuid.UUID | None = None
    category: str | None = None
    priority: str | None = None
    tags: list[str] | None = Field(default=None, max_length=10)
    city_code: str | None = None  # this story's location, if not the reporter's city
    slug: str | None = None  # set by hand (any form, made folder-safe); stops automatic rebuilds
    # Brain tags (stage A2). Each one sent becomes source "human"; confirm_tags marks tags right without changing them
    beat: str | None = None
    event_id: uuid.UUID | None = None  # an existing event (story_events); null clears it
    event_name: str | None = Field(default=None, max_length=160)  # a new event in this story's district
    entities: list[str] | None = Field(default=None, max_length=brain_tags.MAX_ENTITIES)
    urgency: str | None = None
    sensitivity: str | None = None
    district_code: str | None = None
    confirm_tags: list[str] | None = Field(default=None, max_length=len(brain_tags.TAGS))


_TAG_FIELDS = {"beat", "event_id", "event_name", "entities", "urgency", "sensitivity", "district_code"}


# Columns that are NOT NULL on items: leaving the field out keeps it, an explicit null is a 422 (not a 500)
_NOT_NULL_FIELDS = ("headline", "body", "priority", "tags")


def _types(value: str) -> str:
    kind = story_types(value)
    if kind is None:
        raise HTTPException(422, f"story_type must be one of {', '.join(STORY_TYPES)}, or up to {TYPES_MAX} of them joined with _ (AV_AVB).")
    return kind


@router.patch("/items/{item_id}")
def edit_item(item_id: uuid.UUID, patch: ItemPatch, caller: Caller = Depends(require("desk.review")),
              db: Session = Depends(get_db)):
    """Edit the draft. `version` must match, so two editors cannot overwrite each other (409)."""
    item = _item(db, item_id, lock=True, caller=caller)
    if patch.version != item.version:
        raise HTTPException(409, "Someone else changed this story. Reload it and try again.")
    nulls = [f for f in _NOT_NULL_FIELDS if f in patch.model_fields_set and getattr(patch, f) is None]
    if nulls:
        raise HTTPException(422, f"{', '.join(nulls)} cannot be null; leave the field out to keep it "
                                 "(an empty headline or body is \"\").")
    if patch.story_type is not None:
        patch.story_type = _types(patch.story_type)
    if patch.category is not None and patch.category not in CATEGORIES:
        raise HTTPException(422, f"category must be one of {', '.join(CATEGORIES)}.")
    if patch.priority is not None and patch.priority not in PRIORITIES:
        raise HTTPException(422, f"priority must be one of {', '.join(PRIORITIES)}.")
    if patch.body is not None and patch.body != item.body:  # a longer one that arrived so is never touched
        _body_fits(patch.body)
    if patch.city_code == "":
        patch.city_code = None  # back to the reporter's city
    if patch.city_code:
        patch.city_code = patch.city_code.upper()
        if not db.scalar(select(Location.code).where(Location.code == patch.city_code, Location.active)):
            raise HTTPException(422, f"Unknown location code {patch.city_code}.")
    if patch.tags is not None:
        patch.tags = clean_tags(patch.tags)
    before, old_type = _edit_snapshot(item), item.story_type
    fields = patch.model_dump(exclude_unset=True, exclude={"version", "slug", "confirm_tags", *_TAG_FIELDS})
    tag_values = patch.model_dump(exclude_unset=True, include=_TAG_FIELDS)
    if "reporter_id" in fields and fields["reporter_id"] is not None and db.get(Reporter, fields["reporter_id"]) is None:
        raise HTTPException(422, "Unknown reporter.")
    for key, value in fields.items():
        setattr(item, key, value)
    db.flush()
    db.refresh(item)  # reload the reporter relationship
    if {"reporter_id", "city_code"} & fields.keys():
        reporter_linked(db, item)  # kind (a known reporter's mail is a story), district, footage search
    if tag_values or patch.confirm_tags:  # after reporter_linked, so a district the desk sets is the one kept
        brain_tags.apply(db, item, tag_values, patch.confirm_tags)
    if {"headline", "body"} & fields.keys():
        district_suggest.refresh(db, item)  # the text changed: so may the suggestion (none once decided)

    old_slug, old_folder = item.slug, item.ftp_folder
    slug_inputs_changed = bool({"slug_subject", "story_type", "reporter_id", "city_code"} & fields.keys())
    if patch.slug is not None:
        item.slug, item.slug_edited = same_slug_ci(db, item, _typed_slug(patch.slug)), True  # a slug in use shares its folder
    elif slug_inputs_changed and item.reporter_id and not item.slug_edited and (old_slug or item.slug_subject):
        # The words stay, the changed part follows; a story without a slug gets one when the desk asks for it
        words = house_words(old_slug, old_type)
        try:
            item.slug = slug_for(db, item, words) if words or item.slug_subject or item.reporter_slug else old_slug
        except SlugError as e:
            raise HTTPException(422, str(e))
    _refuse_slug_change(db, item, old_slug)
    if item.slug and item.slug != old_slug:
        # The new slug's files must fit FTP_PATH_MAX: in the renamed folder (its place kept), or where the upload will
        # most likely save them; refused here, before a rename or an upload could fail on it
        too_long = (ftp.path_too_long(renamed_folder(ftp.clean_path(old_folder), item.slug, "DDMMYY"))
                    if old_folder else save_path_note(db, item, item.slug))
        if too_long:
            raise HTTPException(422, too_long.replace(" Nothing was saved.", ""))

    # A reporter lets finalize build the slug; a hand-typed slug is enough on its own (unknown senders)
    if item.intake_state == "needs_desk" and (item.reporter_id or item.slug):
        schedule_finalize(db, item)  # builds the slug (if needed) and uploads
    elif old_folder and item.slug != old_slug:
        enqueue(db, "ftp_rename", {"item_id": str(item.id), "old_folder": old_folder})

    if {"headline", "body", "reporter_id"} & fields.keys() and item.intake_state != "collecting":
        # typing saves often: one check a little later; the reporter decides whose stories it is compared with
        duplicates.queue(db, item, delay=20)
        if {"headline", "body"} & fields.keys() and get_settings().brain_embeddings_enabled:
            # stage B compares meaning: the embedding follows the text (off in phase 1)
            enqueue(db, "brain_embed", {"item_id": str(item.id)}, dedupe_key=f"brain_embed:{item.id}", delay=20)
    item.version += 1
    db.add(Audit(actor_id=caller.user.id, action="item.edit", target_type="item", target_id=str(item.id),
                 before=before, after=_edit_snapshot(item)))
    item_changed(db, item)
    db.commit()
    return {"item": item_out(item, full=caller.can("page.inbox"), desk=True)}


class SlugIn(BaseModel):
    """The story as it stands in the desk's New story panel; none of it need be saved yet."""
    text: str = Field(default="", max_length=21000)  # the start of a long story is enough for its slug
    reporter_id: uuid.UUID | None = None
    city_code: str | None = Field(default=None, max_length=8)
    story_type: str | None = Field(default=None, max_length=40)  # several are joined: AV_AVB
    item_id: uuid.UUID | None = None  # the message it is made from
    tried: list[Annotated[str, Field(max_length=200)]] = Field(default_factory=list, max_length=60)
    # A reporter being added now, saved only when the story is sent: the code they will get, so the slug ends with it
    new_reporter: str | None = Field(default=None, max_length=16, pattern=r"^[A-Za-z0-9]+$")
    new_reporter_name: str | None = Field(default=None, max_length=120)  # and the name it is made from
    # Only the district, type or reporter changed: the slug again with these words, the model is not asked
    words: str | None = Field(default=None, max_length=200)


@router.post("/slug/generate")
def generate_new_slug(body: SlugIn, caller: Caller = Depends(require("desk.review", ("page.inbox",))), db: Session = Depends(get_db)):
    """The Generate button in New story: the rules pick the words, the trained model improves them, the rules build the
    slug, dated today. It needs a reporter and a visual type (owner, 25 Dec 2026). Each press gives other words than those in `tried`. Nothing is saved. {"choice": {"slug", "subject", "model"}};
    "model" false: the rules alone made it. {"choice": null}: nothing new, or "busy": true, the model has a queue."""
    if body.story_type:
        body.story_type = _types(body.story_type)
    reporter = db.get(Reporter, body.reporter_id) if body.reporter_id else None
    if reporter is None and not body.new_reporter:
        raise HTTPException(422, "Add the reporter name from the dropdown first.")
    if not body.story_type:
        raise HTTPException(422, "Select the visual type first.")
    item = _item(db, body.item_id) if body.item_id else None
    ask = SlugAsk(text=body.text.strip(), received_at=item.received_at if item else now(), dated=now(),
                  story_type=body.story_type,
                  city=body.city_code or (reporter.city_code if reporter else None),
                  reporter_id=reporter.id if reporter else None,
                  slug_code=reporter.slug_code if reporter else (body.new_reporter or "").upper() or None,
                  signs=name_in_slug(db, reporter, body.new_reporter_name, body.new_reporter),
                  name=reporter.name if reporter else None, emails=tuple(reporter.email_list) if reporter else (),
                  sender=item.sender_contact if item else None, item_id=item.id if item else None)
    if body.words:
        db.rollback()
        try:
            return {"choice": {"slug": ask.slug(body.words), "subject": body.words, "model": False}}
        except SlugError as e:
            raise HTTPException(422, str(e))
    try:
        choice = slug_idea(db, ask, body.tried, release=db.rollback)  # the connection goes back before the model is asked
    except MagicBusy:
        return {"choice": None, "busy": True}
    finally:
        db.rollback()
    return {"choice": choice and {k: choice[k] for k in ("slug", "subject", "model")}}


class MagicIn(BaseModel):
    # the slug on screen and the magic ones shown before
    tried: list[Annotated[str, Field(max_length=200)]] = Field(default_factory=list, max_length=60)


@router.post("/items/{item_id}/slug/magic")
def magic_slug(item_id: uuid.UUID, body: MagicIn, caller: Caller = Depends(require("desk.review")),
               db: Session = Depends(get_db)):
    """The magic button: a slug with different subject words (date, city, type and reporter stay). Nothing is saved:
    the desk puts it in the Slug field, where it is edited and saved like a typed one. {"choice": null}: nothing new."""
    item = _item(db, item_id)
    if latest_story(db, item) is not None:  # in the Octopus feed: the slug is frozen (_refuse_slug_change)
        db.rollback()
        return {"choice": None, "locked": True}
    try:
        choice = slug_magic(db, item, body.tried, release=db.rollback)  # the connection goes back before the model is asked
    except MagicBusy:  # two other magic requests are using the model: try again in a moment
        db.rollback()
        return {"choice": None, "busy": True}
    db.rollback()
    return {"choice": choice}


@router.post("/items/{item_id}/slug/generate")
def generate_slug(item_id: uuid.UUID, caller: Caller = Depends(require("desk.review")), db: Session = Depends(get_db)):
    """Opening a story that has a reporter but no slug yet: build it now (rules + trained model), as picking the reporter
    does, and let the story move on (finalize). 422 without a visual type, as the Generate button. It stays an ordinary slug: editable, and the magic button changes it.
    Does nothing for a story that already has a slug, has no reporter, or whose reporter typed the slug."""
    item = _item(db, item_id, caller=caller)  # not locked yet: the model answers first, without holding the story or a connection
    if item.slug or item.reporter_id is None or item.reporter_slug or latest_story(db, item) is not None:
        return {"item": item_out(item, full=caller.can("page.inbox"), desk=True)}
    if not item.story_type:
        raise HTTPException(422, "Select the visual type first.")
    picked = _picked_subject(db, item, item.reporter, release=db.rollback)  # the connection goes back before the model is asked
    item = _item(db, item_id, lock=True, caller=caller)  # now lock, and look again: another tab or the worker may have been first
    if item.slug or item.reporter_id is None or item.reporter_slug or latest_story(db, item) is not None:
        return {"item": item_out(item, full=caller.can("page.inbox"), desk=True)}
    before = _snapshot(item)
    try:
        item.slug = slug_for(db, item, picked)
    except SlugError as e:
        raise HTTPException(422, str(e))
    too_long = save_path_note(db, item, item.slug)  # the same check as a slug typed in edit_item
    if too_long:
        raise HTTPException(422, too_long.replace(" Nothing was saved.", ""))
    if item.intake_state == "needs_desk":
        schedule_finalize(db, item)
    item.version += 1
    db.add(Audit(actor_id=caller.user.id, action="item.slug_generate", target_type="item", target_id=str(item.id),
                 before=before, after=_snapshot(item)))
    item_changed(db, item)
    db.commit()
    return {"item": item_out(item, full=caller.can("page.inbox"), desk=True)}


@router.post("/items/{item_id}/slug/reset")
def reset_slug(item_id: uuid.UUID, caller: Caller = Depends(require("desk.review")), db: Session = Depends(get_db)):
    """Drop a hand-typed slug and rebuild it from the reporter, city, subject and type."""
    item = _item(db, item_id, lock=True, caller=caller)
    before, old_slug, old_folder = _snapshot(item), item.slug, item.ftp_folder
    item.slug_edited = False
    try:
        item.slug = slug_for(db, item)
    except SlugError as e:
        raise HTTPException(422, str(e))
    _refuse_slug_change(db, item, old_slug)
    if old_folder and item.slug != old_slug:
        too_long = ftp.path_too_long(renamed_folder(ftp.clean_path(old_folder), item.slug, "DDMMYY"))
        if too_long:  # the same check as a slug typed in edit_item
            raise HTTPException(422, too_long.replace(" Nothing was saved.", ""))
        enqueue(db, "ftp_rename", {"item_id": str(item.id), "old_folder": old_folder})
    item.version += 1
    db.add(Audit(actor_id=caller.user.id, action="item.slug_reset", target_type="item", target_id=str(item.id),
                 before=before, after=_snapshot(item)))
    item_changed(db, item)
    db.commit()
    return {"item": item_out(item, full=caller.can("page.inbox"), desk=True)}


# --- decisions --------------------------------------------------------------------------------

# Every decision is a training label (models.Decision). How the item's review_state moves:
#   pending -> approved | rejected | held | sent_back | duplicate
#   held    -> approved | rejected | sent_back | duplicate   (hold parks a story; it is not a verdict)
#   rejected | held | sent_back | duplicate -> pending        (reopen; an approved story is already in the feed)
#   sent_back -> pending also when the reporter's email reply lands in the thread (app/intake.py, audit only)

MAX_SECONDS_ON_ITEM = 86400


class DecisionIn(BaseModel):
    """What any decision may carry. The body is optional, so an older desk that sends nothing still works."""
    note: str | None = Field(default=None, max_length=1000)
    seconds_on_item: int | None = None  # from opening the item to deciding; clamped to 0..86400
    opened_at: datetime | None = None  # used when seconds_on_item is not sent (ISO with offset)
    tags_confirmed: bool = False  # the desk's quick "tags are right": every tag becomes human, unchanged


class RejectIn(DecisionIn):
    reason: str  # a reject_reasons code


class ApproveIn(DecisionIn):
    approve_reason: str | None = None  # an approve_reasons code
    importance: int | None = Field(default=None, ge=1, le=5)
    # The story's district, picked at Approve (DISTRICT_AT_APPROVE). district_code is applied whenever sent, with
    # the switch on or off; no_district (the files go to Vartamaan_DND) counts only with the switch on (ignored when
    # off), and is a 422 for a story that already has a district.
    district_code: str | None = Field(default=None, max_length=8)
    no_district: bool = False
    # A place's own folder inside the district's (GET /desk/districts: places); null = the district's usual folder
    place: str | None = Field(default=None, max_length=80)
    # The warnings the desk has read and sends anyway (_check_first). Left out (an older desk): nothing is asked
    confirmed: list[Annotated[str, Field(max_length=32)]] | None = Field(default=None, max_length=10)
    # The story's version on the desk's screen: 409 when it changed since (the reporter edited or deleted a message).
    # Left out (an older desk): not checked
    version: int | None = None


class DistrictIn(BaseModel):
    code: str | None = Field(max_length=8)  # required; null = "No district" (Vartamaan_DND)
    version: int | None = None  # the story's version as the desk has it: 409 when it moved on (as PATCH)


class DuplicateIn(DecisionIn):
    duplicate_of: uuid.UUID


def _seconds(body: DecisionIn | None) -> int | None:
    if body is None:
        return None
    if body.seconds_on_item is not None:
        seconds = body.seconds_on_item
    elif body.opened_at is not None:
        seconds = int((now() - _aware(body.opened_at, "opened_at")).total_seconds())
    else:
        return None
    return max(0, min(MAX_SECONDS_ON_ITEM, seconds))


def _note(body: DecisionIn | None) -> str | None:
    return ((body.note if body else None) or "").strip() or None


def _from(item: Item, allowed: tuple[str, ...], done: str) -> None:
    """409 unless the item is in one of the allowed review states."""
    if item.review_state not in allowed:
        allowed_text = " or ".join(allowed)
        raise HTTPException(409, f"This story is {item.review_state}; only a {allowed_text} story can be {done}.")


def _known(db: Session, model, code: str | None, field: str) -> None:
    """422 unless code is an active row of the lookup table (reject_reasons / approve_reasons)."""
    if code is None or db.scalar(select(model.code).where(model.code == code, model.active)):
        return
    codes = db.scalars(select(model.code).where(model.active).order_by(model.sort_order)).all()
    raise HTTPException(422, f"{field} must be one of {', '.join(codes)}.")


def _switched_on(action: str) -> None:
    """409 unless DESK_ACTIONS lists the action (owner, 2 Dec 2026: approve and reject only). Checked first, before
    the endpoint locks or changes anything."""
    if action not in get_settings().desk_action_list:
        raise HTTPException(409, f"The {action} action is switched off: the desk approves or rejects.")


# Not decided yet: approve and reject take any of these (sent_back: an older desk's send-back, still waiting)
UNDECIDED = ("pending", "held", "sent_back")


def _decide(db: Session, caller: Caller, item: Item, action: str, snapshot: dict, body: DecisionIn | None = None,
            *, reject_reason: str | None = None, approve_reason: str | None = None, importance: int | None = None,
            duplicate_of: uuid.UUID | None = None, story: Story | None = None):
    """Record the decision row and finish the request. snapshot is the item as the desk saw it, taken by the
    endpoint before it changed anything (review_state, reasons, duplicate_of, the story): the label's input must
    not contain the label."""
    _switched_on(action)
    if not db.scalar(select(DecisionAction.code).where(DecisionAction.code == action, DecisionAction.active)):
        raise HTTPException(409, f"The {action} action is switched off.")
    decision = Decision(
        org_id=get_settings().org_id, item_id=item.id, action=action, reject_reason=reject_reason,
        approve_reason=approve_reason, importance=importance, duplicate_of=duplicate_of, note=_note(body),
        user_id=caller.user.id, snapshot=snapshot, seconds_on_item=_seconds(body), was_blind=item.blind)
    if body is not None and body.tags_confirmed:
        brain_tags.confirm_all(item)
    for key, value in brain_tags.decision_fields(db, item).items():  # the training label
        setattr(decision, key, value)
    if action == "approve":  # the copy as it went out
        decision.headline_final, decision.body_final, decision.slug_final = item.headline, item.body, item.slug
        headline, body_text = reporter_copy(db, item)
        decision.headline_changed = edits.headline_changed(headline, item.headline)
        decision.body_edit_distance = edits.edit_distance(body_text, item.body)  # None for a huge rewrite
    db.add(decision)
    item.reviewed_by, item.reviewed_at = caller.user.id, now()
    item.version += 1
    item_changed(db, item)
    db.commit()
    # Loaded before this decision, and the answer shows it; the decisions only go out with full
    full = caller.can("page.inbox")
    db.refresh(item, ["reviewer", "decisions"] if full else ["reviewer"])
    out = {"item": item_out(item, full=full, desk=True)}
    if story:
        out["story"] = story_out(story)
    return out


@router.get("/meta")
def meta(caller: Caller = Depends(require("desk.view", ("page.inbox",))), db: Session = Depends(get_db)):
    """The desk's pick lists with English and Hindi labels: active rows only, in sort_order."""
    def rows(model, *extra: str) -> list[dict]:
        stmt = select(model).where(model.active).order_by(model.sort_order, model.code)
        return [{"code": r.code, "label_en": r.label_en, "label_hi": r.label_hi, **{k: getattr(r, k) for k in extra}}
                for r in db.scalars(stmt)]
    on = set(get_settings().desk_action_list)
    return {"actions": [a for a in rows(DecisionAction, "target") if a["code"] in on], "reject_reasons": rows(RejectReason, "owner"),
            "approve_reasons": rows(ApproveReason), "review_states": list(DESK_STATES),
            "story_types": list(STORY_TYPES), "categories": list(CATEGORIES), "priorities": list(PRIORITIES),
            "max_seconds_on_item": MAX_SECONDS_ON_ITEM, "brain": _brain_meta(),
            "district": {"suggest": get_settings().district_suggest_enabled,
                         "at_approve": get_settings().district_at_approve,
                         "no_district": not get_settings().save_in_districts_only},
            "camera": camera.enabled()}


NO_DISTRICT_REFUSED = "Pick a district: nothing is saved outside the district folders."
DISTRICT_NEEDED = "Pick the story's district, or choose No district (Vartamaan_DND)."


def _district_code(db: Session, value: str | None) -> str | None:
    """A district code the desk sent: upper case, 422 unless an active location. Blank = none."""
    code = (value or "").strip().upper() or None
    if code and not db.scalar(select(Location.code).where(Location.code == code, Location.active)):
        raise HTTPException(422, f"Unknown district {code}.")
    return code


def _decide_district(db: Session, caller: Caller, item: Item, code: str | None) -> None:
    """The desk's district decision: code = that district, None = "No district" (the files go to Vartamaan_DND).
    Either way the district tag becomes human (assign_district never overwrites it) and the suggestion is cleared.
    The slug is not touched (it is frozen once a story exists). Audited as item.district. The same decision made
    again changes nothing (no version bump, no audit row)."""
    if code == item.district_code and district_suggest.decided(item):
        return
    before = _edit_snapshot(item)
    if code != item.district_code:
        item.place_folder = None  # a place of the other district
    brain_tags.apply(db, item, {"district_code": code})
    item.version += 1
    db.add(Audit(actor_id=caller.user.id, action="item.district", target_type="item", target_id=str(item.id),
                 before=before, after=_edit_snapshot(item)))


def _brain_meta() -> dict | None:
    """The tag choices (stage A2; the beat list is a draft in app/brain/brain_config.json) and whether the desk shows
    the tag row. A missing or broken config file gives null here, never a broken /desk/meta."""
    try:
        beats = list(brain_config.load().beats)
    except Exception:  # noqa: BLE001  logged; the rest of the desk's pick lists must still load
        log.exception("brain config could not be read: the desk gets no tag choices")
        return None
    return {"tags_ui": get_settings().brain_tags_ui_enabled, "tags": list(brain_tags.TAGS), "beats": beats,
            "urgency": list(brain_config.URGENCY), "sensitivity": list(brain_config.SENSITIVITY),
            "max_entities": brain_tags.MAX_ENTITIES}


def _place(location: Location | None, value: str | None) -> str | None:
    """The place folder the desk picked, spelled as in the district's list or, in a district sorted by tehsil (Jaipur
    Rural), as its tehsil folder on the drive. 422 for one that is neither."""
    wanted = (value or "").strip()
    if not wanted:
        return None
    found = next((k for k in places_of(location) if k.casefold() == wanted.casefold()), None)
    if found is None and location is not None:
        found = next((t for t in _tehsils_of(location) if t.casefold() == wanted.casefold()), None)
    if found is None:
        raise HTTPException(422, f"{wanted} is not a place in {location.name if location else 'this district'}.")
    return found


_TEHSILS: dict[str, tuple[float, list[str]]] = {}  # district code -> (read at, its tehsil folders): the drive is slow
_TEHSILS_KEEP = 300.0


def _tehsils_of(location: Location) -> list[str]:
    """The tehsil folders of a district sorted by tehsil (save_place.tehsils), read from the drive at most every 5
    minutes; [] for any other district, and when the drive does not answer."""
    import time

    if not location.ftp_folder:
        return []
    kept = _TEHSILS.get(location.code)
    if kept and time.monotonic() - kept[0] < _TEHSILS_KEEP:
        return kept[1]
    top = ftp._write_root_for(location.ftp_folder)
    if top is None:
        return []
    try:
        remote = ftp.connect()
    except Exception as e:  # noqa: BLE001  the drive is away: no tehsil list, the slug may still name one
        log.warning("tehsil folders of %s not read: %s", location.code, e)
        return []
    try:
        found = save_place.tehsils(save_place.Lister(remote), top[1:], now().astimezone(IST).date()) or []
    except Exception:  # noqa: BLE001  logged; the desk still has the district's main folder
        log.exception("tehsil folders of %s could not be read", location.code)
        return []
    finally:
        remote.close()
    _TEHSILS[location.code] = (time.monotonic(), found)
    return found


def _check_first(db: Session, item: Item) -> list[dict]:
    """What the desk should know before this story goes to Octopus (owner, 24 Dec 2026): [{code, message}]. None of it
    stops a story for good: the desk reads it and sends anyway, or goes back."""
    out = []
    failed = [m.original_name or m.file_name or "a file" for m in item.media if m.state == "failed" and m.left_out_at is None]
    if failed:
        names = ", ".join(failed[:3]) + (f" and {len(failed) - 3} more" if len(failed) > 3 else "")
        out.append({"code": "files_failed", "message": f"{len(failed)} {'file' if len(failed) == 1 else 'files'} did not download and will be missing: {names}."})
    killed = select(Story.item_id).where(Story.kind == "kill")
    twin = db.execute(select(Item.headline, Item.reviewed_at).where(
        func.lower(Item.slug) == item.slug.lower(), Item.id != item.id, Item.org_id == item.org_id,
        Item.review_state == "approved", Item.id.not_in(killed)).order_by(Item.reviewed_at.desc()).limit(1)).first()
    if twin:
        name = (twin.headline or "").strip()[:80].rstrip(". ।")
        out.append({"code": "same_slug", "message": "Another story already went to Octopus with this slug" + (f": {name}" if name else "")
                    + ". Both stories' files would be in one folder."})
    here = item.district.ftp_folder if item.district else None
    city = db.get(Location, item.city_code) if item.city_code and item.city_code != item.district_code else None
    if city is not None and here and (city.ftp_folder or "").casefold() != here.casefold():
        out.append({"code": "location_district", "message": f"The location is {city.name}, but the story will be saved in the "
                    f"{item.district.name} folder. Octopus will be given {item.district.name}."})
    words = re.split(r"[_\s]+", item.slug.strip())
    named = district_service.match_token(words[1], district_service.load(db)) if len(words) > 2 else None
    own = (item.district.ftp_folder or "").casefold() if item.district else ""
    if named and own and named.ftp_folder and named.ftp_folder.casefold() != own:  # shared folders (Salumbar in Udaipur) are the same place
        out.append({"code": "slug_district", "message": f"The slug says {named.name}, but the story is in the {item.district.name} folder."})
    return out


def _refuse_same_slug_today(db: Session, item: Item) -> None:
    """409 when another story was sent today (IST) with this slug: two stories of one day never share it (owner, 25 Dec 2026).
    A withdrawn (killed) one does not count, nor one of an earlier day (_check_first says that one). Two approvals of the
    same slug at once: the second waits here for the first."""
    db.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"slug-sent:{item.slug.lower()}"))))
    why = _slug_sent_today(db, item.slug, [item.id])
    if why:
        raise HTTPException(409, why)


def _slug_sent_today(db: Session, slug: str, leave_out: list[uuid.UUID]) -> str | None:
    """Why this slug cannot be sent today: another story (none of leave_out) was sent with it today (IST) and not
    withdrawn. None when it is free."""
    today = now().astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    twin = db.execute(select(Item.headline).where(
        func.lower(Item.slug) == slug.strip().lower(), Item.id.not_in(leave_out or [uuid.uuid4()]),
        Item.org_id == get_settings().org_id, Item.review_state == "approved", Item.reviewed_at >= today,
        Item.id.not_in(select(Story.item_id).where(Story.kind == "kill"))).limit(1)).first()
    if not twin:
        return None
    name = (twin.headline or "").strip()[:80].rstrip(". ।")
    return "Another story was sent today with this slug" + (f": {name}" if name else "") + ". Change the slug, then send again."


class SendCheckIn(BaseModel):
    """The New story panel before Send changes anything (owner, 26 Dec 2026): a refused Send leaves no story made, and
    no messages combined."""
    slug: str = Field(min_length=1, max_length=200)
    item_ids: list[uuid.UUID] = Field(default_factory=list, max_length=50)  # the messages in the draft
    district_code: str | None = Field(default=None, max_length=8)
    place: str | None = Field(default=None, max_length=200)
    footage_path: str | None = Field(default=None, max_length=1000)
    files: bool = False  # the story has files of its own to save (from its messages or the PC)


@router.post("/send-check")
def send_check(body: SendCheckIn, caller: Caller = Depends(require("desk.review")), db: Session = Depends(get_db)):
    """What would stop Send, asked before anything is saved: {"problem": a sentence, or null}. The same checks as
    approve: a slug sent today already, and a district with no folder for the story. Nothing is changed."""
    from app.tasks import _story_day

    why = _slug_sent_today(db, body.slug, body.item_ids)
    if why:
        return {"problem": why}
    if not get_settings().save_in_districts_only:
        return {"problem": None}
    code = (body.district_code or "").strip().upper()
    location = db.get(Location, code) if code else None
    if location is None:
        return {"problem": None}  # approve asks for the district itself
    if body.footage_path and not body.files:
        return {"problem": None}  # the footage is on the drive and nothing else is saved
    first = db.scalar(select(Item).where(Item.id.in_(body.item_ids)).order_by(Item.received_at).limit(1)) if body.item_ids else None
    try:
        sub = _place(location, body.place)
    except HTTPException as e:
        return {"problem": str(e.detail)}
    story = SimpleNamespace(slug=body.slug.strip(), reporter_slug=first.reporter_slug if first else None,
                            parsed=dict(first.parsed or {}) if first else {})
    if first is not None:
        day = _story_day(SimpleNamespace(id=first.id, received_at=first.received_at, slug=story.slug, reporter_slug=first.reporter_slug,
                                         parsed=story.parsed))
    else:
        day = now().astimezone(IST).date()
    spot = SimpleNamespace(ftp_folder=location.ftp_folder, name=location.name)
    db.rollback()  # no connection is held while the drive answers
    return {"problem": save_place.refusal(story, spot, day, sub)}


def _no_folder(db: Session, item: Item, district_code: str | None, place: str | None = None) -> str | None:
    """Why the story cannot be saved in its district's own folder (save_place.refusal). None for a story that saves
    nothing: its folder is set already, or the reporter's footage is on the drive and it has no files of its own."""
    from app.tasks import _story_day

    location = db.get(Location, district_code) if district_code else item.district
    if location is not None and _saves_nothing(item):
        return None
    # The drive may be slow: no row lock and no database connection is held while it is read
    story = SimpleNamespace(slug=item.slug, reporter_slug=item.reporter_slug, parsed=dict(item.parsed or {}))
    spot = SimpleNamespace(ftp_folder=location.ftp_folder, name=location.name) if location is not None else None
    sub, day = _place(location, place), _story_day(item)
    db.rollback()
    return save_place.refusal(story, spot, day, sub)


def _saves_nothing(item: Item) -> bool:
    """Approving saves no files: the folder is set already, or the footage is on the drive and there are no other files."""
    return bool(item.ftp_folder) or (item.footage_status in ("found", "manual") and bool(item.footage_path)
                                     and all(m.left_out_at for m in item.media))


def _saves_as(item: Item) -> tuple:
    """What decides a story's folder: changed while the drive was read, the check says nothing about it any more."""
    return item.district_code, item.slug, item.reporter_slug, item.ftp_folder


@router.post("/items/{item_id}/approve")
def approve(item_id: uuid.UUID, body: ApproveIn | None = None, caller: Caller = Depends(require("desk.review")),
            db: Session = Depends(get_db)):
    """Approve = publish. The story enters the Octopus feed as soon as the item's files are on FTP.
    Optional body: approve_reason, importance 1-5, note, seconds_on_item / opened_at."""
    _switched_on("approve")
    body = body or ApproveIn()
    _known(db, ApproveReason, body.approve_reason, "approve_reason")
    district_code = _district_code(db, body.district_code)
    if district_code and body.no_district:
        raise HTTPException(422, "Send district_code or no_district, not both.")
    if body.no_district and get_settings().save_in_districts_only:
        raise HTTPException(422, NO_DISTRICT_REFUSED)
    why = checked = None
    if get_settings().save_in_districts_only:
        seen = _item(db, item_id)
        if seen.slug and seen.review_state in UNDECIDED:
            checked = _saves_as(seen)
            why = _no_folder(db, seen, district_code, body.place)
        db.rollback()  # the lock below reads the story again: never the copy from before the check
    item = _item(db, item_id, lock=True, caller=caller)
    _from(item, UNDECIDED, "approved")
    if body.version is not None and body.version != item.version:
        raise HTTPException(409, "This story changed after you read it. Read it again, then send it.")
    if not item.slug:
        raise HTTPException(409, item.intake_note or "The story has no slug yet.")
    if not item.body.strip():
        raise HTTPException(409, "The story has no text.")
    _body_fits(item.body)
    _refuse_same_slug_today(db, item)
    if get_settings().district_at_approve and body.no_district and item.district_code is not None:
        raise HTTPException(422, f"This story's district is {item.district_code}: no_district is only for a story "
                                 "with no district. Send district_code to change it.")
    at_approve = get_settings().district_at_approve and item.district_code is None
    if at_approve and not district_code and not body.no_district and not district_suggest.decided(item):
        raise HTTPException(409, {"code": "district_needed", "message": DISTRICT_NEEDED,
                                  "suggestion": district_suggest.shown(item)})
    if checked is not None and checked != _saves_as(item):
        raise HTTPException(409, "Someone else changed this story. Reload it and try again.")
    if why:
        raise HTTPException(409, {"code": "district_needed", "message": why, "suggestion": district_suggest.shown(item)})
    snapshot = _snapshot(item)  # as the desk saw it: the district picked now is part of the label, not its input
    if district_code:
        _decide_district(db, caller, item, district_code)
    elif at_approve and body.no_district and not district_suggest.decided(item):
        _decide_district(db, caller, item, None)
    db.flush()
    db.refresh(item, ["district"])
    place = _place(item.district, body.place)
    # Kept only where it decides something: files still to be saved, or a portal story's folder about to move
    item.place_folder = place if moves_on_approve(item) or not _saves_nothing(item) else None
    if body.confirmed is not None:
        problems = [p for p in _check_first(db, item) if p["code"] not in body.confirmed]
        if problems:
            db.rollback()
            raise HTTPException(409, {"code": "check_first", "message": " ".join(p["message"] for p in problems), "problems": problems})
    item.review_state, item.reject_reason, item.reject_note, item.duplicate_of = "approved", None, None, None
    if moves_on_approve(item) and item.intake_state == "on_ftp":
        start_move(db, item)  # the folder goes to the district's real place first; the feed follows
    story = create_story(db, item, caller.user, "original")
    # FTP_UPLOAD_ON=approve: the files go now, and the story follows once they land. A story whose earlier upload failed
    # is tried again too, so an approved story never waits on a failure nobody retried.
    if item.intake_state in ("ready", "ftp_failed"):
        start_upload(db, item)
    return _decide(db, caller, item, "approve", snapshot, body, approve_reason=body.approve_reason,
                   importance=body.importance, story=story)


@router.post("/items/{item_id}/district")
def set_district(item_id: uuid.UUID, body: DistrictIn, caller: Caller = Depends(require("desk.review")),
                 db: Session = Depends(get_db)):
    """The desk decides an undecided story's district: {"code": "BUN"}, or {"code": null} for "No district" (its
    files go to Vartamaan_DND at Approve). Optional "version": 409 when the story changed meanwhile (as PATCH).
    422 on an unknown or inactive code, 409 once the story is decided."""
    code = _district_code(db, body.code)
    if code is None and get_settings().save_in_districts_only:
        raise HTTPException(422, NO_DISTRICT_REFUSED)
    item = _item(db, item_id, lock=True, caller=caller)
    if body.version is not None and body.version != item.version:
        raise HTTPException(409, "Someone else changed this story. Reload it and try again.")
    # An approved story whose files found no folder (SAVE_IN_DISTRICTS_ONLY) is not stuck: another district saves them
    unsaved = (get_settings().save_in_districts_only and item.review_state == "approved"
               and item.intake_state == "ftp_failed" and not item.ftp_folder)
    if not unsaved:
        _from(item, UNDECIDED, "given a district")
    else:
        item.place_folder = None  # the place may be what was missing: the district's usual folder this time
    _decide_district(db, caller, item, code)
    if unsaved:
        start_upload(db, item)
    item_changed(db, item)
    db.commit()
    return {"item": item_out(item, full=caller.can("page.inbox"), desk=True)}


@router.post("/items/{item_id}/reject")
def reject(item_id: uuid.UUID, body: RejectIn, caller: Caller = Depends(require("desk.review")),
           db: Session = Depends(get_db)):
    """reason: a reject_reasons code; 'other' needs a note saying why; 'duplicate' = we already have this story."""
    _switched_on("reject")
    _known(db, RejectReason, body.reason, "reason")
    if body.reason == "other" and not _note(body):
        raise HTTPException(422, "Reason 'other' needs a note saying why.")
    # A merge target and the stories merged into it are locked together, in id order, as merge and un-merge lock them
    # (no lock-order inversion): the members are read first, then every row locked, then read again under the locks.
    members = merge_service.members_of(db, item_id)
    if members:
        rows = merge_service.lock(db, {item_id, *members}, caller.user.org_id)
        if item_id not in rows:
            raise HTTPException(404, "Item not found.")
        if merge_service.members_of(db, item_id) != members:
            raise HTTPException(409, {"code": "stale", "message": "The merged stories changed. Reload and try again."})
        item = rows[item_id]
        _refuse_merged(item, caller)
    else:
        item = _item(db, item_id, lock=True, caller=caller)
        # A merge that committed between the read above and this lock: the story now holds others, which this path
        # did not lock. A merge locks the target too, so none can land from here on; the desk tries again.
        if merge_service.members_of(db, item_id):
            raise HTTPException(409, {"code": "stale", "message": "Other stories were just merged into this one. "
                                                                  "Reload and try again."})
    _from(item, UNDECIDED, "rejected")
    message = None
    if members and merge_service._on_ftp(db, item):
        # What un-merge refuses (in the feed once, or files on the FTP or going there) cannot move back: rejected with
        # the stories merged into it, which stay merged (their reporters see the reject)
        message = merge_service.KEPT_MERGED
    elif members:
        # The stories merged into it are given back first (pending) and only this one is rejected
        try:
            item, _ = merge_service.unmerge(db, caller.user.id, item.id, None, to_pending=True,
                                            org_id=caller.user.org_id)
        except merge_service.MergeError as e:
            raise HTTPException(e.status, e.detail())
        message = merge_service.LOST_EDITS
    # After the un-merge: the label is for this story's own text and files, not the others' it no longer holds. Its
    # review state is still the one before the reject (an un-merge leaves the target's as it was).
    snapshot = _snapshot(item)
    item.review_state, item.reject_reason, item.reject_note = "rejected", body.reason, _note(body)
    out = _decide(db, caller, item, "reject", snapshot, body, reject_reason=body.reason)
    if message:
        out["message"] = message
    return out


@router.post("/items/{item_id}/hold")
def hold(item_id: uuid.UUID, body: DecisionIn | None = None, caller: Caller = Depends(require("desk.review")),
         db: Session = Depends(get_db)):
    """Park a pending story (review_state held). From there: approve, reject, send back, duplicate or reopen."""
    _switched_on("hold")
    item = _item(db, item_id, lock=True, caller=caller)
    _from(item, ("pending",), "held")
    snapshot = _snapshot(item)
    item.review_state = "held"
    return _decide(db, caller, item, "hold", snapshot, body)


@router.post("/items/{item_id}/send-back")
def send_back(item_id: uuid.UUID, body: DecisionIn | None = None, caller: Caller = Depends(require("desk.review")),
              db: Session = Depends(get_db)):
    """Back to the reporter for more (action needs_more, review_state sent_back). note: what the reporter
    should add; it is kept on the item as reject_note, which the reporter portal shows."""
    _switched_on("needs_more")
    item = _item(db, item_id, lock=True, caller=caller)
    _from(item, ("pending", "held"), "sent back")
    snapshot = _snapshot(item)
    item.review_state, item.reject_reason, item.reject_note = "sent_back", None, _note(body)
    return _decide(db, caller, item, "needs_more", snapshot, body)


@router.post("/items/{item_id}/duplicate")
def duplicate(item_id: uuid.UUID, body: DuplicateIn, caller: Caller = Depends(require("desk.review")),
              db: Session = Depends(get_db)):
    """Mark this item a duplicate of another story (review_state duplicate, items.duplicate_of set).
    The target must not itself be a duplicate (409), so there are no chains or A <-> B cycles."""
    _switched_on("duplicate")
    if body.duplicate_of == item_id:
        raise HTTPException(422, "A story cannot be a duplicate of itself.")
    # Both rows locked, always in id order: two editors marking A -> B and B -> A at once cannot deadlock,
    # and the second one sees the first one's duplicate state.
    rows = {i: db.get(Item, i, with_for_update=True) for i in sorted((item_id, body.duplicate_of))}
    item, target = rows[item_id], rows[body.duplicate_of]
    if item is None:
        raise HTTPException(404, "Item not found.")
    if target is None or target.org_id != item.org_id:
        raise HTTPException(422, "duplicate_of is not a known story.")
    _refuse_merged(item, caller)
    _from(item, ("pending", "held"), "marked a duplicate")
    if target.review_state == "merged" or target.merged_into is not None:
        detail = {"code": "target_merged", "message": "That story is merged into another one: mark this one a "
                                                      "duplicate of the story it was merged into instead."}
        if caller.can("page.inbox"):
            detail["merged_into"] = str(target.merged_into)
        raise HTTPException(409, detail)
    # Stories merged into this one would be hidden inside a duplicate, which never reaches the feed: un-merge first.
    # Both rows are locked, and a merge locks every story it takes, so none can be merged in meanwhile.
    if db.scalar(select(Item.id).where(Item.merged_into == item.id).limit(1)) is not None:
        raise HTTPException(409, {"code": "has_merged",
                                  "message": "Other stories are merged into this one. Un-merge them first, then mark "
                                             "it a duplicate."})
    if target.review_state == "duplicate" or target.duplicate_of is not None:
        root = f" of {target.duplicate_of}" if target.duplicate_of else ""
        raise HTTPException(409, f"That story is itself a duplicate{root}. Mark this one a duplicate of the "
                                 "original instead.")
    # The other end of a chain: this item is already the original of others (B -> A, then A -> C).
    # Safe against a concurrent B -> A: that call locks this row too, so the two are serialised.
    pointing = db.scalars(select(Item.id).where(Item.duplicate_of == item.id).order_by(Item.id).limit(1)).first()
    if pointing is not None:
        raise HTTPException(409, f"Other stories (e.g. {pointing}) are marked duplicates of this one, so it cannot "
                                 "become a duplicate itself. Reopen those first, or mark the other story a duplicate "
                                 "of this one instead.")
    snapshot = _snapshot(item)
    item.review_state, item.reject_reason, item.reject_note = "duplicate", None, _note(body)
    item.duplicate_of = target.id
    return _decide(db, caller, item, "duplicate", snapshot, body, duplicate_of=target.id)


class DuplicateOutcomeIn(BaseModel):
    outcome: str  # confirmed | dismissed


@router.post("/items/{item_id}/duplicates/{other_id}")
def duplicate_outcome(item_id: uuid.UUID, other_id: uuid.UUID, body: DuplicateOutcomeIn,
                      caller: Caller = Depends(require("desk.review")), db: Session = Depends(get_db)):
    """The desk's answer to a duplicate suggestion (either rule): confirmed or dismissed, stored on the pair (training
    data for the threshold later). It changes nothing else: rejecting the copy is still the desk's Reject."""
    from app.brain import dedup
    if body.outcome not in ("confirmed", "dismissed"):
        raise HTTPException(422, "outcome must be confirmed or dismissed.")
    item = _item(db, item_id)
    other = db.get(Item, other_id)
    if other is None or other.org_id != item.org_id:
        raise HTTPException(404, "No such suggestion for this story.")
    if not dedup.set_outcome(db, item.id, other_id, body.outcome, caller.user.id):
        raise HTTPException(404, "No such suggestion for this story.")
    db.add(Audit(actor_id=caller.user.id, action=f"item.duplicate_{body.outcome}", target_type="item",
                 target_id=str(item.id), before=None, after={"other_id": str(other_id), "outcome": body.outcome}))
    # other desks see the answer live; nothing changed for the reporters (review R8)
    item_changed(db, item, reporter=False)
    item_changed(db, other, reporter=False)
    db.commit()
    return {"item_id": str(item.id), "duplicates": duplicates.matches_for(db, [item.id]).get(item.id, [])}


SAME_STORY_MAX = 100  # stories asked about in one call


@router.get("/same-story")
def same_story_suggestions(ids: str = Query(max_length=40 * SAME_STORY_MAX, description="story ids, comma separated"),
                           caller: Caller = Depends(require("desk.view", ("page.inbox",))),
                           db: Session = Depends(get_db)):
    """Pieces of the same story from the same reporter (app/services/same_story.py), for the cards on screen or one open
    story. Combine: POST /desk/items/merge with this story and the picked ones."""
    try:
        wanted = list(dict.fromkeys(uuid.UUID(i) for i in ids.split(",") if i.strip()))
    except ValueError:
        raise HTTPException(422, "ids must be story ids, comma separated.")
    if len(wanted) > SAME_STORY_MAX:
        raise HTTPException(422, f"Ask about at most {SAME_STORY_MAX} stories at a time.")
    return {"items": {str(i): s for i, s in same_story.suggest(db, caller.user.org_id, wanted).items()}}


class SameStoryIn(BaseModel):
    different: bool = True  # false takes the answer back


@router.post("/items/{item_id}/same-story/{other_id}")
def same_story_answer(item_id: uuid.UUID, other_id: uuid.UUID, body: SameStoryIn,
                      caller: Caller = Depends(require("desk.review", ("page.inbox",))), db: Session = Depends(get_db)):
    """The desk says two stories are not the same one: the pair is not suggested again. Neither story changes."""
    if item_id == other_id:
        raise HTTPException(422, "Pick two different stories.")
    rows = {i.id: i for i in db.scalars(select(Item).where(Item.id.in_((item_id, other_id)),
                                                           Item.org_id == caller.user.org_id))}
    if len(rows) != 2:
        raise HTTPException(404, "Story not found.")
    db.add(Audit(actor_id=caller.user.id, action=same_story.ANSWER, target_type="item", target_id=str(item_id),
                 before=None, after={"other_id": str(other_id), "different": body.different}))
    db.commit()
    return same_story.suggest(db, caller.user.org_id, [item_id])[item_id]


class MergeRef(BaseModel):
    id: uuid.UUID
    version: int


class MergeIn(BaseModel):
    items: list[MergeRef] = Field(max_length=20)


class UnmergeIn(BaseModel):
    version: int


@router.post("/items/merge")
def merge_items(body: MergeIn, caller: Caller = Depends(require("desk.review")), db: Session = Depends(get_db)):
    """Merge two or more pending stories of one sender into the earliest (app/services/merge.py): its body becomes
    every story's text in time order, the others' messages and files move to it, the others are hidden (merged).
    422: fewer than 2 stories, or one twice. 404: a story not found. 409 {code, message}, the first that applies:
    stale, already_merged, decided, held, sent_back, collecting, on_ftp, different_sender."""
    ids = [r.id for r in body.items]
    if len(ids) < 2:
        raise HTTPException(422, "Pick at least two stories to merge.")
    if len(set(ids)) != len(ids):
        raise HTTPException(422, "A story is listed twice.")
    try:
        target, merged = merge_service.merge(db, caller.user.id, [(r.id, r.version) for r in body.items],
                                             org_id=caller.user.org_id)
    except merge_service.MergeError as e:
        raise HTTPException(e.status, e.detail())
    db.commit()
    db.refresh(target)
    return {"item": item_out(target, full=caller.can("page.inbox"), desk=True), "merged": [str(m.id) for m in merged]}


@router.post("/items/{item_id}/unmerge")
def unmerge_item(item_id: uuid.UUID, body: UnmergeIn, caller: Caller = Depends(require("desk.review")),
                 db: Session = Depends(get_db)):
    """Give back every story merged into this one, as each was before the merge (their messages and files, their
    review state); this story gets back its own headline, text and footage, and edits made after the merge are lost.
    404: not found. 409 {code, message}: stale, not_merged, decided, on_ftp (in the feed, or uploading now)."""
    try:
        target, restored = merge_service.unmerge(db, caller.user.id, item_id, body.version,
                                                 org_id=caller.user.org_id)
    except merge_service.MergeError as e:
        raise HTTPException(e.status, e.detail())
    db.commit()
    db.refresh(target)
    return {"item": item_out(target, full=caller.can("page.inbox"), desk=True),
            "restored": [{"id": str(m.id), "review_state": state} for m, state in restored],
            "message": merge_service.LOST_EDITS}


@router.post("/items/{item_id}/reopen")
def reopen(item_id: uuid.UUID, body: DecisionIn | None = None, caller: Caller = Depends(require("desk.review")),
           db: Session = Depends(get_db)):
    """Undo a reject, hold, send-back or duplicate: back to pending (left out of training).
    An approved story is already in the feed, so it cannot be reopened: update or kill it instead (409)."""
    _switched_on("reopen")
    item = _item(db, item_id, lock=True, caller=caller)
    _from(item, ("rejected", "held", "sent_back", "duplicate"), "reopened")
    snapshot = _snapshot(item)
    item.review_state, item.reject_reason, item.reject_note, item.duplicate_of = "pending", None, None, None
    return _decide(db, caller, item, "reopen", snapshot, body)


# --- retries and refresh ----------------------------------------------------------------------

@router.post("/items/{item_id}/retry-ftp")
def retry_ftp(item_id: uuid.UUID, caller: Caller = Depends(require("ftp.manage")), db: Session = Depends(get_db)):
    item = _item(db, item_id, lock=True, caller=caller)
    if not item.slug:
        raise HTTPException(409, item.intake_note or "The story has no slug yet.")
    if item.review_state == "approved" and item.arrival_save and moves_on_approve(item) and item.intake_state == "ftp_failed":
        start_move(db, item)  # the files are saved already; only the move to the district's real folder failed
        db.commit()
        return {"item": item_out(item, desk=True)}
    item.intake_state, item.intake_note = "uploading", None
    enqueue(db, "ftp_upload", {"item_id": str(item.id)}, dedupe_key=f"ftp_upload:{item.id}")
    item_changed(db, item)
    db.commit()
    return {"item": item_out(item, desk=True)}


class LeftOutIn(BaseModel):
    media_ids: list[uuid.UUID] = Field(max_length=1000)  # every file of the story that stays out; the others go with it


@router.put("/items/{item_id}/media/left-out")
def leave_out_media(item_id: uuid.UUID, body: LeftOutIn, caller: Caller = Depends(require("desk.review", ("page.inbox",))),
                    db: Session = Depends(get_db)):
    """The files the desk took off a story in New story: they stay with their message (nothing is deleted) and are not
    saved in the story's folder. Only before the story is decided, and never for a file already on the newsroom drive."""
    item = _item(db, item_id, lock=True, caller=caller)
    _from(item, UNDECIDED, "changed")
    out, before = set(body.media_ids), sorted(str(m.id) for m in item.media if m.left_out_at)
    if out - {m.id for m in item.media}:
        raise HTTPException(422, "One of these files is not on this story.")
    for media in item.media:
        if media.id in out and media.left_out_at is None:
            if media.state == "on_ftp":
                raise HTTPException(409, f"{media.original_name or 'This file'} is already saved on the newsroom drive.")
            if item.intake_state == "uploading":
                raise HTTPException(409, "The story's files are being saved right now. Try again in a minute.")
            media.left_out_at = now()
        elif media.id not in out:
            media.left_out_at = None
    after = sorted(str(m.id) for m in item.media if m.left_out_at)
    if after != before:
        db.add(Audit(actor_id=caller.user.id, action="item.media_left_out", target_type="item", target_id=str(item.id),
                     before={"media": before}, after={"media": after}))
        item_changed(db, item, reporter=False, portal=False)
    db.commit()
    db.refresh(item)
    return {"item": _item_json(db, caller, item)}


@router.post("/media/{media_id}/retry")
def retry_media(media_id: uuid.UUID, caller: Caller = Depends(require("desk.review")), db: Session = Depends(get_db)):
    media = db.get(Media, media_id)
    if media is None:
        raise HTTPException(404, "File not found.")
    _item(db, media.item_id, lock=True, caller=caller)  # 409 for a merged story (a merge moves its files to the target)
    from_r2 = media.source == "portal" and (media.external_ref or "").startswith("r2:")  # app/services/media_edge.py
    if media.state != "failed" or (media.source == "portal" and not from_r2):
        raise HTTPException(409, "Only a failed WhatsApp, email or portal download can be retried.")
    media.state, media.error = "downloading", None
    task = ("fetch_portal_media" if from_r2 else
            "fetch_whatsapp_media" if media.source == "whatsapp" else "fetch_mail_attachment")
    enqueue(db, task, {"media_id": str(media.id)}, max_attempts=6 if from_r2 else 4)  # as media_edge.take
    item = db.get(Item, media.item_id)
    if item.intake_state in ("on_ftp", "ftp_failed"):
        # back to collecting, or finalize skips the item and the file never reaches FTP
        item.intake_state, item.intake_note = "collecting", None
    schedule_finalize(db, item, delay=5)
    db.commit()
    return {"ok": True}


@router.post("/refresh")
def refresh(caller: Caller = Depends(require("desk.fetch")), db: Session = Depends(get_db)):
    """Check the mailbox now instead of waiting for the next minute. WhatsApp arrives by itself."""
    if get_settings().mail_enabled:
        enqueue(db, "fetch_mail", {"manual": True}, dedupe_key="fetch_mail")
    db.commit()
    return {"ok": True, "mail": get_settings().mail_enabled}


# --- reporters (the picker and the reporter list) ---------------------------------------------

EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


# One entry of phones[]: a number as typed, spaces and + included; 20 characters is more than any real one (422 past it)
PhoneText = Annotated[str, Field(max_length=PHONE_TEXT_MAX)]


SubDistrict = Annotated[str, Field(max_length=80)]


class ReporterIn(BaseModel):
    """POST and PUT. New fields: district_code, emails[] (several addresses). The old ones still work: city_code
    (defaults to district_code), email (one address). When both are sent, emails[] wins over email.
    Unknown fields are ignored."""
    name: str = Field(min_length=1, max_length=120)
    slug_code: str = Field(min_length=2, max_length=16, pattern=r"^[A-Za-z0-9]+$")
    city_code: str | None = Field(default=None, max_length=8)
    district_code: str | None = Field(default=None, max_length=8)
    district: str | None = Field(default=None, max_length=120)
    sub_district: SubDistrict | None = None
    phone: str | None = Field(default=None, max_length=40)
    phones: list[PhoneText] | None = Field(default=None, max_length=20)
    email: str | None = Field(default=None, max_length=200)
    emails: list[str] | None = Field(default=None, max_length=20)
    active: bool = True


class ReporterPatch(BaseModel):
    """PATCH: only the fields sent change."""
    name: str | None = Field(default=None, min_length=1, max_length=120)
    slug_code: str | None = Field(default=None, min_length=2, max_length=16, pattern=r"^[A-Za-z0-9]+$")
    city_code: str | None = Field(default=None, max_length=8)
    district_code: str | None = Field(default=None, max_length=8)
    district: str | None = Field(default=None, max_length=120)
    sub_district: SubDistrict | None = None
    phone: str | None = Field(default=None, max_length=40)
    phones: list[PhoneText] | None = Field(default=None, max_length=20)
    email: str | None = Field(default=None, max_length=200)
    emails: list[str] | None = Field(default=None, max_length=20)
    active: bool | None = None


@router.get("/reporters")
def list_reporters(q: str | None = None, all: bool = Query(False, description="include inactive reporters"),
                   district: str | None = None, limit: int = Query(100, ge=1, le=1000),
                   caller: Caller = Depends(require("desk.view", ("page.reporters", "page.inbox"))),
                   db: Session = Depends(get_db)):
    stmt = select(Reporter)
    if not all:
        stmt = stmt.where(Reporter.active)
    if district:
        stmt = stmt.where(Reporter.district_code.in_(_csv(district, None, "district", upper=True)))
    if q:
        like = f"%{q}%"
        listed = select(ReporterEmail.reporter_id).where(ReporterEmail.email.ilike(like))
        listed_phones = select(ReporterPhone.reporter_id).where(ReporterPhone.phone.ilike(f"%{digits(q) or q}%"))
        stmt = stmt.where(or_(Reporter.name.ilike(like), Reporter.phone.ilike(f"%{digits(q) or q}%"),
                              Reporter.id.in_(listed_phones),
                              Reporter.email.ilike(like), Reporter.id.in_(listed), Reporter.district.ilike(like),
                              Reporter.sub_district.ilike(like),
                              Reporter.slug_code.ilike(like), Reporter.district_code.ilike(like)))
    return {"reporters": [reporter_out(r) for r in db.scalars(stmt.order_by(Reporter.name).limit(limit))]}


def _code(db: Session, value: str | None, field: str) -> str | None:
    code = (value or "").strip().upper() or None
    if code and not db.scalar(select(Location.code).where(Location.code == code)):
        raise HTTPException(422, f"Unknown {field} {code}.")
    return code


def _clean_emails(values: list[str]) -> list[str]:
    out: list[str] = []
    for raw in values:
        email = (raw or "").strip().lower()
        if not email:
            continue
        if not EMAIL_RE.match(email):
            raise HTTPException(422, f"Not an email address: {email}")
        if email not in out:
            out.append(email)
    return out


def _set_emails(db: Session, reporter: Reporter, emails: list[str]) -> None:
    """Replace the reporter's addresses; 409 when another reporter already has one of them."""
    if emails:
        taken = db.scalars(select(Reporter.name).where(Reporter.id != reporter.id, or_(
            Reporter.email.in_(emails),
            Reporter.id.in_(select(ReporterEmail.reporter_id).where(ReporterEmail.email.in_(emails)))))).all()
        if taken:
            raise HTTPException(409, f"That email address already belongs to {taken[0]}.")
    keep = {e.email: e for e in reporter.emails}
    reporter.emails[:] = [keep.get(email) or ReporterEmail(email=email) for email in emails]
    for position, row in enumerate(reporter.emails):
        row.position = position
    reporter.email = emails[0] if emails else None
    db.flush()


def _clean_phones(values: list[str]) -> list[str]:
    """Digits with the country code (phone_with_country): a 10-digit Indian mobile gets 91 in front; a number typed
    with a leading + is kept as it is."""
    out: list[str] = []
    for raw in values:
        if not digits(raw):
            continue
        number = phone_with_country(raw)
        if not number:
            raise HTTPException(422, f"Not a phone number: {raw}")
        if number not in out:
            out.append(number)
    return out


def _set_phones(db: Session, reporter: Reporter, phones: list[str]) -> None:
    """Replace the reporter's numbers; 409 when another reporter already has one of them."""
    if phones:
        taken = db.scalars(select(Reporter.name).where(Reporter.id != reporter.id, or_(
            Reporter.phone.in_(phones),
            Reporter.id.in_(select(ReporterPhone.reporter_id).where(ReporterPhone.phone.in_(phones)))))).all()
        if taken:
            raise HTTPException(409, f"Another reporter ({taken[0]}) has that phone number.")
    keep = {p.phone: p for p in reporter.phones}
    reporter.phones[:] = [keep.get(number) or ReporterPhone(phone=number) for number in phones]
    for position, row in enumerate(reporter.phones):
        row.position = position
    reporter.phone = phones[0] if phones else None
    try:
        db.flush()
    except IntegrityError:  # another edit took a number between the check above and now
        db.rollback()
        raise HTTPException(409, "Another reporter has one of those phone numbers.")


def _one_line(value: str | None, field: str) -> str | None:
    text = " ".join(_INVISIBLE.sub("", unicodedata.normalize("NFKC", value or "")).split())
    if any(unicodedata.category(ch) == "Cc" for ch in text):
        raise HTTPException(422, f"Enter a valid {field}.")
    return text or None


def _apply_reporter(db: Session, reporter: Reporter, values: dict) -> None:
    """values: the fields that were sent (ReporterIn / ReporterPatch .model_dump(exclude_unset=True))."""
    if "name" in values and values["name"] is not None:
        reporter.name = values["name"].strip()
    if "slug_code" in values and values["slug_code"] is not None:
        reporter.slug_code = values["slug_code"].upper()
    if "district_code" in values:
        code = _code(db, values["district_code"], "district_code")
        if code != reporter.district_code:
            reporter.sub_district = None  # a place in the district before
        reporter.district_code = code
    if "sub_district" in values:
        reporter.sub_district = _one_line(values["sub_district"], "sub-district")
    if "city_code" in values:
        city = (values["city_code"] or "").strip().upper() or None
        if city and not re.fullmatch(r"[A-Z]{2,5}", city):
            raise HTTPException(422, "city_code must be 2-5 letters.")
        reporter.city_code = city
    if not reporter.city_code:
        reporter.city_code = reporter.district_code  # the slug's city defaults to the district
    if "district" in values:
        reporter.district = (values["district"] or "").strip() or None
    if values.get("phones") is not None:
        _set_phones(db, reporter, _clean_phones(values["phones"]))
    elif "phone" in values:
        # an older client sends one number: it replaces the first, the others stay (null drops only the first)
        first = _clean_phones([values["phone"]]) if values["phone"] else []
        _set_phones(db, reporter, first + [p for p in reporter.phone_list[1:] if p not in first])
    if values.get("emails") is not None:
        _set_emails(db, reporter, _clean_emails(values["emails"]))
    elif values.get("email"):
        # an older client sends one address: it becomes the first, the others stay
        first = _clean_emails([values["email"]])
        _set_emails(db, reporter, first + [e for e in reporter.email_list if e not in first])
    if "active" in values and values["active"] is not None:
        reporter.active = values["active"]


_INVISIBLE = re.compile("[\u200b-\u200f\u2028-\u202e\u2060\ufeff]")


def _same_name(name: str) -> str:
    """A name whatever its case, spaces, dots and invisible characters."""
    plain = _INVISIBLE.sub("", unicodedata.normalize("NFKC", name)).casefold()
    return "".join(ch for ch in plain if unicodedata.category(ch)[0] in "LNM")


def _refuse_same_name(db: Session, name: str) -> None:
    """409 when an active reporter has this name already, whoever adds it (owner, 25 Dec 2026)."""
    found = next((n for n in db.scalars(select(Reporter.name).where(Reporter.active)) if _same_name(n) == _same_name(name)), None)
    if found:
        raise HTTPException(409, f"{found} is already in the reporter list. Pick the name there.")


def _desk_reporter(db: Session, body: ReporterIn) -> ReporterIn:
    """What the desk may add: a name, a district and a sub-district, nothing else. The code decides whose portal stories are whose, so a
    code anyone has or had (inactive reporters too) gets a number added; the slug's city is the district."""
    if body.phone or body.phones or body.email or body.emails:
        raise HTTPException(403, "Your role cannot set a reporter's numbers or addresses. Ask an admin.")
    name = " ".join(unicodedata.normalize("NFKC", body.name).split())
    if not _same_name(name) or any(unicodedata.category(ch) == "Cc" for ch in name):
        raise HTTPException(422, "Enter a reporter name.")
    district = _district_code(db, body.district_code)
    if district is None:
        raise HTTPException(422, "Choose the reporter's district: their stories are saved in its folder.")
    _refuse_same_name(db, name)
    taken = {c.upper() for c in db.scalars(select(Reporter.slug_code)) if c}
    base = code = body.slug_code.upper()
    n = 2
    while code in taken:
        code = f"{base[:16 - len(str(n))]}{n}"
        n += 1
    return ReporterIn(name=name, slug_code=code, district_code=district, sub_district=body.sub_district)


@router.post("/reporters")
def add_reporter(body: ReporterIn, caller: Caller = Depends(require("desk.view", ANY_DESK_PAGE)), db: Session = Depends(get_db)):
    """The lead adds a new stringer from the reporter picker. Future messages from these phones/emails match
    automatically. The desk may add one too, from New story (owner, 22 Dec 2026), but only a name and its district:
    numbers and addresses decide whose messages are whose, so they stay with reporters.manage."""
    if not caller.can("reporters.manage"):
        if not caller.can("desk.review"):
            raise HTTPException(403, "Your role cannot do this.")
        body = _desk_reporter(db, body)
    else:
        _refuse_same_name(db, body.name)
    reporter = Reporter(org_id=get_settings().org_id, name=body.name.strip(), slug_code=body.slug_code.upper())
    db.add(reporter)
    _apply_reporter(db, reporter, body.model_dump(exclude_unset=True))
    db.flush()
    db.add(Audit(actor_id=caller.user.id, action="reporter.add", target_type="reporter", target_id=str(reporter.id),
                 after=reporter_out(reporter)))
    db.commit()
    return {"reporter": reporter_out(reporter)}


class SenderIn(BaseModel):
    """Save the sender of a message as a reporter: an existing one (reporter_id), or a new one (name, slug_code)."""
    item_id: uuid.UUID  # the number or address is taken from the message, never typed
    reporter_id: uuid.UUID | None = None
    name: str | None = Field(None, max_length=120)
    slug_code: str | None = Field(None, pattern=r"^[A-Za-z0-9]{2,16}$")
    district_code: str | None = Field(None, max_length=8)
    sub_district: SubDistrict | None = None


SENDER_LINK_DAYS = 7  # waiting stories this new get the reporter as well


@router.post("/reporters/sender")
def save_sender(body: SenderIn, caller: Caller = Depends(require("desk.review", ("page.inbox",))), db: Session = Depends(get_db)):
    """The desk saves who a chat is from (owner, 24 Dec 2026: the desk may add, only admins change what is saved). It only
    ever adds: a number that is already someone's is refused, and an existing reporter's name, code and district stay.
    A sender saved without a district gets one the same way, from anyone at the desk (owner, 26 Dec 2026)."""
    source = db.get(Item, body.item_id)
    if source is None:
        raise HTTPException(404, "Story not found.")
    contact = (source.sender_contact or "").strip()
    mail = source.source == "outlook"
    if source.source not in ("whatsapp", "outlook") or not contact:
        raise HTTPException(422, "This message has no number or address to save.")
    values = _clean_emails([contact]) if mail else _clean_phones([contact if contact.startswith("+") else f"+{contact}"])
    # Two people saving the same sender at once: one after the other
    db.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"reporter-sender:{values[0]}"))))
    owner = find_reporter(db, email=values[0]) if mail else find_reporter(db, phone=values[0])
    filling = owner is not None and owner.id == body.reporter_id and not owner.district_code
    if owner is not None and not filling:
        raise HTTPException(409, f"Already saved for {owner.name}.")
    known = None if mail or filling else known_name(db, values[0])
    if known:
        raise HTTPException(409, f"This number is saved as {known}, not a reporter. Ask an admin to change it.")
    if body.reporter_id is not None:
        reporter = db.get(Reporter, body.reporter_id, with_for_update=True, populate_existing=True)
        if reporter is None or not reporter.active:
            raise HTTPException(422, "Unknown reporter.")
        if filling and reporter.district_code:  # someone else filled it a moment ago
            raise HTTPException(409, f"{reporter.name} has a district already.")
        before = reporter_out(reporter)
        fields = {}
        if not reporter.district_code:  # an older entry may have only the slug's city, the same code
            fields["district_code"] = _district_code(db, body.district_code or reporter.city_code)
            if fields["district_code"] is None:
                raise HTTPException(422, "Choose the reporter's district: their stories are saved in its folder.")
            fields["sub_district"] = reporter.sub_district or body.sub_district  # a saved one stays
    else:
        if not body.slug_code or not (body.name or "").strip():
            raise HTTPException(422, "Enter a reporter name.")
        new = _desk_reporter(db, ReporterIn(name=body.name, slug_code=body.slug_code, district_code=body.district_code,
                                            sub_district=body.sub_district))
        reporter, before = Reporter(org_id=get_settings().org_id, name=new.name, slug_code=new.slug_code), None
        db.add(reporter)
        fields = {"district_code": new.district_code, "sub_district": new.sub_district}
    if filling:
        pass  # the number or address is theirs already
    elif mail:
        fields["emails"] = [*reporter.email_list, *values]
    else:
        fields["phones"] = [*(f"+{p}" for p in reporter.phone_list), f"+{values[0]}"]
    _apply_reporter(db, reporter, fields)
    db.flush()
    db.add(Audit(actor_id=caller.user.id, action="reporter.add" if before is None else "reporter.edit", target_type="reporter",
                 target_id=str(reporter.id), before=before, after=reporter_out(reporter)))
    # Filled in: their own stories that have no district yet, from any number or address of theirs
    theirs = (Item.reporter_id == reporter.id, Item.district_code.is_(None), Item.kind != "not_a_story") if filling else (
        Item.source == source.source, func.lower(Item.sender_contact) == contact.lower(), Item.reporter_id.is_(None))
    waiting = db.scalars(select(Item).where(
        *theirs,
        Item.merged_into.is_(None), Item.review_state.in_(UNDECIDED),
        Item.received_at >= now() - timedelta(days=SENDER_LINK_DAYS)).order_by(Item.id).with_for_update()).all()
    for item in waiting:  # as when the desk picks the reporter on the story itself (edit_item)
        edit_before = _edit_snapshot(item)
        item.reporter_id = reporter.id
        db.flush()
        db.refresh(item)
        reporter_linked(db, item)  # kind, district, footage search
        if item.intake_state == "needs_desk":
            schedule_finalize(db, item)
        if item.intake_state != "collecting":
            duplicates.queue(db, item, delay=20)
        item.version += 1
        # by_sender: one click on a sender, not a story somebody edited (app/api/people.py leaves these out)
        db.add(Audit(actor_id=caller.user.id, action="item.edit", target_type="item", target_id=str(item.id),
                     before=edit_before, after={**_edit_snapshot(item), "by_sender": True}))
        item_changed(db, item)
    db.commit()
    return {"reporter": reporter_out(reporter), "stories": len(waiting)}


def _edit_reporter(db: Session, caller: Caller, reporter_id: uuid.UUID, values: dict) -> dict:
    reporter = db.get(Reporter, reporter_id)
    if reporter is None:
        raise HTTPException(404, "Reporter not found.")
    before = reporter_out(reporter)
    if reporter.active and values.get("name") and _same_name(values["name"]) != _same_name(reporter.name):
        _refuse_same_name(db, values["name"])
    _apply_reporter(db, reporter, values)
    db.add(Audit(actor_id=caller.user.id, action="reporter.edit", target_type="reporter", target_id=str(reporter.id),
                 before=before, after=reporter_out(reporter)))
    db.commit()
    return {"reporter": reporter_out(reporter)}


@router.put("/reporters/{reporter_id}")
def update_reporter(reporter_id: uuid.UUID, body: ReporterIn, caller: Caller = Depends(require("reporters.manage")),
                    db: Session = Depends(get_db)):
    """Fields left out keep their value; emails[] wins over email when both are sent."""
    return _edit_reporter(db, caller, reporter_id, body.model_dump(exclude_unset=True))


@router.patch("/reporters/{reporter_id}")
def patch_reporter(reporter_id: uuid.UUID, body: ReporterPatch, caller: Caller = Depends(require("reporters.manage")),
                   db: Session = Depends(get_db)):
    return _edit_reporter(db, caller, reporter_id, body.model_dump(exclude_unset=True))


@router.get("/districts")
def list_districts(caller: Caller = Depends(require("desk.view", ANY_DESK_PAGE)), db: Session = Depends(get_db)):
    rows = db.scalars(select(Location).where(Location.active).order_by(Location.name))
    return {"districts": [district_out(r, folder=True) for r in rows]}


@router.get("/districts/{code}/places")
def district_places(code: str, caller: Caller = Depends(require("desk.view", ANY_DESK_PAGE)), db: Session = Depends(get_db)):
    """The folders a story of this district can be saved in, for the desk's Place list: the district's own places, or
    its tehsil folders on the drive when it is sorted by tehsil (Jaipur Rural, 26 Dec 2026). "tehsil": true then, and a
    story whose slug names none of them needs one picked. The drive is read without a database connection held."""
    location = db.get(Location, code.strip().upper())
    if location is None or not location.active:
        raise HTTPException(404, "No such district.")
    own = [{"folder": k, "name": v} for k, v in sorted(places_of(location).items(), key=lambda p: p[1])]
    db.rollback()
    found = _tehsils_of(location)
    tehsil = [{"folder": t, "name": save_place.tehsil_name(t)} for t in sorted(found, key=save_place.tehsil_name)]
    return {"places": own + [t for t in tehsil if t["folder"].casefold() not in {o["folder"].casefold() for o in own}],
            "tehsil": bool(found)}


@router.get("/locations")
def locations(caller: Caller = Depends(require("desk.view", ("page.inbox",))), db: Session = Depends(get_db)):
    rows = db.scalars(select(Location).where(Location.active).order_by(Location.name))
    return {"locations": [{"code": l.code, "name": l.name} for l in rows],
            "categories": list(CATEGORIES), "priorities": list(PRIORITIES), "story_types": list(STORY_TYPES),
            "reject_reasons": db.scalars(select(RejectReason.code).where(RejectReason.active)
                                         .order_by(RejectReason.sort_order)).all()}  # labels: GET /desk/meta


@router.get("/fetch-runs")
def fetch_runs(limit: int = Query(30, le=200), caller: Caller = Depends(require("desk.view", ANY_DESK_PAGE)),
               db: Session = Depends(get_db)):
    rows = db.scalars(select(FetchRun).order_by(FetchRun.id.desc()).limit(limit))
    poll = get_settings().mail_poll_seconds if get_settings().mail_enabled else None
    return {"runs": [{"id": r.id, "source": r.source, "added": r.added, "titles": list(r.titles), "at": r.at.isoformat()}
                     for r in rows],
            "mail_poll_seconds": poll}


# --- new story and desk uploads ----------------------------------------------------------------------
# Owner, 19 Dec 2026: stories from a WhatsApp group the API cannot read are typed in by the desk ("+ New story"), with
# files from the PC (sent in parts, app/services/desk_uploads.py) and/or a footage folder already on the newsroom drive.
# The story is like any other once made: the slug is built (or typed), it waits "ready" for Approve.

class NewStoryIn(BaseModel):
    """Types only here: lengths and choices are checked in the endpoint, so a wrong field gets a plain sentence."""
    client_id: uuid.UUID  # made by the form once; the same form sent again returns the story it made
    reporter_id: uuid.UUID
    headline: str
    body: str = ""
    district_code: str | None = None
    category: str | None = None
    priority: str = "normal"
    slug: str | None = None  # any form that can name a folder; empty: the desk still has to make one
    footage_path: str | None = None  # a folder or file on the newsroom drive, as PUT .../footage takes
    no_footage: bool = False  # the desk says there is none: it is not looked for


def _item_json(db: Session, caller: Caller, item: Item) -> dict:
    """The story as GET /desk/items/{id} gives it."""
    unread = reads.unread_counts(db, caller.user.id, [item.id]).get(item.id, 0)
    dupes = duplicates.matches_for(db, [item.id]).get(item.id, [])
    return {**item_out(item, full=True, desk=True), "unread_count": unread, "duplicates": dupes}


def _desk_story(db: Session, client_id: uuid.UUID) -> Item | None:
    return db.scalar(select(Item).where(Item.source == "desk", Item.conversation_key == f"desk:{client_id}"))


def _new_story_fields(db: Session, body: NewStoryIn) -> tuple[str, str, str | None, str | None]:
    """headline, body, district code, slug: checked and trimmed. 422 with a sentence on the first bad field."""
    headline, text = body.headline.strip(), body.body.strip()
    if not headline:
        raise HTTPException(422, "Type a headline.")
    if len(headline) > HEADLINE_MAX:
        raise HTTPException(422, f"The headline is {len(headline)} characters; at most {HEADLINE_MAX}.")
    _body_fits(text)
    if body.category is not None and body.category not in CATEGORIES:
        raise HTTPException(422, f"category must be one of {', '.join(CATEGORIES)}.")
    if body.priority not in PRIORITIES:
        raise HTTPException(422, f"priority must be one of {', '.join(PRIORITIES)}.")
    if body.district_code is not None and len(body.district_code) > 8:
        raise HTTPException(422, f"Unknown district {body.district_code.strip().upper()[:20]}.")
    district_code = _district_code(db, body.district_code)
    slug = _typed_slug(body.slug) if (body.slug or "").strip() else None
    if body.footage_path is not None and len(body.footage_path) > 1000:
        raise HTTPException(422, "The footage path is too long.")
    return headline, text, district_code, slug


@router.post("/items", status_code=201)
def new_story(body: NewStoryIn, response: Response, caller: Caller = Depends(require("desk.review")),
                 db: Session = Depends(get_db)):
    """The "+ New story" form: a story the desk types in for a reporter (source desk). With its slug it
    waits ready for Approve, like any other; without one it stays needs_desk until the desk makes one. footage_path: the footage picked by hand (as PUT .../footage). 201 {"item"}; the same
    client_id again: 200 with the story it made (never a second one). 404: unknown or inactive reporter. 422: a bad
    field (a sentence). Files from the PC follow with POST /desk/items/{id}/uploads."""
    existing = _desk_story(db, body.client_id)
    if existing is not None:
        response.status_code = 200
        return {"item": _item_json(db, caller, existing)}
    reporter = db.get(Reporter, body.reporter_id)
    if reporter is None or not reporter.active:
        raise HTTPException(404, "Reporter not found.")
    headline, text, district_code, slug = _new_story_fields(db, body)
    taken = _slug_sent_today(db, slug, []) if slug else None
    if taken:  # refused before anything is made: a refused Send leaves no story behind (owner, 26 Dec 2026)
        raise HTTPException(409, taken)
    footage_path = (body.footage_path or "").strip() or None
    match = None
    if footage_path:  # listed before the story exists: nothing is created if the path is wrong
        match = _footage_pick(db, caller, footage_path, district_code or reporter.district_code)
        reporter = db.get(Reporter, body.reporter_id)  # _footage_pick committed: read again

    try:
        with db.begin_nested():  # the same client_id sent twice at once: the unique index stops the second
            item = new_item(db, source="desk", reporter=reporter, sender_name=reporter.name,
                            sender_contact=reporter.phone or reporter.email,
                            conversation_key=f"desk:{body.client_id}", received_at=now(), headline=headline,
                            body=text)
    except IntegrityError:
        db.rollback()
        existing = _desk_story(db, body.client_id)
        if existing is None:
            raise
        response.status_code = 200
        return {"item": _item_json(db, caller, existing)}
    item.kind, item.category, item.priority = "story", body.category, body.priority
    if district_code:  # the desk's pick: a human district, never overwritten by the rules
        brain_tags.apply(db, item, {"district_code": district_code})
    district_suggest.refresh(db, item)  # only a story with no district gets one (switch on)
    if slug:
        item.slug, item.slug_edited = same_slug_ci(db, item, slug), True  # a slug in use shares its folder
        too_long = save_path_note(db, item, item.slug)  # the same check as a slug typed in edit_item
        if too_long:
            raise HTTPException(422, too_long.replace(" Nothing was saved.", ""))
    if match is not None:
        _apply_footage_pick(db, item, match)
    elif body.no_footage:
        footage.none(item)
    finalize(db, item)  # the slug (built or typed), then ready for Approve, or needs_desk with its note
    db.add(Audit(actor_id=caller.user.id, action="item.create", target_type="item", target_id=str(item.id),
                 before=None, after=_snapshot(item)))
    item_changed(db, item, "item.created")
    db.commit()
    db.refresh(item)
    return {"item": _item_json(db, caller, item)}


class UploadIn(BaseModel):
    filename: str
    size: int
    content_type: str | None = None  # used only for a file ending with no known type (desk_uploads.TYPES)


# Part PUTs (review, 19 Dec 2026): each streams up to 50 MB, so only a few at once (they share the API's threads and
# the tunnel), and one that stops sending is dropped rather than kept waiting forever.
PARTS_AT_ONCE = 3
PARTS_PER_USER = 2
PART_STALL_SECONDS = 60.0
_parts_lock = threading.Lock()
_parts_running: dict[uuid.UUID, int] = {}  # user id -> part PUTs streaming now


def _take_part_slot(user_id: uuid.UUID) -> bool:
    with _parts_lock:
        if sum(_parts_running.values()) >= PARTS_AT_ONCE or _parts_running.get(user_id, 0) >= PARTS_PER_USER:
            return False
        _parts_running[user_id] = _parts_running.get(user_id, 0) + 1
        return True


def _free_part_slot(user_id: uuid.UUID) -> None:
    with _parts_lock:
        left = _parts_running.get(user_id, 0) - 1
        if left > 0:
            _parts_running[user_id] = left
        else:
            _parts_running.pop(user_id, None)


def _upload(db: Session, upload_id: uuid.UUID, lock: bool = False) -> DeskUpload:
    upload = db.get(DeskUpload, upload_id, with_for_update=lock, populate_existing=lock)
    if upload is None:
        raise HTTPException(404, "Upload not found.")
    return upload


def _upload_out(upload: DeskUpload) -> dict:
    return {"upload_id": str(upload.id), "part_size": upload.part_size, "parts": upload.parts,
            "parts_done": sorted(set(upload.parts_done or [])), "state": upload.state,
            "media_id": str(upload.media_id) if upload.media_id else None}


def _story_for_files(db: Session, item_id: uuid.UUID) -> tuple[Item, uuid.UUID | None]:
    """The story a desk file goes to, locked: the story itself, or the story it was merged into (with the merged one's
    id, kept on the file as origin_item_id so an un-merge gives it back). 404 when there is none."""
    item = db.get(Item, item_id, with_for_update=True, populate_existing=True)
    if item is None:
        raise HTTPException(404, "Item not found.")
    if item.merged_into is not None:
        return db.get(Item, item.merged_into, with_for_update=True, populate_existing=True), item.id
    return item, None


REFUSED_FOR_FILES = ("rejected", "duplicate")


def _refuse_new_files(db: Session, item: Item) -> None:
    """409 unless the story may take a new file: undecided, or approved and not yet in the feed (its files are still
    on their way; one that lands after the upload is picked up by it, tasks._ftp_upload). Rejected and duplicate
    stories never take one."""
    if item.review_state in UNDECIDED:
        return
    if item.review_state == "approved":
        story = latest_story(db, item)
        if story is None or story.state == "waiting":
            return
        raise HTTPException(409, "This story is in the feed already. Send the new file as an update.")
    raise HTTPException(409, f"This story is {item.review_state}; files can be added only before the desk decides.")


@router.post("/items/{item_id}/uploads", status_code=201)
def start_upload_file(item_id: uuid.UUID, body: UploadIn, caller: Caller = Depends(require("desk.review")),
                      db: Session = Depends(get_db)):
    """Start sending one file from the PC to a story, in parts of part_size bytes (the Cloudflare tunnel takes at most
    100 MB per request). 201 {upload_id, part_size, parts, parts_done: []}. A merged story's file goes to the story it
    was merged into. 409: the story is rejected, a duplicate, or approved and already in the feed. 413: over
    MAX_UPLOAD_MB. 415: not a photo, video or audio file. 429: too many files being sent at once (5 per person, 20 in
    all, DESK_UPLOAD_OPEN_GB together). 507: not enough free disk."""
    target, _ = _story_for_files(db, item_id)
    _refuse_new_files(db, target)
    name = safe_name(body.filename)
    if not name:
        raise HTTPException(422, "The file has no name.")
    ext = desk_uploads.extension(name)
    if ext not in desk_uploads.EXTENSIONS:
        raise HTTPException(415, f"{name} is not a photo, video, audio file or document. Allowed: "
                                 f"{', '.join(sorted(desk_uploads.EXTENSIONS))}.")
    if body.size <= 0:
        raise HTTPException(422, f"{name} is empty.")
    if body.size > get_settings().max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"{name} is over {get_settings().max_upload_mb} MB. Send it by FTP instead.")
    db.execute(desk_uploads.LIMIT_LOCK)  # two starts at once never both take the last place
    why = desk_uploads.too_many(db, caller.user.id, body.size)
    if why:
        raise HTTPException(429, why)
    short = desk_uploads.disk_short(body.size)
    if short:
        raise HTTPException(507, short)
    upload = DeskUpload(id=uuid.uuid4(), item_id=item_id, created_by=caller.user.id, filename=name,
                        content_type=desk_uploads.content_type_for(name, body.content_type), size_bytes=body.size,
                        part_size=desk_uploads.PART_SIZE, parts=desk_uploads.part_count(body.size), parts_done=[],
                        state="uploading")
    db.add(upload)
    db.commit()
    out = _upload_out(upload)
    return {k: out[k] for k in ("upload_id", "part_size", "parts", "parts_done")}


def _part_check(request: Request, upload_id: uuid.UUID, n: int) -> tuple[DeskUpload | None, uuid.UUID]:
    """Sign-in, permission and the upload, in a short session of its own that is closed before the body is read: no
    pooled connection waits while up to 50 MB stream in. Returns (the upload, the caller's user id); the upload is None
    when the file is stored already (the part was sent again: nothing to do)."""
    with SessionLocal() as db:
        caller = load_caller(db, request)
        if not caller.can("desk.review"):
            raise HTTPException(403, "Your role cannot do this.")
        upload = _upload(db, upload_id)
        if upload.state == "done":
            return None, caller.user.id
        if upload.state == "cancelled":
            raise HTTPException(409, "This upload was cancelled. Start the file again.")
        if upload.state == "joining":
            raise HTTPException(409, "This file is being put together now: its parts can no longer change.")
        if not 1 <= n <= upload.parts:
            raise HTTPException(422, f"Part {n} does not exist: this file has parts 1 to {upload.parts}.")
        db.expunge(upload)
        return upload, caller.user.id


def _part_done(upload_id: uuid.UUID, n: int) -> None:
    with SessionLocal() as db:
        upload = _upload(db, upload_id, lock=True)  # waits for a cancel running now
        if upload.state == "cancelled":
            db.rollback()
            desk_uploads.part_path(upload_id, n).unlink(missing_ok=True)
            raise HTTPException(409, "This upload was cancelled. Start the file again.")
        if upload.state == "uploading":
            desk_uploads.mark_done(db, upload_id, n)
        db.commit()


class PartStalled(Exception):
    """No byte of the part for PART_STALL_SECONDS."""


async def _stream_part(chunks: AsyncIterator[bytes], writer: desk_uploads.PartWriter, stall: float) -> None:
    """The body into the part file: disk writes off the event loop, a megabyte at a time. PartStalled when no byte
    comes for `stall` seconds (a phone that lost its network keeps the request open otherwise)."""
    it = chunks.__aiter__()
    buffer = bytearray()
    while True:
        try:
            chunk = await asyncio.wait_for(it.__anext__(), stall)
        except StopAsyncIteration:
            break
        except TimeoutError:
            raise PartStalled from None
        buffer += chunk
        if len(buffer) >= 1024 * 1024:
            data, buffer = bytes(buffer), bytearray()
            await run_in_threadpool(writer.write, data)
    await run_in_threadpool(writer.write, bytes(buffer))
    await run_in_threadpool(writer.finish)


@router.put("/uploads/{upload_id}/parts/{n}")
async def put_upload_part(upload_id: uuid.UUID, n: int, request: Request):
    """One part of the file: the raw request body, exactly part_size bytes (the last part what is left), with the
    session cookie and X-CSRF as other desk calls. Sending a part again is fine (it replaces it). 200 {"n": n}.
    408: no byte for 60 s. 409: the upload was cancelled or is being joined. 422: wrong size or part number.
    503 (Retry-After): 3 parts are streaming already (2 per person)."""
    upload, user_id = await run_in_threadpool(_part_check, request, upload_id, n)
    if upload is None:
        return {"n": n}
    if not _take_part_slot(user_id):
        raise HTTPException(503, "Busy, try again.", headers={"Retry-After": "5"})
    try:
        writer = await run_in_threadpool(desk_uploads.PartWriter, upload, n)
        try:
            await _stream_part(request.stream(), writer, PART_STALL_SECONDS)
        except desk_uploads.WrongSize as e:
            raise HTTPException(422, str(e))
        except PartStalled:
            raise HTTPException(408, f"Part {n} stopped arriving for {PART_STALL_SECONDS:g} seconds. Send it again.")
        finally:
            await run_in_threadpool(writer.close)
    finally:
        _free_part_slot(user_id)
    await run_in_threadpool(_part_done, upload_id, n)
    return {"n": n}


@router.get("/uploads/{upload_id}")
def get_upload(upload_id: uuid.UUID, caller: Caller = Depends(require("desk.review")), db: Session = Depends(get_db)):
    """Where an upload stands: {upload_id, parts, parts_done, state (uploading | joining | done | cancelled),
    media_id}. After a dropped connection the desk sends only the parts not in parts_done; after a Complete that got
    no answer it polls until state is done (joining = still being put together)."""
    out = _upload_out(_upload(db, upload_id))
    return {k: out[k] for k in ("upload_id", "parts", "parts_done", "state", "media_id")}


def _cancel_for_story(db: Session, upload: DeskUpload, item: Item, key: str | None = None):
    """The story was rejected or marked a duplicate after the file started: the upload is cancelled, its parts (and a
    file already stored for it) deleted, 409."""
    upload.state, upload.storage_key = "cancelled", None
    db.commit()
    desk_uploads.drop_stored(key)
    desk_uploads.remove_parts(upload.id)
    raise HTTPException(409, f"This story is {item.review_state} now, so the file was not added.")


def _back_to_uploading(db: Session, upload_id: uuid.UUID, key: str) -> None:
    """A join that failed: the upload can be completed again (only if it is still this join's)."""
    db.rollback()
    upload = _upload(db, upload_id, lock=True)
    if upload.state == "joining" and upload.storage_key == key:
        upload.state, upload.storage_key = "uploading", None
        upload.parts_done = desk_uploads.on_disk(upload)
    db.commit()


@router.post("/uploads/{upload_id}/complete")
def complete_upload(upload_id: uuid.UUID, caller: Caller = Depends(require("desk.review")),
                    db: Session = Depends(get_db)):
    """Join the parts and add the file to the story, stored like any other (in_storage, then to the FTP with the story's
    other files). 200 {"media_id"}; completing again gives the same media_id.
    202 {"upload_id", "state": "joining", "media_id": null}: another Complete is putting it together now (poll GET).
    409 {"missing": [...]} (also in detail) while parts are missing; 409 when cancelled, or when the story was rejected
    or marked a duplicate since the file started (the parts are deleted). 507: not enough free disk.
    Synchronous, but holding nothing while the file is copied (review, 19 Dec 2026): the row is set joining and
    committed, the parts are joined with no lock and no database connection, then one short transaction adds the media
    row. A Complete cut off by the tunnel (100 s) still finishes here; the desk polls GET until done."""
    upload = _upload(db, upload_id, lock=True)
    if upload.state == "done":
        return {"media_id": str(upload.media_id) if upload.media_id else None}
    if upload.state == "joining":
        db.rollback()
        return JSONResponse(status_code=202, content={"upload_id": str(upload.id), "state": "joining",
                                                      "media_id": None})
    if upload.state == "cancelled":
        raise HTTPException(409, "This upload was cancelled. Start the file again.")
    gone = desk_uploads.missing(upload)
    if gone:
        message = f"{len(gone)} part(s) of {upload.filename} have not arrived: send them, then complete again."
        return JSONResponse(status_code=409, content={"missing": gone, "detail": {
            "code": "missing_parts", "message": message, "missing": gone}})
    target, _ = _story_for_files(db, upload.item_id)
    if target.review_state in REFUSED_FOR_FILES:
        _cancel_for_story(db, upload, target)
    short = desk_uploads.disk_short(upload.size_bytes)
    if short:
        raise HTTPException(507, short)
    media_id = uuid.uuid4()
    key = f"items/{upload.item_id}/{media_id}"
    upload.state, upload.storage_key = "joining", key
    db.commit()  # the row lock and the connection go back before the copy

    try:
        local = desk_uploads.join(upload, key, upload.content_type or "application/octet-stream")
    except desk_uploads.WrongSize as e:
        _back_to_uploading(db, upload_id, key)
        raise HTTPException(409, str(e))
    except OSError as e:
        log.exception("desk upload %s could not be joined", upload_id)
        _back_to_uploading(db, upload_id, key)
        raise HTTPException(503, f"The file could not be stored ({type(e).__name__}). Try Complete again.")
    except BaseException:
        _back_to_uploading(db, upload_id, key)
        raise

    upload = _upload(db, upload_id, lock=True)
    if upload.state != "joining" or upload.storage_key != key:
        # cancelled, or reset by the clean-up as a dead join, while this one ran: what it stored is not used
        db.rollback()
        desk_uploads.drop_stored(key)
        raise HTTPException(409, "This upload changed while it was being put together. Check it and try again.")
    item, origin = _story_for_files(db, upload.item_id)  # merged meanwhile: the story it is part of now
    if item.review_state in REFUSED_FOR_FILES:
        _cancel_for_story(db, upload, item, key)
    media = add_media(db, item, source="desk", state="in_storage", original_name=upload.filename,
                      content_type=upload.content_type, size_bytes=local.size, received_at=now(), media_id=media_id)
    media.storage_key = key  # where the join wrote it (the story it was sent to, if it is merged since)
    media.sha256, media.origin_item_id = local.sha256, origin
    upload.state, upload.media_id, upload.storage_key = "done", media.id, None
    if item.intake_state in ("on_ftp", "ftp_failed"):
        # its other files were saved meanwhile (approved while this one was on its way): this one goes too, as a
        # retried download does (retry_media). While an upload runs ("uploading"), it picks the file up itself
        # (tasks._ftp_upload: "more file(s) arrived during the upload").
        item.intake_state, item.intake_note = "collecting", None
        schedule_finalize(db, item)  # the file is whole already: nothing to wait for
    emit(db, "desk", "media.in_storage", {"item_id": str(item.id), "media_id": str(media.id)})
    enqueue(db, "desk_media_previews", {"media_id": str(media.id)}, dedupe_key=f"desk_media_previews:{media.id}")
    db.add(Audit(actor_id=caller.user.id, action="item.desk_upload", target_type="item", target_id=str(item.id),
                 before=None, after={"media_id": str(media.id), "upload_id": str(upload.id),
                                     "original_name": upload.filename, "size_bytes": local.size}))
    item_changed(db, item)
    db.commit()
    desk_uploads.remove_parts(upload.id)
    return {"media_id": str(media.id)}


@router.delete("/uploads/{upload_id}")
def cancel_upload(upload_id: uuid.UUID, caller: Caller = Depends(require("desk.review")),
                  db: Session = Depends(get_db)):
    """Stop sending a file: the parts are deleted. Cancelling again is fine. 409 while it is being put together, and
    once the file is on the story (remove it there instead)."""
    upload = _upload(db, upload_id, lock=True)
    if upload.state == "done":
        raise HTTPException(409, "This file is already on the story.")
    if upload.state == "joining":
        raise HTTPException(409, "This file is being put together now. Wait a moment, then remove it from the story.")
    upload.state = "cancelled"
    db.commit()
    desk_uploads.remove_parts(upload.id)
    return {"upload_id": str(upload.id), "state": "cancelled"}


# --- FTP footage ------------------------------------------------------------------------------------

class FootageIn(BaseModel):
    path: str | None = Field(default=None, max_length=1000)
    none: bool = False  # the story has no footage
    version: int


def _connect():
    try:
        return ftp.connect()
    except Exception as e:
        raise HTTPException(502, f"The FTP server cannot be reached: {type(e).__name__}.")


def _footage_snapshot(item: Item) -> dict:
    return {"footage": footage.footage_out(item)}


def _footage_pick(db: Session, caller: Caller, raw_path: str, district_code: str | None) -> footage.Match:
    """The footage at a path the desk picked by hand, checked and listed: a folder or file inside a district folder
    (422 otherwise), in the story's own district unless the caller is an admin (409), present on the FTP (422).
    Commits the session first, so no row lock is held while the FTP answers. Shared by PUT .../footage and the
    "+ New story" form (POST /desk/items)."""
    path = _safe_path(raw_path)
    district = footage.under_district(path, district_service.load(db))
    if district is None or path.count("/") < 2:
        raise HTTPException(422, "Pick a folder or file inside a district folder.")
    # Footage from another district's folder is almost always a mis-click; admins may still pick it.
    if district_code and district.code != district_code and not caller.can("ftp.manage"):
        raise HTTPException(409, f"{path} is in {district.name}'s folder, but this story is from "
                                 f"{district_code}. Fix the story's district, or ask an admin to pick it.")
    db.commit()  # no lock held while the FTP answers
    remote = _connect()
    try:
        match = footage.files_at(footage.Lister(remote, ttl=0), path)
    finally:
        remote.close()
    if match is None:
        raise HTTPException(422, f"{path} is not on the FTP server.")
    return match


def _apply_footage_pick(db: Session, item: Item, match: footage.Match) -> None:
    """Set a hand-picked footage (status manual) on a story locked by the caller, and queue its previews."""
    if match.path != item.footage_path:
        item.footage_left_out = None  # files taken off another folder
    item.footage_status, item.footage_path = "manual", match.path
    item.footage_files, item.footage_bytes, item.footage_checked_at = match.files, match.bytes, now()
    footage_previews.queue(db, item, refresh=True)


@router.post("/items/{item_id}/footage/recheck")
def recheck_footage(item_id: uuid.UUID, caller: Caller = Depends(require("desk.review")),
                    db: Session = Depends(get_db)):
    """Run the matcher now, without the listing cache, and look for another FOOTAGE_WAIT_HOURS from now. A manual pick is re-listed (files keep arriving)."""
    item = _item(db, item_id, lock=True, caller=caller)
    if item.footage_status == "none" and not footage.eligible(item):  # "no footage" taken back; nothing to search with yet
        item.footage_status = "not_checked"
        item.version += 1
        item_changed(db, item)
        db.commit()
        return {"item": item_out(item, full=caller.can("page.inbox"), desk=True)}
    if item.footage_status != "manual" and not footage.eligible(item):
        reason = ("it is not a story" if item.kind != "story" else "it has no district" if item.district is None
                  else "its district has no FTP folder" if not item.district.ftp_folder
                  else "it has no reporter slug")
        raise HTTPException(409, f"Nothing to look for: {reason}. Pick the footage by hand instead.")
    if item.footage_status != "manual":  # the search starts over: often for the first minutes, then up to FOOTAGE_WAIT_HOURS
        item.footage_wait_until = now() + footage.wait_hours()
    if item.footage_status in ("not_found", "not_checked", "none"):  # none: the desk looks for it again
        item.footage_status = "waiting"
    checked = (item.footage_status, item.footage_path)  # what this check is computed for
    db.commit()
    remote = _connect()
    try:
        match = footage.compute(footage.Lister(remote, ttl=0), item)
    except Exception as e:
        raise HTTPException(502, f"Reading the FTP server failed: {type(e).__name__}.")
    finally:
        remote.close()
    item = db.get(Item, item_id, with_for_update=True, populate_existing=True)
    _refuse_merged(item, caller)  # merged while the FTP answered
    # No lock was held while the FTP answered: if the desk picked (or changed, or cleared) a manual path
    # meanwhile, this result belongs to the old state; drop it, as footage_scan does.
    if {"manual", "none"} & {checked[0], item.footage_status} and (item.footage_status, item.footage_path) != checked:
        db.rollback()
        return {"item": item_out(db.get(Item, item_id), full=caller.can("page.inbox"), desk=True)}
    footage.apply(item, match, now())
    footage_previews.queue(db, item, refresh=True)  # new files, and failed or expired ones made again
    item_changed(db, item)
    db.commit()
    return {"item": item_out(item, full=caller.can("page.inbox"), desk=True)}


@router.put("/items/{item_id}/footage")
def set_footage(item_id: uuid.UUID, body: FootageIn, caller: Caller = Depends(require("desk.review")),
                db: Session = Depends(get_db)):
    """The desk picks the footage by hand (status manual), clears its pick (path null: back to waiting), or says the story
    has none (none true: not looked for any more, until the desk asks again)."""
    item = _item(db, item_id, lock=True, caller=caller)
    if body.version != item.version:
        raise HTTPException(409, "Someone else changed this story. Reload it and try again.")
    before = _footage_snapshot(item)
    if body.none:
        if body.path:
            raise HTTPException(422, "Send a footage path or none, not both.")
        footage.none(item)
    elif body.path is None or not body.path.strip():
        item.footage_status, item.footage_path, item.footage_files, item.footage_bytes = "not_checked", None, [], 0
        item.footage_wait_until = None
        footage.start(item)
        if item.footage_status == "waiting":
            item.footage_wait_until = max(item.received_at + footage.wait_hours(), now() + footage.wait_hours())
    else:
        match = _footage_pick(db, caller, body.path, item.district_code)  # commits: no lock held while the FTP answers
        item = db.get(Item, item_id, with_for_update=True, populate_existing=True)
        _refuse_merged(item, caller)  # merged while the FTP answered
        if body.version != item.version:
            raise HTTPException(409, "Someone else changed this story. Reload it and try again.")
        _apply_footage_pick(db, item, match)
    item.version += 1
    db.add(Audit(actor_id=caller.user.id, action="item.footage", target_type="item", target_id=str(item.id),
                 before=before, after=_footage_snapshot(item)))
    item_changed(db, item)
    db.commit()
    return {"item": item_out(item, full=caller.can("page.inbox"), desk=True)}


class FootageLeftOutIn(BaseModel):
    path: str = Field(max_length=1000)  # the footage folder the names are of
    names: list[Annotated[str, Field(max_length=500)]] = Field(max_length=5000)  # all that stay out; the others are back in


@router.put("/items/{item_id}/footage/left-out")
def leave_out_footage(item_id: uuid.UUID, body: FootageLeftOutIn, caller: Caller = Depends(require("desk.review", ("page.inbox",))),
                      db: Session = Depends(get_db)):
    """The files of the footage folder the desk took off a story. Only noted here: nothing on the newsroom drive is
    changed, moved or deleted, and Octopus is still given the folder. Only before the story is decided."""
    item = _item(db, item_id, lock=True, caller=caller)
    _from(item, UNDECIDED, "changed")
    if not item.footage_path or item.footage_path != body.path:
        raise HTTPException(409, "This story's footage folder changed. Check it again.")
    before = footage.left_out(item)
    there = {f.get("name") for f in item.footage_files or [] if isinstance(f, dict)}
    names = set(body.names) & (there | set(before))  # only files of this folder
    if names != set(before):
        item.footage_left_out = {"path": item.footage_path, "names": sorted(names)} if names else None
        db.add(Audit(actor_id=caller.user.id, action="item.footage_left_out", target_type="item", target_id=str(item.id),
                     before={"names": before}, after={"path": item.footage_path, "names": sorted(names)}))
        item_changed(db, item, reporter=False, portal=False)
    db.commit()
    db.refresh(item)
    return {"item": _item_json(db, caller, item)}


@router.get("/items/{item_id}/slug-choices")
def slug_choices_for(item_id: uuid.UUID, caller: Caller = Depends(require("desk.view", ("page.inbox",))),
                     db: Session = Depends(get_db)):
    """The slugs the desk can pick from for a story whose slug the house built: the mix the picker uses, the trained
    model's own words and the rules' own (distinct only). Read-only: picking one is the usual PATCH with that slug.
    Empty list when there is nothing to choose between (model off, no reporter yet, slug typed by the reporter or edited)."""
    item = db.get(Item, item_id)
    if item is None:
        raise HTTPException(404, "Story not found.")
    current = item.slug
    choices = slug_choices(db, item, release=db.rollback)  # read-only: the connection goes back before the model is asked
    db.rollback()
    return {"choices": [{**c, "current": c["slug"] == current} for c in choices]}


@router.get("/items/{item_id}/footage/search")
def search_footage(item_id: uuid.UUID, q: str = Query("", max_length=200), days: int = Query(1, ge=0, le=7),
                   district: str | None = Query(None, max_length=16), fresh: bool = False,
                   caller: Caller = Depends(require("desk.review", ("page.inbox",))), db: Session = Depends(get_db)):
    """Search one district's folders around the story's dates for footage. Read-only: nothing is saved
    (PUT .../footage saves the pick). district: another district's code; default the story's own.
    fresh: read the folders again instead of using cached listings (the desk's Try again)."""
    item = db.get(Item, item_id)
    if item is None:
        raise HTTPException(404, "Story not found.")
    code = (district or item.district_code or "").upper()
    if not code:
        raise HTTPException(422, "This story has no district. Choose one to search.")
    parsed = item.parsed if isinstance(item.parsed, dict) else {}  # JSONB: not trusted to be an object
    dates = footage_search.search_dates(footage_search.received_day_of(item.received_at), parsed.get("date"), days)
    return _search_footage(db, code, dates=dates, days=days, q=q, hint=item.reporter_slug or item.slug or "",
                           fresh=fresh, what=f"item {item_id}")


@router.get("/footage/search")
def search_footage_new(q: str = Query("", max_length=200), days: int = Query(1, ge=0, le=7),
                       district: str | None = Query(None, max_length=16), fresh: bool = False,
                       caller: Caller = Depends(require("desk.review", ("page.inbox",))),
                       db: Session = Depends(get_db)):
    """The same search with no story yet: the folder picker of the "+ New story" form (owner, 19 Dec 2026). The days
    are counted around today (IST); district is required (422 without it). Same answer as the story's search."""
    code = (district or "").upper()
    if not code:
        raise HTTPException(422, "Choose a district to search.")
    dates = footage_search.search_dates(footage_search.received_day_of(now()), None, days)
    return _search_footage(db, code, dates=dates, days=days, q=q, hint="", fresh=fresh, what="a new story")


def _search_footage(db: Session, code: str, *, dates, days: int, q: str, hint: str, fresh: bool, what: str) -> dict:
    """One district's folders on those dates, matched against q (and the slug hint). 422 for a district with no FTP
    folder, 503 when too many searches run at once, 502 when the FTP cannot be read. Commits first: nothing is held
    while the FTP answers."""
    chosen = next((d for d in district_service.load(db) if d.code.upper() == code), None)
    if chosen is None or not chosen.ftp_folder:
        raise HTTPException(422, f"No FTP folder for district {code}.")
    db.commit()  # nothing held while the FTP answers
    remote = footage_search.LazyRemote(_connect)  # logs in only if a folder is not in the listing cache
    try:
        with footage_search.slot():
            try:
                lister = footage.Lister(remote, ttl=0 if fresh else None)
                results, total = footage_search.search(lister, chosen, dates=dates, query=q, hint=hint)
            finally:
                remote.close()  # while holding the place, so no extra login starts during QUIT
    except footage_search.Busy:
        raise HTTPException(503, "Too many footage searches at once. Try again in a moment.")
    except HTTPException:
        raise  # _connect's 502: the FTP server cannot be reached
    except Exception as e:
        log.exception("footage search failed: %s, district %s", what, chosen.code)
        raise HTTPException(502, f"Reading the FTP server failed: {type(e).__name__}.")
    finally:
        remote.close()
    return {"district": chosen.code, "days": days, "total": total,
            "results": [{"name": e.name, "path": path, "dir": e.is_dir, "size": e.size, "modified": _iso(e.modified)}
                        for path, e in results]}


def _safe_path(raw: str) -> str:
    # Control characters (NUL, CR, LF ...) make ftplib raise ValueError (a 500); refuse them here
    if ".." in re.split(r"[\\/]", raw) or _CONTROL_CHARS.search(raw):
        raise HTTPException(422, "Bad path.")
    return ftp.clean_path("/" + raw.strip().lstrip("/"))


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if dt else None


class PickedIn(BaseModel):
    path: str = Field(min_length=1, max_length=1000)
    refresh: bool = False  # just picked, not asked again: failed and expired previews are made again


@router.post("/footage/files")
def picked_footage(body: PickedIn, caller: Caller = Depends(require("desk.review", ("page.inbox",))),
                   db: Session = Depends(get_db)):
    """The files of a folder (or the one file) picked in New story, before the story exists, as a story's own footage is
    shown. Their previews are queued; the form asks again while some are pending (the folder's listing is then cached).
    Nothing is saved on a story, and the FTP is only read."""
    path = _safe_path(body.path)
    if footage.under_district(path, district_service.load(db)) is None or path.count("/") < 2:
        raise HTTPException(422, "Pick a folder or file inside a district folder.")
    db.commit()  # nothing held while the FTP answers
    remote = footage_search.LazyRemote(_connect)
    try:
        with footage_search.slot():
            try:
                match = footage.files_at(footage.Lister(remote), path)
            finally:
                remote.close()
    except footage_search.Busy:
        raise HTTPException(503, "Too many footage searches at once. Try again in a moment.")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Reading the FTP server failed: {type(e).__name__}.")
    if match is None:
        raise HTTPException(422, f"{path} is not on the FTP server.")
    picked = footage_previews.Picked(match.path, match.files)
    footage_previews.queue(db, picked, refresh=body.refresh)
    db.commit()
    out = {"status": "manual", "path": match.path, "files": list(match.files), "bytes": match.bytes,
           "checked_at": None, "wait_until": None}
    return {"footage": footage_previews.annotate(out, picked, footage_previews.rows_for(db, [picked]))}


@router.get("/ftp/browse")
def browse_ftp(path: str = Query("/", max_length=1000),
               caller: Caller = Depends(require("desk.review", ("page.inbox",))), db: Session = Depends(get_db)):
    """Read-only listing of the newsroom FTP, only inside district folders and FTP_WRITE_ROOT.
    path=/ lists the district folders (and the write root) that exist on the server."""
    path = _safe_path(path)
    districts = district_service.load(db)
    root = ftp.write_root()
    allowed_tops = {d.ftp_folder.strip("/") for d in districts if d.ftp_folder}
    if root != "/":
        allowed_tops.add(root.strip("/").split("/")[0])
    in_root = root != "/" and (path == root or path.startswith(root + "/"))
    if path != "/" and footage.under_district(path, districts) is None and not in_root:
        raise HTTPException(403, "Only district folders and the Samvadia folder can be browsed.")
    remote = _connect()
    try:
        entries = remote.scan(path)
    except Exception as e:
        raise HTTPException(502, f"Reading the FTP server failed: {type(e).__name__}.")
    finally:
        remote.close()
    if path == "/":
        entries = [e for e in entries if e.is_dir and e.name in allowed_tops]
    entries = [e for e in entries if e.is_dir or not footage.skipped(e.name)]
    entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
    return {"path": path, "entries": [{"name": e.name, "dir": e.is_dir, "size": e.size, "modified": _iso(e.modified)}
                                      for e in entries]}


# --- stories and the Octopus feed -----------------------------------------------------------------

def _published(db: Session, item: Item) -> Story:
    if item.review_state != "approved":
        raise HTTPException(409, "Only an approved story can be updated or killed.")
    story = latest_story(db, item)
    if story is None:
        raise HTTPException(409, "This story was never published.")
    if story.kind == "kill":
        raise HTTPException(409, "This story was killed.")
    return story


@router.post("/items/{item_id}/publish-update")
def publish_update(item_id: uuid.UUID, caller: Caller = Depends(require("feed.manage")), db: Session = Depends(get_db)):
    """Send the item's current text as a correction: a new story, version + 1, UPDATE in the title,
    and a (( )) line naming the slug it replaces. The old story is never edited; Octopus would ignore it."""
    item = _item(db, item_id, lock=True, caller=caller)
    _published(db, item)
    story = create_story(db, item, caller.user, "update")
    db.add(Audit(actor_id=caller.user.id, action="story.update", target_type="item", target_id=str(item.id),
                 after=story_out(story)))
    item_changed(db, item)
    db.commit()
    return {"story": story_out(story)}


@router.post("/items/{item_id}/kill")
def kill(item_id: uuid.UUID, caller: Caller = Depends(require("feed.manage")), db: Session = Depends(get_db)):
    """Withdraw a published story: a new version titled KILL <slug>. Octopus cannot delete a wire, so this
    is a message to the desk; it needs a wire rule ('Title contains KILL' -> colour grey, tag KILL)."""
    item = _item(db, item_id, lock=True, caller=caller)
    _published(db, item)
    story = create_story(db, item, caller.user, "kill")
    db.add(Audit(actor_id=caller.user.id, action="story.kill", target_type="item", target_id=str(item.id),
                 after=story_out(story)))
    item_changed(db, item)
    db.commit()
    return {"story": story_out(story)}


@router.get("/stories")
def list_stories(item_id: uuid.UUID | None = None, limit: int = Query(100, le=500),
                 caller: Caller = Depends(require("feed.view", ("page.feed",))), db: Session = Depends(get_db)):
    """The feed page: every story with its state and when Octopus first collected it."""
    collected = collected_at_subquery().label("collected_at")
    stmt = select(Story, collected)
    if item_id:
        stmt = stmt.where(Story.item_id == item_id)
    rows = db.execute(stmt.order_by(Story.created_at.desc()).limit(limit)).all()
    return {"stories": [story_out(s, c) for s, c in rows]}


@router.get("/feed-now")
def feed_now(caller: Caller = Depends(require("feed.view", ("page.feed",))), db: Session = Depends(get_db)):
    """The feed page: the very document Octopus is given now (its address, which is secret, left out), when Octopus last
    read it, and the newest stories with their headline. The document itself is for super admins, as on the desk."""
    from app.api.feed import current_stories
    from app.services.rss import build_feed

    s = get_settings()
    current = current_stories(db)
    rows = db.execute(select(Story, Item.headline, Item.priority, collected_at_subquery().label("collected_at"))
                      .join(Item, Item.id == Story.item_id).where(Item.org_id == caller.user.org_id)
                      .order_by(Story.created_at.desc()).limit(200)).all()
    listed = {c["guid"] for c in current}
    last_ok = db.scalar(select(func.max(FeedLog.at)).where(FeedLog.status.in_((200, 304))))
    xml = build_feed(current, self_url="(hidden)", link_base=s.feed_link_base, title=s.feed_title).decode("utf-8") \
        if caller.user.role == "super_admin" else None
    return {"xml": xml,
            "count": len(current), "last_read_at": last_ok.isoformat() if last_ok else None,
            "stories": [{**story_out(story, collected), "headline": headline, "priority": priority, "in_feed": story.guid in listed}
                        for story, headline, priority, collected in rows]}


FOLDERS_PAGE = 50
_drive_look = threading.Lock()


def _on_drive(folders: list[str]) -> dict[str, bool | None]:
    """Whether each folder is on the newsroom drive now: where stories are saved today (the test folder in test mode) or
    at its own place. None when the drive does not answer, or hangs on somebody else's look: one worker at most waits
    for a share that is gone."""
    if not _drive_look.acquire(timeout=2):
        return dict.fromkeys(folders)
    drive = get_settings().newsroom_drive_dir.strip()
    try:
        roots = {drive, ftp.upload_dir()} - {""} if drive else set()
        if not roots or not Path(drive).is_dir():
            return dict.fromkeys(folders)
        out: dict[str, bool | None] = {}
        for folder in folders:
            parts = [p for p in folder.replace("\\", "/").split("/") if p]
            safe = bool(parts) and not any(p in (".", "..") or ":" in p for p in parts)
            out[folder] = safe and any(Path(root, *parts).is_dir() for root in roots)
        return out
    except (OSError, RuntimeError) as e:
        log.warning("newsroom drive not readable: %s", type(e).__name__)
        return dict.fromkeys(folders)
    finally:
        _drive_look.release()


@router.get("/ftp/folders")
def saved_folders(day: date | None = None, district: str | None = Query(None, max_length=8),
                  q: str | None = Query(None, max_length=100), offset: int = Query(0, ge=0, le=100_000),
                  caller: Caller = Depends(require("desk.view", ("page.ftp",))), db: Session = Depends(get_db)):
    """The FTP folders page: every approved story that has a folder, of any day, newest first. days counts all of them
    for the tree; the list is the day, district and words asked for, FOLDERS_PAGE at a time."""
    saved = and_(Item.org_id == caller.user.org_id, Item.review_state == "approved", Item.ftp_folder.is_not(None))
    ist_day = func.date(func.timezone("UTC", Item.received_at) + IST_SHIFT)
    days: dict[str, dict] = {}
    for d, code, name, n in db.execute(
            select(ist_day, Item.district_code, Location.name, func.count()).outerjoin(Location, Location.code == Item.district_code)
            .where(saved).group_by(ist_day, Item.district_code, Location.name).order_by(ist_day.desc(), Location.name)):
        row = days.setdefault(d.isoformat(), {"date": d.isoformat(), "count": 0, "districts": []})
        row["count"] += n
        row["districts"].append({"code": code, "name": name, "count": n})
    size = db.scalar(select(func.coalesce(func.sum(Media.size_bytes), 0)).join(Item, Item.id == Media.item_id)
                     .where(saved, Media.state == "on_ftp"))
    folder_count = db.scalar(select(func.count(distinct(func.lower(Item.ftp_folder)))).where(saved))
    wanted = [saved]
    if day:
        wanted.append(ist_day == day)
    if district:
        wanted.append(Item.district_code == district)
    if words := (q or "").strip():
        like = "%" + words.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        wanted.append(or_(Item.slug.ilike(like), Item.headline.ilike(like)))
    items = db.execute(select(Item, Location.name).outerjoin(Location, Location.code == Item.district_code).where(*wanted)
                       .order_by(Item.received_at.desc(), Item.id).offset(offset).limit(FOLDERS_PAGE + 1)).all()
    page = items[:FOLDERS_PAGE]
    files: dict[uuid.UUID, list[dict]] = {}
    for m in db.scalars(select(Media).where(Media.item_id.in_([i.id for i, _ in page]), Media.state == "on_ftp")
                        .order_by(Media.received_at, Media.created_at)):
        files.setdefault(m.item_id, []).append({"name": (m.ftp_path or m.file_name or "").rsplit("/", 1)[-1],
                                                "content_type": m.content_type, "size_bytes": m.size_bytes})
    out = [{"item_id": str(i.id), "slug": i.slug, "headline": i.headline, "priority": i.priority, "district_code": i.district_code,
            "district": name, "folder": i.ftp_folder, "received_at": i.received_at.isoformat(),
            "approved_at": i.reviewed_at.isoformat() if i.reviewed_at else None, "files": files.get(i.id, [])} for i, name in page]
    db.rollback()  # no database connection is held while a slow drive answers
    there = _on_drive([f["folder"] for f in out])
    return {"days": list(days.values()), "total": sum(d["count"] for d in days.values()), "folder_count": folder_count or 0, "size_bytes": int(size or 0),
            "folders": [{**f, "on_drive": there[f["folder"]]} for f in out], "more": len(items) > FOLDERS_PAGE}


@router.get("/drive")
def drive_space(caller: Caller = Depends(require("desk.view", ("page.ftp",))), db: Session = Depends(get_db)):
    """Whether the newsroom drive answers, and its free space. No path is given."""
    db.rollback()  # no database connection is held while a slow drive answers
    folder = get_settings().newsroom_drive_dir.strip()
    try:
        space = shutil.disk_usage(folder) if folder else None
    except OSError as e:
        log.warning("newsroom drive not readable: %s", type(e).__name__)
        space = None
    return {"connected": space is not None, "free_bytes": space.free if space else None, "total_bytes": space.total if space else None}


@router.get("/feed-log")
def feed_log(limit: int = Query(50, le=500), caller: Caller = Depends(require("feed.manage", ("page.feed",))),
             db: Session = Depends(get_db)):
    rows = db.scalars(select(FeedLog).order_by(FeedLog.id.desc()).limit(limit))
    last_ok = db.scalar(select(func.max(FeedLog.at)).where(FeedLog.status.in_((200, 304))))
    return {"last_collected_at": last_ok.isoformat() if last_ok else None,
            "requests": [{"at": r.at.isoformat(), "client_ip": r.client_ip, "status": r.status,
                          "item_count": r.item_count} for r in rows]}


@router.get("/activity")
def activity(limit: int = Query(50, le=200), caller: Caller = Depends(require("desk.view", ("page.dashboard",))),
             db: Session = Depends(get_db)):
    rows = db.scalars(select(Audit).order_by(Audit.id.desc()).limit(limit)).all()
    return {"activity": [{"id": a.id, "action": a.action, "target_type": a.target_type, "target_id": a.target_id,
                          "actor_id": str(a.actor_id) if a.actor_id else None, "actor": a.actor,
                          "at": a.created_at.isoformat()}
                         for a in rows]}
