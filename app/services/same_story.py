"""Same story? One reporter sends a story in pieces: photos on WhatsApp, the text by email (owner, 22 Dec 2026).

The desk is offered the pieces that look like one story and combines them itself (POST /desk/items/merge). Nothing is
ever combined here, and nothing is stored but the desk's "not the same story". Worked out when asked, by two rules, only
between stories of one sender that the merge would take (pending, nothing on the FTP or in the feed). One sender: the same
reporter, or, when neither story has a reporter, the same WhatsApp number or email address (most stories the desk combined
by hand came from numbers not in the reporter list):

  slug    the same slug on the same day. The day is the one written in the slug, else the day it came in (India time).
          same_text: the two texts are nearly the same, so combining them puts the text in twice; the desk is told.
  files   photos or videos with almost no text (under FILES_TEXT letters), and a story with text (TEXT_MIN or more)
          within NEAR of them. Two different slugs are two stories. only: the files have just one such story near them;
          otherwise the desk picks, nearest in time first. On the text story's side, files are shown when it is the
          nearest story to them.
"""
import re
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Audit, Item, Media, Story
from app.services import duplicates
from app.services.merge import _contact
from app.services.reporter_slug import slug_key
from app.services.slug import IST

NEAR = timedelta(hours=3)
FILES_TEXT = 60
TEXT_MIN = 200
SLUG_MIN = 8  # letters and digits left without the date: a shorter slug says too little
AROUND = timedelta(days=1, hours=12)  # how far apart two pieces can come in and still be of one day
TOP = 5
ANSWER = "item.not_same_story"  # audit row: the desk said two stories are different, or took that back


def _sender(row) -> tuple[str, str]:
    """Who sent it, as the merge compares it (merge._same_sender)."""
    if row.reporter_id:
        return "reporter", str(row.reporter_id)
    contact = _contact(row.sender_contact)
    return ("contact", contact) if contact else ("nobody", str(row.id))


def _slug_day(row) -> tuple[str, date]:
    """(the slug without its date, the story's day)."""
    came = row.received_at.astimezone(IST).date()
    key = slug_key(row.reporter_slug or row.slug)
    m = re.match(r"(\d\d)(\d\d)(20\d\d|\d\d)(?!\d)", key)
    if m:
        try:
            return key[m.end():], date(2000 + int(m[3][-2:]), int(m[2]), int(m[1]))
        except ValueError:
            pass
    return key, came


def _rows(db: Session, org_id: uuid.UUID, *where) -> list:
    """The stories a merge would take, without their text."""
    files = (select(func.count()).select_from(Media)
             .where(Media.item_id == Item.id, Media.state.not_in(("failed", "skipped")), Media.left_out_at.is_(None)).scalar_subquery())
    joined, copy = Item.__table__.alias("joined"), Item.__table__.alias("copy")
    return db.execute(select(
        Item.id, Item.version, Item.source, Item.kind, Item.reporter_id, Item.sender_contact, Item.received_at, Item.headline, Item.slug,
        Item.reporter_slug, func.length(func.btrim(Item.body)).label("letters"), files.label("files"),
        # a story others are merged into, or marked a duplicate of, cannot join an older one (merge refuses)
        or_(exists().where(joined.c.merged_into == Item.id),
            exists().where(copy.c.duplicate_of == Item.id)).label("holds_others"))
        .where(Item.org_id == org_id,
               # a portal story without a reporter came through the shared login: no telling who sent it
               or_(Item.reporter_id.is_not(None), and_(Item.source.in_(("whatsapp", "outlook")),
                                                       func.btrim(Item.sender_contact) != "")),
               Item.review_state == "pending",
               Item.merged_into.is_(None), Item.intake_state.not_in(("collecting", "uploading", "on_ftp")),
               ~exists().where(Media.item_id == Item.id, Media.state == "on_ftp"),
               ~exists().where(Story.item_id == Item.id), *where)).all()


def _answers(db: Session, ids: list[uuid.UUID], since: datetime) -> set[frozenset]:
    """The pairs the desk called different; the last answer on a pair counts."""
    said: dict[frozenset, bool] = {}
    for target, after in db.execute(
            select(Audit.target_id, Audit.after).where(
                Audit.target_type == "item", Audit.action == ANSWER, Audit.created_at >= since,
                Audit.target_id.in_([str(i) for i in ids])).order_by(Audit.id)):
        said[frozenset((target, after["other_id"]))] = after["different"]
    return {pair for pair, different in said.items() if different}


def _is_files(r) -> bool:
    return r.files > 0 and r.letters < FILES_TEXT and r.kind != "day_plan"


def _is_text(r) -> bool:
    return r.letters >= TEXT_MIN and r.kind in duplicates.KINDS


def suggest(db: Session, org_id: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, dict]:
    """For each story asked about: {"ask": "combine" | "pick" | None, "stories": [...]}, best first. combine: there is
    one clear answer; pick: several stories fit and the desk chooses."""
    out: dict[uuid.UUID, dict] = {i: {"ask": None, "stories": []} for i in ids}
    asked = _rows(db, org_id, Item.id.in_(ids)) if ids else []
    if not asked:
        return out
    first, last = min(r.received_at for r in asked), max(r.received_at for r in asked)
    # NEAR more: files on the edge still see every text story around them
    near_by = _rows(db, org_id, or_(
        Item.reporter_id.in_({r.reporter_id for r in asked if r.reporter_id}),
        and_(Item.reporter_id.is_(None),
             func.lower(Item.sender_contact).in_({r.sender_contact.lower() for r in asked if not r.reporter_id}))),
                    Item.received_at.between(first - AROUND - NEAR, last + AROUND + NEAR))
    different = _answers(db, [r.id for r in near_by], first - AROUND - NEAR)
    of: dict[tuple, list] = defaultdict(list)
    for r in near_by:
        of[_sender(r)].append(r)
    slugs = {r.id: _slug_day(r) for r in near_by}

    def named(r) -> bool:
        return len(slugs[r.id][0]) >= SLUG_MIN

    def possible(a, b) -> bool:
        newer = max(a, b, key=lambda r: (r.received_at, r.id))
        return a.id != b.id and not newer.holds_others and frozenset((str(a.id), str(b.id))) not in different

    def same_slug(a, b) -> bool:
        return named(a) and slugs[a.id] == slugs[b.id]

    def gap(a, b) -> timedelta:
        return abs(a.received_at - b.received_at)

    near: dict[uuid.UUID, list] = {}  # worked out once per files story: a busy sender has many of both

    def texts_near(f) -> list:
        if f.id not in near:
            near[f.id] = _texts_near(f)
        return near[f.id]

    def _texts_near(f) -> list:
        fits = [t for t in of[_sender(f)] if _is_text(t) and gap(f, t) <= NEAR and possible(f, t)
                and not (named(f) and named(t) and slugs[f.id][0] != slugs[t.id][0])]
        return sorted(fits, key=lambda t: (gap(f, t), t.id))

    found: dict[uuid.UUID, list[tuple]] = {}
    for r in asked:
        if r.id not in slugs:
            continue  # changed between the two reads: the next look has it
        pairs = {o.id: (o, "slug", True) for o in of[_sender(r)]
                 if gap(r, o) <= AROUND and possible(r, o) and same_slug(r, o)}
        if _is_files(r):
            fits = texts_near(r)
            for t in fits:
                pairs.setdefault(t.id, (t, "files", len(fits) == 1))
        elif _is_text(r):
            for f in of[_sender(r)]:
                if _is_files(f) and gap(r, f) <= NEAR and f.id not in pairs:
                    fits = texts_near(f)
                    if fits and fits[0].id == r.id:
                        pairs[f.id] = (f, "files", len(fits) == 1)
        found[r.id] = sorted(pairs.values(), key=lambda p: (p[1] != "slug", not p[2], gap(r, p[0]), p[0].id))[:TOP]

    copies = _same_text(db, {frozenset((i, o.id)) for i, pairs in found.items() for o, rule, _ in pairs
                             if rule == "slug"})
    rows = {r.id: r for r in asked}
    for i, pairs in found.items():
        out[i] = {"ask": ("combine" if any(only for _, _, only in pairs) else "pick") if pairs else None,
                  "stories": [_story_out(rows[i], o, rule, only, frozenset((i, o.id)) in copies)
                              for o, rule, only in pairs]}
    return out


def _same_text(db: Session, pairs: set[frozenset]) -> set[frozenset]:
    ids = {i for pair in pairs for i in pair}
    if not ids:
        return set()
    words = {i: duplicates.words(body) for i, body in db.execute(select(Item.id, Item.body).where(Item.id.in_(ids)))}
    copies = set()
    for pair in pairs:
        a, b = (words.get(i) for i in pair)
        total = sum((a or {}).values()) + sum((b or {}).values())
        if a and b and 2 * sum((a & b).values()) / total >= get_settings().duplicate_possible:
            copies.add(pair)
    return copies


def _story_out(mine, other, rule: str, only: bool, same_text: bool) -> dict:
    return {"id": str(other.id), "version": other.version, "rule": rule, "only": only, "same_text": same_text,
            "source": other.source, "headline": other.headline, "slug": other.slug or other.reporter_slug,
            "files": other.files, "has_text": other.letters >= FILES_TEXT, "received_at": other.received_at.isoformat(),
            "minutes_apart": round(abs(mine.received_at - other.received_at).total_seconds() / 60)}
