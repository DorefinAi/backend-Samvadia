r"""What every channel shares: find or create the item, add messages and files, build the slug,
and hand the item to the FTP upload job.

    message/file arrives -> item (collecting) -> finalize -> the reporter's own slug -> uploading -> on_ftp
                                                       \-> needs_desk (no slug yet, or no reporter): the desk presses
                                                           Generate in New story (slug_idea) or types one

Every email and WhatsApp message is also read for the slug the reporter typed (app/services/reporter_slug.py),
the district and the item kind (app/services/triage.py). With a reporter's slug the folder name comes from it,
so an unknown sender's story goes to FTP without waiting for the desk, and the FTP footage matcher can look for
the reporter's own upload (app/services/footage.py).
"""
import logging
import random
import re
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.events import emit, item_changed
from app.jobs import RetryLater, enqueue
from app.models import (
    Audit, FetchRun, Item, KnownNumber, Location, Media, Message, Reporter, ReporterEmail, ReporterPhone, Story,
)
from app.services import districts as district_service
from app.services import district_suggest, duplicates, footage, ftp
from app.services import slug_llm, slug_model, slug_subject
from app.services.filenames import kind_of
from app.services.reporter_slug import ParsedSlug, folder_slug, parse, parse_message
from app.services.slug import IST, SLUG_MAX, SlugError, build_slug, reporter_in_slug, story_types, subject_words
from app.services.triage import classify
from app.services.whatsapp import digits, is_label

log = logging.getLogger("intake")

HEADLINE_MAX = 160
EMAIL_THREAD_WINDOW = timedelta(days=3)
WAITING_STATES = ("awaiting_upload", "downloading")
# Not a verdict yet: an email reply in the thread still joins the item (held = parked, sent_back = waiting for
# exactly that reply)
OPEN_REVIEW_STATES = ("pending", "held", "sent_back")


def find_reporter(db: Session, *, phone: str | None = None, email: str | None = None) -> Reporter | None:
    if phone:
        number = digits(phone)
        listed = select(ReporterPhone.reporter_id).where(ReporterPhone.phone == number)
        return db.scalar(select(Reporter).where(Reporter.active, or_(Reporter.phone == number, Reporter.id.in_(listed)))
                         .order_by(Reporter.created_at).limit(1))
    if email:
        address = email.strip().lower()
        if not address:
            return None
        listed = select(ReporterEmail.reporter_id).where(ReporterEmail.email == address)
        return db.scalar(select(Reporter).where(Reporter.active, or_(Reporter.email == address, Reporter.id.in_(listed)))
                         .order_by(Reporter.created_at).limit(1))
    return None


def first_line(text: str) -> str:
    line = next((l.strip() for l in (text or "").splitlines() if l.strip()), "")
    return line[:HEADLINE_MAX]


def known_name(db: Session, phone: str | None) -> str | None:
    """The name saved for a number that is not a reporter (desk, office, official), else None."""
    number = digits(phone)
    return db.scalar(select(KnownNumber.name).where(KnownNumber.phone == number)) if number else None


def new_item(db: Session, *, source: str, reporter: Reporter | None, sender_name: str | None,
             sender_contact: str | None, conversation_key: str | None, received_at: datetime,
             headline: str = "", body: str = "") -> Item:
    if reporter is None and source == "whatsapp":
        sender_name = known_name(db, sender_contact) or sender_name
    item = Item(
        id=uuid.uuid4(), org_id=get_settings().org_id, source=source, reporter_id=reporter.id if reporter else None,
        sender_name=sender_name or (reporter.name if reporter else None), sender_contact=sender_contact,
        conversation_key=conversation_key, headline=headline, body=body, received_at=received_at,
        last_message_at=received_at, intake_state="collecting", review_state="pending",
        blind=random.random() < get_settings().blind_rate,
        district_code=reporter.district_code if reporter else None,
    )
    db.add(item)
    db.flush()
    db.refresh(item)  # loads the reporter and district relationships
    return item


def clean_tags(tags: list[str]) -> list[str]:
    out: list[str] = []
    for tag in tags:
        tag = " ".join(tag.split())[:40]
        if tag and tag.lower() not in (t.lower() for t in out):
            out.append(tag)
    return out


def new_report(db: Session, reporter, *, headline: str, body: str, notes: str | None, subject: str | None,
               story_type: str | None, tags: list[str], received_at, conversation_key: str | None = None) -> Item:
    """A reporter's own story, from the portal API (app/api/reporter.py) or the cloud portal
    (app/services/portal_cloud.py): one way in."""
    text = body if not notes else f"{body}\n\n{notes}"
    item = new_item(db, source="portal", reporter=reporter, sender_name=reporter.name,
                    sender_contact=reporter.phone or reporter.email, conversation_key=conversation_key,
                    received_at=received_at, headline=headline.strip(), body=text.strip())
    item.slug_subject = (subject or "").strip() or None
    item.story_type = story_type
    item.tags = clean_tags(tags)
    if any("breaking" in t.lower() for t in item.tags):
        item.priority = "breaking"
    return item


def add_message(db: Session, *, source: str, external_id: str, sender_contact: str | None, sender_name: str | None,
                text: str, received_at: datetime, raw: dict, conversation_key: str,
                reporter: Reporter | None, subject: str | None = None,
                in_body: bool = True) -> tuple[Item, Message, bool] | None:
    """Attach a message to the open item for this sender/thread, or start a new item.
    Returns (item, message, item_is_new), or None for a message we already have
    (Meta and Graph can deliver the same message twice). in_body False: the message is kept and shown, but its text
    is a note (WhatsApp did not pass on the content) and stays out of the story's headline and body."""
    if db.scalar(select(Message.id).where(Message.source == source, Message.external_id == external_id)):
        return None
    item = _open_item(db, source, conversation_key, received_at)
    if item is not None and (source != "whatsapp" or item.review_state == "sent_back"):
        # A reply may reopen a sent-back story, and the desk may decide or merge an email thread's story meanwhile
        # (app/services/merge.py moves its messages and files): re-read the row under a lock before changing anything,
        # so what the desk did is seen and never undone. An email story no longer open takes no reply: a new one starts.
        db.flush()  # refresh would drop unflushed changes (e.g. an earlier message in the same webhook)
        db.refresh(item, with_for_update=True)
        if source != "whatsapp" and (item.merged_into is not None or item.review_state not in OPEN_REVIEW_STATES):
            item = None
    created = item is None
    story_text = text if in_body else ""
    if created:
        item = new_item(db, source=source, reporter=reporter, sender_name=sender_name, sender_contact=sender_contact,
                        conversation_key=conversation_key, received_at=received_at,
                        headline=(subject or first_line(story_text))[:HEADLINE_MAX], body=story_text)
    else:
        if story_text:
            item.body = f"{item.body}\n\n{story_text}".strip()
        if not item.headline:
            item.headline = (subject or first_line(story_text))[:HEADLINE_MAX]
        item.last_message_at = max(item.last_message_at, received_at)
        if received_at < item.received_at and item.intake_state == "collecting":
            item.received_at = received_at  # delivered second, sent first: the story starts at it (no slug yet)
        if item.intake_state in ("ready", "on_ftp", "ftp_failed"):
            item.intake_state = "collecting"  # a reply with more files: upload the new ones too
        if item.review_state == "sent_back":  # still, under the lock taken above
            _reply_reopens(db, item)
    message = Message(item_id=item.id, source=source, external_id=external_id, sender_contact=sender_contact,
                      text=text, raw=raw, received_at=received_at)
    db.add(message)
    db.flush()
    safe_annotate(db, item, subject=subject, text=text, sender_address=sender_contact, sender_name=sender_name,
                  created=created)
    return item, message, created


def reporter_copy(db: Session, item: Item) -> tuple[str, str]:
    """The headline and body as the reporter sent them, before any desk edit (for decisions.headline_changed and
    body_edit_distance on approve).
    - WhatsApp and email: rebuilt from the item's messages with the same rule add_message uses (headline = the
      first subject, else the first line of text; bodies joined by a blank line), so a reply that lands after a
      desk edit still counts as the reporter's copy, not the desk's. Messages are taken in received_at order;
      add_message saw them in arrival order, which differs only if a channel delivers out of order.
    - Portal (no messages): the text before the desk's first edit (the earliest item.edit audit row), else the
      item as it is now (never edited)."""
    # The newsroom's replies are not the reporter's. != "out", not == "in": a message not yet flushed has direction
    # None (the model's default is applied at flush).
    messages = sorted((m for m in item.messages if m.direction != "out" and not is_label(m)),
                      key=lambda m: (m.received_at, m.created_at))
    if messages:
        headline, body = "", None
        for m in messages:
            subject = (m.raw or {}).get("subject") if isinstance(m.raw, dict) else None
            if not headline:
                headline = ((subject if isinstance(subject, str) else None) or first_line(m.text))[:HEADLINE_MAX]
            if body is None:
                body = m.text
            elif m.text:
                body = f"{body}\n\n{m.text}".strip()
        return headline, body or ""
    first_edit = db.scalar(select(Audit).where(Audit.action == "item.edit", Audit.target_type == "item",
                                               Audit.target_id == str(item.id)).order_by(Audit.id).limit(1))
    if first_edit is not None and first_edit.before:
        return first_edit.before.get("headline") or "", first_edit.before.get("body") or ""
    return item.headline, item.body


def _reply_reopens(db: Session, item: Item) -> None:
    """The reporter answered a send-back: the item is back in the desk's pending queue. No decisions row (those
    are the desk's labels and need a user); the audit log keeps what was asked, and so does the needs_more row.
    The caller holds the item's row lock (add_message), so review_state here is current, not a stale read."""
    db.add(Audit(actor_id=None, action="item.reply_reopen", target_type="item", target_id=str(item.id),
                 before={"review_state": item.review_state, "reject_note": item.reject_note},
                 after={"review_state": "pending"}))
    item.review_state, item.reject_note = "pending", None
    item.version += 1


def safe_annotate(db: Session, item: Item, **kwargs) -> bool:
    """annotate() in a savepoint: if reading the slug, district or kind fails, the message is still stored,
    just without them (logged). Returns False on failure."""
    try:
        with db.begin_nested():
            annotate(db, item, **kwargs)
        return True
    except Exception:
        log.exception("could not read slug/district/kind for item %s; stored without them", item.id,
                      extra={"slug": item.slug, "item_id": str(item.id)})
        return False


def read_slug(source: str, subject: str | None, text: str | None, received_at: datetime,
              districts: list[district_service.District]) -> ParsedSlug | None:
    """The slug the reporter typed. In an email or a WhatsApp message it may stand anywhere in the text (owner, 26 Dec
    2026); elsewhere only in the first line."""
    known = {"received": received_at.astimezone(IST).date(), "aliases": district_service.all_aliases(districts),
             "hindi": district_service.hindi_names(districts)}
    if source in ("outlook", "whatsapp"):
        return parse_message(subject, text, **known)
    return parse(subject, first_line(text or ""), **known)


def annotate(db: Session, item: Item, *, subject: str | None, text: str | None, sender_address: str | None = None,
             sender_name: str | None = None, created: bool = True,
             districts: list[district_service.District] | None = None) -> None:
    """Fill reporter_slug, slug_key, parsed, district (or the district suggestion) and kind from one message, then
    start the footage search.
    The slug fields are set by the first message that carries a slug (WhatsApp: the slug may come after the photo)."""
    districts = districts if districts is not None else district_service.load(db)
    line = first_line(text or "")
    found_slug = False
    if not item.reporter_slug and item.source != "portal":  # portal reports have no typed slug
        parsed = read_slug(item.source, subject, text, item.received_at, districts)
        if parsed:
            item.reporter_slug, item.slug_key, item.parsed = parsed.reporter_slug, parsed.slug_key, parsed.stored()
            found_slug = True
            if not item.story_type:
                item.story_type = story_types(parsed.types)  # all of them: AV_AVB
    if found_slug or item.district_code is None:
        assign_district(db, item, districts)
    district_suggest.refresh(db, item, districts)  # only a story with no district gets one (switch on)
    if created or found_slug:
        item.kind = classify(source=item.source, subject=subject, first_line=line, sender_address=sender_address,
                             sender_name=sender_name, known_reporter=item.reporter_id is not None,
                             has_slug=bool(item.reporter_slug))
    footage.start(item)


def assign_district(db: Session, item: Item, districts: list[district_service.District] | None = None) -> None:
    """The slug's city token first, then the reporter's district, then the reporter's (or the item's) city, then the one
    their own earlier slugs nearly always name (district_suggest.usual_district). A district
    the desk decided (set, confirmed, or a deliberate "No district") is never overwritten; a "tags are right" tick on
    a story with no district is no decision, so the rules may still set one (the tag is then the rules' again)."""
    if district_suggest.decided(item):
        return
    districts = districts if districts is not None else district_service.load(db)
    codes = {d.code for d in districts}
    found = district_service.match_token((item.parsed or {}).get("city_token"), districts)
    code = found.code if found else None
    reporter = item.reporter
    if code and reporter and _own_district_too(item, code, reporter.district_code, districts):
        code = reporter.district_code
    for candidate in (reporter.district_code if reporter else None, reporter.city_code if reporter else None,
                      item.city_code):
        if code is None and candidate in codes:
            code = candidate
    if code is None and item.district_code is None:
        code = district_suggest.usual_district(db, item, districts)
    if code and code != item.district_code:
        item.district_code = code
        item.district = db.get(Location, code)
        if (item.tag_sources or {}).get("district") == "human":  # only confirmed while empty: not the desk's pick
            item.tag_sources = {k: v for k, v in item.tag_sources.items() if k not in ("district", "district_none")}


def _own_district_too(item: Item, code: str, home: str | None, districts: list[district_service.District]) -> bool:
    """"bhawani mandi _ Delhi Mumbai 8 len ... _jhl 4": Delhi is a road's name, not the first word, and the slug names the
    reporter's own district as well: that one is the story's."""
    if not home or home == code:
        return False
    words = [w for w in re.split(r"[^A-Za-z\u0900-\u097f]+", item.reporter_slug or "") if w]
    places = [d.code if (d := district_service.match_token(w, districts)) else None for w in words]
    return bool(places) and places[0] is None and home in places


def reporter_linked(db: Session, item: Item) -> None:
    """The desk picked a reporter: a known reporter's mail is never not_a_story, and their district applies when
    the slug named none."""
    if item.reporter_id and item.kind == "not_a_story":
        item.kind = "story"
    assign_district(db, item)
    district_suggest.refresh(db, item)
    footage.start(item)


def _open_item(db: Session, source: str, conversation_key: str, received_at: datetime) -> Item | None:
    q = select(Item).where(Item.source == source, Item.conversation_key == conversation_key, Item.merged_into.is_(None))
    if source == "whatsapp":
        # A fixed window from the story's FIRST message (received_at): a chain of messages does not stretch it. A
        # message stamped before the story's first one (WhatsApp delivers out of order) still joins while the story
        # is open, if it is within one window of it; add_message then makes it the story's first message.
        window = timedelta(seconds=get_settings().whatsapp_merge_seconds)
        q = q.where(Item.intake_state == "collecting", Item.received_at >= received_at - window,
                    Item.received_at <= received_at + window)
        # Two open stories can both take it (one started just before it, one just after): the one whose window
        # (received_at .. received_at + window) holds the message first, then the earliest
        inside = case((Item.received_at <= received_at, 0), else_=1)
        return db.scalar(q.order_by(inside, Item.received_at, Item.id).limit(1))
    # email: replies in the same thread within 3 days, while the desk has not decided ('merged' is not open)
    q = q.where(Item.review_state.in_(OPEN_REVIEW_STATES), Item.received_at >= received_at - EMAIL_THREAD_WINDOW)
    return db.scalar(q.order_by(Item.last_message_at.desc()).limit(1))


def add_media(db: Session, item: Item, *, source: str, state: str, message: Message | None = None,
              original_name: str | None = None, content_type: str | None = None, external_ref: str | None = None,
              size_bytes: int | None = None, received_at: datetime | None = None,
              media_id: uuid.UUID | None = None) -> Media:
    """media_id: chosen by the caller when the file is stored under its key before the row exists (the desk's
    uploads, app/services/desk_uploads.py); else a new one."""
    media_id = media_id or uuid.uuid4()
    media = Media(
        id=media_id, item_id=item.id, message_id=message.id if message else None, source=source,
        original_name=original_name, content_type=content_type, kind=kind_of(content_type),
        external_ref=external_ref, size_bytes=size_bytes, state=state,
        storage_key=f"items/{item.id}/{media_id}", received_at=received_at or item.last_message_at,
    )
    db.add(media)
    db.flush()
    return media


def record_fetch(db: Session, source: str, titles: list[str], always: bool = False) -> None:
    """One fetch_runs row per pull that added something (or every manual Refresh)."""
    if titles or always:
        db.add(FetchRun(source=source, added=len(titles), titles=titles[:20]))
        emit(db, "desk", "fetch.run", {"source": source, "added": len(titles), "titles": titles[:20]})


def schedule_finalize(db: Session, item: Item, delay: float = 0) -> None:
    """Finalize after the quiet period. A later message schedules a later finalize; the earlier one then does nothing."""
    enqueue(db, "finalize_item", {"item_id": str(item.id), "after": item.last_message_at.isoformat()},
            delay=delay, max_attempts=6)


def same_slug_ci(db: Session, item: Item, base: str) -> str:
    """An existing story's slug when it differs only in letter case (the newsroom FTP runs on Windows), so both
    stories land in one folder; else base. A slug sent again shares the folder, it never becomes base_2."""
    return db.scalar(select(Item.slug).where(func.lower(Item.slug) == base.lower(), Item.id != item.id)
                     .order_by(Item.created_at).limit(1)) or base


def _picked_subject(db: Session, item: Item, reporter: Reporter, release=None, model: bool = True) -> str | None:
    """The slug's subject words picked from the story text (app/services/slug_subject.py): the words reporters
    would use, not the first words of the message. None when nothing usable is found; the caller falls back.
    release: called after everything is read from the database and before the trained model is asked (up to the
    model timeout); nothing of the session is used after it (the desk's open-time generation passes db.rollback).
    model=False: the rules only."""
    text = item.body or ""
    if item.headline and item.headline.strip() not in text:
        text = f"{item.headline}\n{text}"
    item_id = item.id
    try:  # a picker bug must not stop the upload: the old rule still builds a slug
        skip = _district_words(db) | slug_subject.name_words(reporter.name) | slug_subject.near_names(text, reporter.name)
        lex = slug_subject.lexicon()
        who = slug_subject.reporter_key(lex, item.sender_contact, *reporter.email_list)  # the reporter's own habits
        people = _people(db)
        rules = slug_subject.pick(text, skip=skip, people=people, max_words=get_settings().slug_subject_max_words,
                                  received=item.received_at.astimezone(IST).date(), words=lex, reporter=who)
        words = rules.words
        if model and get_settings().slug_model_enabled:  # the trained model mixed with the rules (slug_model.py); the rules' when it gives none
            who_name, city, usual = reporter.slug_code or reporter.name, item.city_code or reporter.city_code, \
                _reporter_usual(db, reporter.email_list, reporter.name, item.id, item.received_at)
            if release:
                release()
            words = slug_model.pick(rules, reporter=who_name, city=city, reporter_key=who, db_usual=usual, skip=skip,
                                    max_words=get_settings().slug_subject_max_words, people=people) or words
        elif model and get_settings().slug_llm_enabled:  # the local LLM's words first (slug_llm.py); the rules' when it gives none
            words = slug_llm.pick(text, reporter.name, skip, get_settings().slug_subject_max_words,
                                  received=item.received_at.astimezone(IST).date(),
                                  hint=[c.word for c in rules.candidates]) or words
    except Exception:
        log.exception("slug subject pick failed for item %s", item_id, extra={"item_id": str(item_id)})
        return None
    subject = " ".join(words)
    # only words the slug builder keeps: else it would park the story instead of falling back to the headline
    return subject if subject_words(subject) else None


def _reporter_usual(db: Session, emails: list[str], name: str | None, item_id: uuid.UUID | None, before: datetime) -> list[str]:
    """The reporter's latest typed slug subjects before this story (newest first, distinct, at most 6): the model's
    REPORTER_USUAL line. A failed read gives [] (the context file's older subjects are used)."""
    if not get_settings().slug_model_enabled:
        return []
    try:
        with db.begin_nested():
            rows = db.execute(select(Item.parsed).where(Item.sender_contact.in_(emails or [""]),
                                                        Item.reporter_slug.is_not(None), Item.id != item_id,
                                                        Item.received_at < before)
                              .order_by(Item.received_at.desc()).limit(40)).scalars().all()
    except SQLAlchemyError:
        return []
    out: list[str] = []
    for parsed in rows:
        s = slug_model.subject_text(slug_subject.reporter_words((parsed or {}).get("subject"), name))
        if s and s not in out:
            out.append(s)
        if len(out) >= slug_model.USUAL_N:
            break
    return out


_CHOICES: dict[tuple, list[dict]] = {}  # story + text + reporter + model files -> real choices (never an empty or failed answer)
_CHOICES_MAX = 256
_CHOICES_LOCK = threading.Lock()  # the endpoint runs in a thread pool


def slug_choices(db: Session, item: Item, release=None) -> list[dict]:
    """The slugs the desk can pick from for a story whose slug the house built (not typed by the reporter, not edited by
    the desk): the MIX (what the picker uses: ranker's top word + the trained model's words), the model's own words and
    the rules' own words, distinct only, each with the whole slug. [] when there is nothing to choose between (the model
    is off or gave nothing, every way gives the same subject). Never raises: a failure gives [].
    release: called once everything is read from the database and BEFORE the model is asked (up to the model timeout), so
    a caller can give its connection back (db.rollback); nothing of the session is used after it."""
    reporter = item.reporter
    if reporter is None or item.reporter_slug or item.slug_edited or not get_settings().slug_model_enabled:
        return []
    text = item.body or ""
    if item.headline and item.headline.strip() not in text:
        text = f"{item.headline}\n{text}"
    item_id, received_at, story_type = item.id, item.received_at, item.story_type or get_settings().default_story_type
    city = item.city_code or reporter.city_code
    slug_code, rname, sender, emails = reporter.slug_code, reporter.name, item.sender_contact, list(reporter.email_list)
    own = name_in_slug(db, reporter)
    stamp = (item_id, hash(text), story_type, city, reporter.id, slug_code, own, slug_model.context_stamp())
    with _CHOICES_LOCK:
        if stamp in _CHOICES:
            return _CHOICES[stamp]
    try:
        skip = _district_words(db) | slug_subject.name_words(rname)
        lex = slug_subject.lexicon()
        who = slug_subject.reporter_key(lex, sender, *emails)
        max_words = get_settings().slug_subject_max_words
        people = _people(db)
        rules = slug_subject.pick(text, skip=skip, people=people, max_words=max_words, words=lex, reporter=who,
                                  received=received_at.astimezone(IST).date())
        usual = _reporter_usual(db, emails, rname, item_id, received_at)
        if release:
            release()
        words = slug_model.model_words(rules, reporter=slug_code or rname, city=city, reporter_key=who, db_usual=usual, people=people)
        if not words:
            return []  # the model is down or said nothing: nothing to choose between, and nothing remembered
        with _CHOICES_LOCK:
            _WORDS[stamp] = words
        ways = [("mix", "Suggested", slug_model.mix([c.word for c in rules.candidates], words, skip, max_words)),
                ("model", "Model", [w for w in words if w not in skip][:max_words]),
                ("rules", "Rules", rules.words)]
        out: list[dict] = []
        for key, label, ws in ways:
            subject = " ".join(ws)
            if not subject_words(subject) or any(o["subject"] == subject for o in out):
                continue
            out.append({"id": key, "label": label, "subject": subject,
                        "slug": build_slug(received_at, city, subject, story_type, own, max_words)})
        out = out if len(out) > 1 else []
    except Exception:
        log.exception("slug choices failed for item %s", item_id, extra={"item_id": str(item_id)})
        return []
    with _CHOICES_LOCK:
        _CHOICES[stamp] = out
        while len(_CHOICES) > _CHOICES_MAX:
            _CHOICES.pop(next(iter(_CHOICES)))
    return out


class MagicBusy(Exception):
    """Too many magic requests are waiting on the model: the desk is told to try again in a moment."""


_MAGIC_SLOTS = threading.BoundedSemaphore(2)  # at most two requests use the model at once (the GPU is shared)
SLOT_WAIT_SECONDS = 8.0  # how long a press waits for its turn before the desk is told to try again
_WORDS: dict[tuple, list[str]] = {}  # the model's own (temperature 0) words per story text, as in _CHOICES


@dataclass(frozen=True)
class SlugAsk:
    """What a slug is made from: a story in the list, or the one being written in the desk's New story panel."""
    text: str
    received_at: datetime
    story_type: str
    city: str | None = None
    reporter_id: uuid.UUID | None = None
    slug_code: str | None = None  # what the model was trained on
    signs: str | None = None  # the name the slug ends with (name_in_slug)
    name: str | None = None
    emails: tuple[str, ...] = ()
    sender: str | None = None
    item_id: uuid.UUID | None = None
    dated: datetime | None = None  # the day in the slug; None: the day the story came in

    def slug(self, subject: str) -> str:
        return build_slug(self.dated or self.received_at, self.city, subject, self.story_type, self.signs,
                          get_settings().slug_subject_max_words)


def name_in_slug(db: Session, reporter: Reporter | None, new_name: str | None = None, new_code: str | None = None) -> str | None:
    """The reporter's name at the end of a slug Samvadia makes: the first name, the full name when another active reporter
    has the same first name (owner, 26 Dec 2026). new_name: a reporter being added now, not saved yet."""
    who = (reporter.name, reporter.slug_code) if reporter is not None else (new_name or new_code, new_code)
    q = select(Reporter.name, Reporter.slug_code).where(Reporter.active.is_(True))
    if reporter is not None:
        q = q.where(Reporter.id != reporter.id)
    return reporter_in_slug(*who, [tuple(r) for r in db.execute(q)])


def slug_magic(db: Session, item: Item, tried: list[str], release=None) -> dict | None:
    """slug_idea for a story as it is saved. None too for one without a reporter or with the reporter's own slug."""
    reporter = item.reporter
    if reporter is None or item.reporter_slug:
        return None
    text = item.body or ""
    if item.headline and item.headline.strip() not in text:
        text = f"{item.headline}\n{text}"
    return slug_idea(db, SlugAsk(
        text=text, received_at=item.received_at, story_type=item.story_type or get_settings().default_story_type,
        city=item.city_code or reporter.city_code, reporter_id=reporter.id, slug_code=reporter.slug_code,
        signs=name_in_slug(db, reporter),
        name=reporter.name, emails=tuple(reporter.email_list), sender=item.sender_contact, item_id=item.id), tried, release)


def slug_idea(db: Session, ask: SlugAsk, tried: list[str], release=None) -> dict | None:
    """A slug whose subject words differ from every slug in `tried` (the ones shown before); date, city, type and
    reporter stay. The order: the mix of rules and model (what a first press gives), the model's own words, the rules'
    own, the rules' next-best candidate windows, then fresh sampled answers of the model (a different one each time).
    "model": whether the model answered; without it the rules alone still give slugs. None when nothing new is found.
    Raises only MagicBusy. release as in slug_choices."""
    seen = {t.strip().lower() for t in tried if t}
    if ask.dated:  # one sent today already is not offered again (it would be refused at Send)
        today = ask.dated.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
        seen |= {s.lower() for s in db.scalars(select(Item.slug).where(
            Item.review_state == "approved", Item.reviewed_at >= today, Item.slug.is_not(None), Item.id != ask.item_id,
            Item.org_id == get_settings().org_id, Item.id.not_in(select(Story.item_id).where(Story.kind == "kill"))))}
    stamp = (ask.item_id, hash(ask.text), ask.story_type, ask.city, ask.reporter_id, ask.slug_code, ask.signs,
             slug_model.context_stamp())
    model_on, holding = get_settings().slug_model_enabled, False
    try:
        skip = _district_words(db) | slug_subject.name_words(ask.name) | slug_subject.near_names(ask.text, ask.name)
        lex = slug_subject.lexicon()
        who = slug_subject.reporter_key(lex, ask.sender, *ask.emails)
        max_words = get_settings().slug_subject_max_words
        people = _people(db)
        rules = slug_subject.pick(ask.text, skip=skip, people=people, max_words=max_words, words=lex, reporter=who,
                                  received=ask.received_at.astimezone(IST).date())
        usual = _reporter_usual(db, list(ask.emails), ask.name, ask.item_id, ask.received_at)
        if release:
            release()
        cands = [c.word for c in rules.candidates]
        with _CHOICES_LOCK:
            words = _WORDS.get(stamp) if model_on else None
        asked = dict(reporter=ask.slug_code or ask.name, city=ask.city, reporter_key=who, db_usual=usual, people=people)

        def turn() -> None:  # one of the model's places, waited for only when the model is really asked
            nonlocal holding
            if not holding:
                holding = _MAGIC_SLOTS.acquire(timeout=SLOT_WAIT_SECONDS)
                if not holding:
                    raise MagicBusy

        if model_on and words is None and cands:
            turn()
            words = slug_model.model_words(rules, **asked)
            if words:  # only a real answer is remembered, never a failure
                with _CHOICES_LOCK:
                    _WORDS[stamp] = words
                    while len(_WORDS) > _CHOICES_MAX:
                        _WORDS.pop(next(iter(_WORDS)))

        def make(label: str, picked: list[str]) -> dict | None:
            subject = " ".join(picked)
            if not any(any(c.isalpha() for c in w) for w in subject_words(subject)):
                return None  # nothing, or only numbers (a phone number, a bill): not a slug
            try:
                slug = ask.slug(subject)
            except SlugError:  # this one does not fit: try the next
                return None
            return None if slug.lower() in seen else {"id": "magic", "label": label, "subject": subject, "slug": slug,
                                                      "model": bool(words)}

        ordered: list[tuple[str, list[str]]] = []
        if words:
            ordered += [("Suggested", slug_model.mix(cands, words, skip, max_words)),
                        ("Model", [w for w in words if w not in skip][:max_words])]
        ordered.append(("Rules", rules.words))
        ordered += [("Rules", cands[i:i + max_words]) for i in range(1, 5) if len(cands[i:i + max_words]) >= 2]
        # the picker found nothing: the first words, without the paperwork, the reporter's name and the district
        first = [w for w in subject_words(slug_subject.without_paperwork(ask.text), 12) if w not in skip]
        ordered.append(("Rules", first[:max_words]))
        for label, ws in ordered:
            if (found := make(label, ws)):
                return found
        for _ in range(3 if words else 0):  # fresh answers: the model's own sampling gives a different one each time
            turn()
            fresh = slug_model.model_words(rules, temperature=0.8, **asked)
            if fresh and (found := make("Magic", slug_model.mix(cands, fresh, skip, max_words))):
                return found
    except MagicBusy:
        raise
    except Exception:
        log.exception("making a slug failed for item %s", ask.item_id, extra={"item_id": str(ask.item_id or "")})
    finally:
        if holding:
            _MAGIC_SLOTS.release()
    return None


def _people(db: Session) -> frozenset[str]:
    """Every reporter's name words, less the two that are topics: some entries of the list are not people."""
    try:  # in a savepoint, like the districts below: a failed read leaves the story's own transaction alone
        with db.begin_nested():
            names = [n for row in db.execute(select(Reporter.name, Reporter.slug_code)) for n in row]
    except SQLAlchemyError:
        log.warning("reporters unreadable for the slug subject", exc_info=True)
        return frozenset()
    return slug_subject.name_words(*names) - {"AAG", "BJP"}


def _district_words(db: Session) -> frozenset[str]:
    """District names the subject must not repeat. Read in a savepoint: a failed read is undone on its own and the
    built-in list is used, so the story's own transaction (and its close step) carries on."""
    try:
        with db.begin_nested():
            districts = district_service.load(db)
    except SQLAlchemyError:
        log.warning("districts unreadable for the slug subject; using the built-in list", exc_info=True)
        districts = district_service.seed_districts()
    return slug_subject.district_words(districts)


def arrival_slug(db: Session, item: Item) -> str | None:
    """The slug a story has without the desk: the one its reporter typed, or a reporter-app story's (reporters name their
    video on the FTP after it; the rules make it). None for every other: the desk presses Generate in New story, and the
    model is asked only then (owner, 22 Dec 2026)."""
    if item.source == "portal" or folder_slug(item.reporter_slug):
        return slug_for(db, item, model=False)
    if item.reporter is None:
        raise SlugError("Unknown sender: pick a reporter to build the slug.")
    return None


def slug_for(db: Session, item: Item, picked: str | None = None, model: bool = True) -> str:
    """The folder-safe form of the slug the reporter typed (ASCII, no reporter needed); only without one, the
    house slug built from the reporter, city, subject and type (picked: a subject already chosen for it, see
    desk.generate_slug). The slug is the FTP folder name and the Octopus title,
    whole (owner, 8 Dec 2026): it is never cut. A reporter's slug longer than items.slug allows parks the story for the
    desk to type a shorter one (SlugError), never a silently shortened folder."""
    base = folder_slug(item.reporter_slug) if item.reporter_slug else None
    # Review note (L7, left as is on purpose): this lets an email from an unknown sender whose subject looks like
    # a slug upload to FTP without a desk check. Whether to allow that is a product decision, not a bug fix.
    if base:
        if len(base) > SLUG_MAX:
            raise SlugError(f"The reporter's slug is {len(base)} characters; a slug may have at most {SLUG_MAX}, "
                            "and it is never cut. Type a shorter slug by hand.")
        return same_slug_ci(db, item, base)
    reporter = item.reporter
    if reporter is None:
        raise SlugError("Unknown sender: pick a reporter to build the slug.")
    subject = item.slug_subject or picked or _picked_subject(db, item, reporter, model=model) or item.headline or item.body
    slug = build_slug(item.received_at, item.city_code or reporter.city_code, subject, item.story_type or get_settings().default_story_type,
                      name_in_slug(db, reporter), get_settings().slug_subject_max_words)
    return same_slug_ci(db, item, slug)


def house_slug_key(db: Session, item: Item) -> None:
    """A cloud-portal story (app/services/portal_cloud.py) has no slug typed by the reporter: the portal shows them
    the house slug, and they upload their video to the FTP under it. So that slug is what the footage search looks
    for. Stories from the older portal API are left as they were."""
    if item.source != "portal" or not (item.conversation_key or "").startswith("portal:") or item.reporter_slug \
            or not item.slug:
        return
    districts = district_service.load(db)
    parsed = parse(item.slug, None, received=item.received_at.astimezone(IST).date(),
                   aliases=district_service.all_aliases(districts), hindi=district_service.hindi_names(districts))
    if parsed and parsed.slug_key != item.slug_key:
        item.slug_key, item.parsed = parsed.slug_key, parsed.stored()
        footage.start(item)
        if item.footage_status == "waiting":
            # the reporter only now sees the slug (a backlog after the office was off): the full wait from now
            item.footage_wait_until = max(item.received_at, datetime.now(timezone.utc)) + footage.wait_hours()


def save_path_note(db: Session, item: Item, slug: str) -> str | None:
    """The desk's note when files saved under this slug would pass FTP_PATH_MAX (ftp.path_too_long), measured where
    the upload will most likely put them. A story with no district yet whose district is picked at Approve
    (DISTRICT_AT_APPROVE) is measured with the longest district folder, the worst case."""
    district = item.district.ftp_folder if item.district is not None else None
    any_of = None
    if district is None and get_settings().district_at_approve:
        any_of = [d.ftp_folder for d in district_service.load(db) if d.ftp_folder]
    return ftp.path_too_long(ftp.likely_folder(district, slug, any_of))


def finalize(db: Session, item: Item) -> None:
    """Set the slug it came with and queue the FTP upload, or park the item for the desk. Either way the story is closed, so
    the duplicate check runs on it (app/services/duplicates.py)."""
    waiting = db.scalar(select(func.count()).select_from(Media).where(Media.item_id == item.id, Media.state.in_(WAITING_STATES)))
    if waiting:
        raise RetryLater(15, f"{waiting} file(s) still arriving")
    duplicates.queue(db, item)
    if get_settings().brain_embeddings_enabled:  # brain stage B (off in phase 1)
        enqueue(db, "brain_embed", {"item_id": str(item.id)}, dedupe_key=f"brain_embed:{item.id}")
    if not item.slug:
        try:
            item.slug, note = arrival_slug(db, item), None
        except SlugError as e:
            note = str(e)
        if not item.slug:  # no note = nothing wrong: the desk makes its slug in New story
            item.intake_state, item.intake_note = "needs_desk", note
            item_changed(db, item)
            log.info("item %s needs the desk: %s", item.id, note or "no slug yet", extra={"item_id": str(item.id)})
            return
    too_long = None if item.ftp_folder or item.review_state == "approved" else save_path_note(db, item, item.slug)
    if too_long:
        # Files saved under this slug would pass FTP_PATH_MAX: parked while the desk can still type a shorter slug
        # (once approved, a story's slug is frozen). No slug, so Approve waits for it; the upload checks again.
        item.slug, item.intake_state, item.intake_note = None, "needs_desk", too_long
        item_changed(db, item)
        log.info("item %s needs the desk: %s", item.id, too_long, extra={"item_id": str(item.id)})
        return
    house_slug_key(db, item)
    waits = get_settings().save_in_districts_only or (get_settings().ftp_upload_on == "approve" and not item.arrival_save)
    if waits and item.review_state != "approved":
        # The files stay here until the desk approves; approve() queues the upload (FTP_UPLOAD_ON=approve)
        item.intake_state, item.intake_note = "ready", None
        item_changed(db, item)
        return
    start_upload(db, item)


def moves_on_approve(item: Item) -> bool:
    """A portal v2 story saved on arrival moves to its district's real folder when it is approved (PORTAL_MOVE_ON_APPROVE)."""
    return bool(item.arrival_save and get_settings().portal_move_on_approve)


def start_move(db: Session, item: Item, *, delay: float = 0, since: str | None = None, quiet: bool = False) -> None:
    """Queue the move of an approved portal story's folder (app/tasks.py portal_move). The story waits out of the feed.
    since: when the move was first asked for (a move that is still not done an hour later gives up, visibly).
    quiet: a later check on a story already in the feed (its state is left alone)."""
    if not quiet:
        item.intake_state, item.intake_note = "uploading", None
    enqueue(db, "portal_move", {"item_id": str(item.id), "since": since or datetime.now(timezone.utc).isoformat(),
                                "quiet": quiet},
            dedupe_key=f"portal_move:{item.id}" + (f":later:{uuid.uuid4().hex[:8]}" if quiet else ""), delay=delay, max_attempts=8)
    if not quiet:
        item_changed(db, item)


def start_upload(db: Session, item: Item) -> None:
    """Queue the FTP upload of a story whose slug is built."""
    item.intake_state, item.intake_note = "uploading", None
    log.info("slug %s: files going to FTP", item.slug, extra={"slug": item.slug, "item_id": str(item.id)})
    enqueue(db, "ftp_upload", {"item_id": str(item.id)}, dedupe_key=f"ftp_upload:{item.id}")
    item_changed(db, item)
