"""Stage B duplicate suggestions (brain phase 1): other reporters' copies, updates and companion clips of the same
event. Suggestions only: nothing is merged or dropped; the desk confirms or dismisses each, and that is stored.

Runs beside the 2 Dec same-reporter rule (app/services/duplicates.py); both write duplicate_matches, each with its own
found_by, and the desk sees one suggestion per pair, the stronger kind. Off in phase 1 (BRAIN_DEDUP_ENABLED): written
and tested, not run on real stories.

Within DEDUP_WINDOW_HOURS (6) of the story:
  duplicate  same normalised slug, or identical text (no embedding needed, so it runs first, any district)
  update     same district, same event, cosine similarity >= DEDUP_THRESHOLD (0.86): the newer one updates the older
  companion  same district, same event, a different format (VOXPOP, OTO, AVB...)
  possible   same district, similarity >= DEDUP_THRESHOLD, no shared event
Never across districts. With no district, or a LOW / NONE district confidence, only the exact check runs.
Cosine similarity: how alike two bge-m3 embeddings (1,024 numbers each) are, 0 to 1; one theft by two reporters ~0.9.
"""
import logging
from datetime import timedelta

from sqlalchemy import delete, func, literal, or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import DuplicateMatch, Item
from app.services.duplicates import LOCK, keep_outcomes, saved_outcomes

log = logging.getLogger("brain.dedup")
KINDS = ("story", "press_release")
MIN_TEXT = 40  # characters: shorter texts ("pls check") are not compared as identical copies
CANDIDATE_LIMIT = 200


def _norm_text(col):
    """The same normalisation in SQL for both sides: lower case, runs of white space as one space, trimmed."""
    return func.md5(func.btrim(func.regexp_replace(func.lower(func.coalesce(col, "")), r"\s+", " ", "g")))


def _usable_district(item: Item) -> bool:
    return bool(item.district_code) and (item.district_confidence or "") not in ("LOW", "NONE")


def suggest(db: Session, item: Item) -> list[DuplicateMatch]:
    """Replace the item's stage-B suggestions. Returns the rows kept, strongest first."""
    s = get_settings()
    db.execute(LOCK)  # one check at a time with the 2 Dec rule: both delete pairs in both directions
    saved = saved_outcomes(db, item.id)
    db.execute(delete(DuplicateMatch).where(or_(DuplicateMatch.item_id == item.id, DuplicateMatch.other_id == item.id),
                                            DuplicateMatch.found_by == "stage_b")
               .execution_options(synchronize_session=False))
    for obj in [o for o in db.identity_map.values() if isinstance(o, DuplicateMatch) and o.found_by == "stage_b"]:
        db.expunge(obj)
    if item.kind not in KINDS or item.received_at is None:
        return []
    window = timedelta(hours=s.dedup_window_hours)
    near = (Item.id != item.id, Item.org_id == item.org_id, Item.kind.in_(KINDS), Item.merged_into.is_(None),
            Item.received_at.between(item.received_at - window, item.received_at + window))
    found: dict = {}

    # 1. exact copies: same slug or identical text, any district
    same = []
    if item.slug_key:
        same.append(Item.slug_key == item.slug_key)
    if len((item.body or "").strip()) >= MIN_TEXT:
        same.append(_norm_text(Item.body) == select(_norm_text(Item.body)).where(Item.id == item.id).scalar_subquery())
    if same:
        q = select(Item).where(*near, or_(*same)).order_by(Item.received_at.desc()).limit(CANDIDATE_LIMIT)
        for other in db.scalars(q):
            reason = "same slug" if item.slug_key and other.slug_key == item.slug_key else "identical text"
            found[other.id] = ("duplicate", 1.0, [reason])

    # 2. same district only, and only when the district is trusted
    if _usable_district(item):
        cols = [Item]
        order = [Item.received_at.desc()]
        if item.embedding is not None:
            cols.append((literal(1.0) - Item.embedding.cosine_distance(item.embedding)).label("sim"))
            order = [Item.embedding.cosine_distance(item.embedding).nulls_last(), *order]  # nearest first
        q = (select(*cols).where(*near, Item.district_code == item.district_code)
             .order_by(*order).limit(CANDIDATE_LIMIT))
        for rowp in db.execute(q):
            other = rowp[0]
            sim = float(rowp[1]) if len(rowp) > 1 and rowp[1] is not None else None
            if other.id in found:
                continue
            same_event = item.event_id is not None and other.event_id == item.event_id
            close = sim is not None and sim >= s.dedup_threshold
            if same_event and item.story_type and other.story_type and item.story_type != other.story_type:
                found[other.id] = ("companion", sim or 0.0, [f"same event, {other.story_type} and {item.story_type}"])
            elif same_event and close:
                newer = "this story is newer" if item.received_at > other.received_at else "the other story is newer"
                found[other.id] = ("update", sim, [f"same event, {round(sim * 100)}% alike", newer])
            elif close:
                found[other.id] = ("possible", sim, [f"{round(sim * 100)}% alike in meaning", "same district"])

    kept = [DuplicateMatch(item_id=item.id, other_id=oid, found_by="stage_b", kind=kind, score=round(score, 4),
                           level="likely" if kind in ("duplicate", "update") else "possible", reasons=reasons)
            for oid, (kind, score, reasons) in found.items()]
    keep_outcomes(kept, saved)
    db.add_all(kept)
    db.flush()
    if kept:
        log.info("item %s: %s stage-B suggestion(s)", item.id, len(kept), extra={"item_id": str(item.id)})
    return kept


def set_outcome(db: Session, item_id, other_id, outcome: str, user_id) -> int:
    """The desk's answer to a suggestion, on every row of the pair (both rules, both directions). Returns rows set."""
    from app.jobs import now
    from sqlalchemy import and_, update
    if outcome not in ("confirmed", "dismissed"):
        raise ValueError("outcome must be confirmed or dismissed")
    db.execute(LOCK)  # a re-check running now would otherwise copy the pair's old answer back (review R4)
    pair = or_(and_(DuplicateMatch.item_id == item_id, DuplicateMatch.other_id == other_id),
               and_(DuplicateMatch.item_id == other_id, DuplicateMatch.other_id == item_id))
    return db.execute(update(DuplicateMatch).where(pair).values(outcome=outcome, outcome_by=user_id, outcome_at=now())
                      .execution_options(synchronize_session=False)).rowcount
