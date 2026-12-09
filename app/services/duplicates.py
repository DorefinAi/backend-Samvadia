"""Duplicate check: did this reporter already send this story? Owner, 2 Dec 2026: slug plus text, matched word by word,
and only between stories of the same reporter. No AI. The desk decides; nothing is ever rejected here.

When a story closes (intake.finalize) and when the desk edits its headline or text, the duplicate_check job compares
it with the same reporter's other stories received within DUPLICATE_WINDOW_HOURS either side of it, and keeps the
pairs that match DUPLICATE_POSSIBLE or more in duplicate_matches, replacing its earlier ones.

Same reporter: the same reporters row when both stories have one; otherwise the same sender (WhatsApp number or email
address), so a number not yet in the reporter list is still compared with itself. Other reporters' stories on the same
event are not duplicates under this rule.

Match, 0..1: the share of words the two stories have in common (2 x common / (words in A + words in B)), over the
slug line, headline and text together. Two rules on top (review, 2 Dec 2026):
  same slug   counts as "possible" at least, and as "likely" only when the text is a near copy too: a reporter
              reuses a slug for a follow-up or for more files, which the desk should see but not read as a copy
  short text  when either story has fewer than SHORT_WORDS words, only a near copy ("likely") counts: two short
              messages share words easily
Words are made spelling-proof first: Hindi written in Latin letters (transliterated, so जयपुर and Jaipur meet), lower
case, numbers and common filler words (के, में, और, the...) dropped, and vowels dropped inside words, so a matra slip
(पहुंची / पहुची, bahishkar / bahiskaar) is still the same word. A story with fewer than MIN_WORDS words after this
(a photo with "pls check") is compared by its slug only.

The job runs on the "checks" queue in a loop of its own, one check at a time (an advisory lock), and checks again
when the story's text or reporter changed while it ran.

Levels: likely from DUPLICATE_LIKELY (0.95: the same story sent again, a word or two changed), possible from
DUPLICATE_POSSIBLE (0.85: mostly the same, some lines added or cut). Both live in config.
"""
import logging
import re
import unicodedata
import uuid
from collections import Counter
from datetime import timedelta

from sqlalchemy import delete, or_, select, text
from sqlalchemy.orm import Session, load_only

from app.config import get_settings
from app.events import emit
from app.models import DuplicateMatch, Item
from app.services.reporter_slug import _translit_runs

log = logging.getLogger("duplicates")

KINDS = ("story", "press_release")
MIN_WORDS = 8  # words left after cleaning; fewer says too little to call a copy
SHORT_WORDS = 15  # below this (either story), only a near copy counts; a news story is longer
TEXT_CHARS = 5000
CANDIDATE_LIMIT = 200
RECHECKS = 3  # at most this many runs when the story keeps changing during a check
TOP = 3  # matches shown on a story

_STOP = frozenset("""
ke ki ka ko ne se me mein main par pr aur or bhi hai hain tha thi the ho hua hui hue gaya gayi gaye kar karne kiya
ki ek is us ye yeh vah wo jo to na nahi hi tak liye lie sath saath bad baad dwara the a an the of in on at to for
and or is are was were be by with from this that it as news khabar report reporter
""".split())
_WORD = re.compile(r"[a-z0-9]+")
_VOWELS = re.compile(r"(?<=.)[aeiou]+")


def words(text: str | None) -> Counter:
    """The spelling-proof words of a text, counted: 'जयपुर में बस हादसा' -> {jypr: 1, bs: 1, hds: 1}."""
    # NFC, and no zero-width joiners: some phones put them inside Hindi words, which would make a resent story
    # look like other words (review, 2 Dec 2026)
    clean = unicodedata.normalize("NFC", (text or "")[:TEXT_CHARS]).replace("\u200c", "").replace("\u200d", "")
    found = _WORD.findall(_translit_runs(clean).lower())
    return Counter(_VOWELS.sub("", w) for w in found if w not in _STOP and not w.isdigit())


def _story_text(item: Item) -> str:
    """Slug line, headline and text, each once (a WhatsApp headline is the text's first line, often the slug)."""
    body = item.body or ""
    parts = [p for p in (item.reporter_slug, item.headline) if p and p not in body]
    return "\n".join([*parts, body])


def _match(wa: Counter, wb: Counter) -> tuple[float, bool] | None:
    """(share of words in common, whether either story is short); None when either has fewer than MIN_WORDS."""
    na, nb = sum(wa.values()), sum(wb.values())
    if na < MIN_WORDS or nb < MIN_WORDS:
        return None
    return 2 * sum((wa & wb).values()) / (na + nb), min(na, nb) < SHORT_WORDS


def word_match(a: str | None, b: str | None) -> float | None:
    """Share of words in common, 0..1; None when either has fewer than MIN_WORDS words."""
    found = _match(words(a), words(b))
    return found[0] if found else None


def score(a: Item, b: Item, mine: Counter | None = None) -> tuple[float, list[str]]:
    """How much of the two stories is the same, 0..1, and why (short reasons the desk can show). mine: a's words,
    worked out once by check() instead of once per candidate."""
    s = get_settings()
    same_slug = bool(a.slug_key) and a.slug_key == b.slug_key
    reasons = ["same slug"] if same_slug else []
    found = _match(mine if mine is not None else words(_story_text(a)), words(_story_text(b)))
    if found is None:  # too little text to compare: the slug alone says "have a look"
        return (s.duplicate_possible, reasons) if same_slug else (0.0, [])
    value, short = found
    reasons.append(f"{round(value * 100)}% of words match")
    if same_slug:
        return round(max(value, s.duplicate_possible), 4), reasons  # "likely" only when the text is a copy too
    if short and value < s.duplicate_likely:
        return 0.0, []  # short messages share words easily: only a near copy counts
    return round(value, 4), reasons


def level_of(value: float) -> str | None:
    s = get_settings()
    if value >= s.duplicate_likely:
        return "likely"
    if value >= s.duplicate_possible:
        return "possible"
    return None


def same_reporter(item: Item):
    """The query condition for the item's reporter's stories; None when the item has no reporter and no sender."""
    conditions = []
    if item.reporter_id:
        conditions.append(Item.reporter_id == item.reporter_id)
    if item.sender_contact:
        conditions.append(Item.sender_contact == item.sender_contact)
    return or_(*conditions) if conditions else None


LOCK = text("SELECT pg_advisory_xact_lock(hashtext('duplicate_check'))")  # shared by stage B (app/brain/dedup.py)
# Lock order: a caller may hold an items row lock, then take LOCK; under LOCK only duplicate_matches (and audit / events
# rows) are written, never items, or a check holding an item lock and the desk could deadlock.


def saved_outcomes(db: Session, item_id) -> dict:
    """The desk's answers (confirmed / dismissed) on the item's pairs, by pair, from either rule. Read before a check
    replaces its rows, so an answer survives the re-check that every text edit triggers."""
    rows = db.execute(select(DuplicateMatch.item_id, DuplicateMatch.other_id, DuplicateMatch.outcome,
                             DuplicateMatch.outcome_by, DuplicateMatch.outcome_at)
                      .where(or_(DuplicateMatch.item_id == item_id, DuplicateMatch.other_id == item_id),
                             DuplicateMatch.outcome.is_not(None))).all()
    return {frozenset((r.item_id, r.other_id)): (r.outcome, r.outcome_by, r.outcome_at) for r in rows}


def keep_outcomes(rows: list[DuplicateMatch], saved: dict) -> None:
    for m in rows:
        answer = saved.get(frozenset((m.item_id, m.other_id)))
        if answer:
            m.outcome, m.outcome_by, m.outcome_at = answer


def check(db: Session, item: Item) -> list[DuplicateMatch]:
    """Compare the item with its reporter's stories in the window and replace its rows (a pair is stored once, under
    the story checked last). Returns the rows kept, best first."""
    window = timedelta(hours=get_settings().duplicate_window_hours)
    # One check at a time across workers: two checks deleting each other's pairs could otherwise deadlock
    db.execute(LOCK)
    saved = saved_outcomes(db, item.id)
    db.execute(delete(DuplicateMatch).where(or_(DuplicateMatch.item_id == item.id, DuplicateMatch.other_id == item.id),
                                            DuplicateMatch.found_by == "reporter")  # stage B keeps its own rows
               .execution_options(synchronize_session=False))
    for obj in [o for o in db.identity_map.values() if isinstance(o, DuplicateMatch)]:
        db.expunge(obj)  # deleted above; a stale copy must not clash with the rows added below
    who = same_reporter(item)
    if item.kind not in KINDS or item.received_at is None or who is None:
        return []
    others = db.scalars(
        select(Item).options(load_only(Item.id, Item.slug_key, Item.reporter_slug, Item.headline, Item.body,
                                       Item.reporter_id))
        .where(Item.id != item.id, Item.org_id == item.org_id, Item.kind.in_(KINDS), who,
               Item.merged_into.is_(None),  # a story merged into another is part of it, not a copy of it
               Item.received_at.between(item.received_at - window, item.received_at + window))
        .order_by(Item.received_at.desc()).limit(CANDIDATE_LIMIT)).all()
    mine = words(_story_text(item))
    kept = []
    for other in others:
        # a reporter row on both and they differ: two reporters who share a phone or an address are not one
        if item.reporter_id and other.reporter_id and item.reporter_id != other.reporter_id:
            continue
        value, reasons = score(item, other, mine)
        level = level_of(value)
        if level:
            kept.append(DuplicateMatch(item_id=item.id, other_id=other.id, score=value, level=level,
                                       kind="duplicate" if level == "likely" else "possible", found_by="reporter",
                                       reasons=["same reporter", *reasons]))
    keep_outcomes(kept, saved)
    db.add_all(kept)
    db.flush()
    kept.sort(key=lambda m: -m.score)
    if kept:
        log.info("item %s: %s possible duplicate(s) from the same reporter, best %.2f", item.id, len(kept),
                 kept[0].score, extra={"item_id": str(item.id), "slug": item.slug})
    return kept


def matches_for(db: Session, item_ids: list[uuid.UUID], top: int = TOP) -> dict[uuid.UUID, list[dict]]:
    """Each item's best matches, either side of the pair, best first: one query for a page of items. Both rules can
    flag the same pair; it is shown once, with the stronger kind (duplicate > update > companion > possible)."""
    if not item_ids:
        return {}
    rows = db.execute(select(DuplicateMatch).where(or_(DuplicateMatch.item_id.in_(item_ids),
                                                       DuplicateMatch.other_id.in_(item_ids)))).scalars().all()
    pairs: dict[uuid.UUID, dict[uuid.UUID, DuplicateMatch]] = {}
    wanted = set(item_ids)
    for r in rows:
        for mine, theirs in ((r.item_id, r.other_id), (r.other_id, r.item_id)):
            if mine in wanted:
                seen = pairs.setdefault(mine, {})
                if theirs not in seen or _strength(seen[theirs]) < _strength(r):
                    seen[theirs] = r
    other_ids = {o for d in pairs.values() for o in d}
    # stories merged into another are left out: they are part of it now (app/services/merge.py)
    others = {i.id: i for i in db.scalars(select(Item).where(Item.id.in_(other_ids), Item.merged_into.is_(None)))} \
        if other_ids else {}
    out: dict[uuid.UUID, list[dict]] = {}
    for mine, d in pairs.items():
        best = sorted(d.items(), key=lambda kv: _strength(kv[1]), reverse=True)[:top]
        out[mine] = [_match_out(others.get(theirs), theirs, m) for theirs, m in best if theirs in others]
    return out


KIND_RANK = {"duplicate": 4, "update": 3, "companion": 2, "possible": 1}


def _strength(m: DuplicateMatch) -> tuple:
    return KIND_RANK.get(m.kind or "possible", 0), m.score


def _match_out(other: Item, other_id: uuid.UUID, m: DuplicateMatch) -> dict:
    return {"item_id": str(other_id), "score": round(m.score, 2), "level": m.level, "kind": m.kind,
            "found_by": m.found_by, "outcome": m.outcome, "reasons": list(m.reasons or []),
            "headline": other.headline, "slug": other.slug or other.reporter_slug,
            "sender_name": other.sender_name, "review_state": other.review_state,
            "received_at": other.received_at.isoformat() if other.received_at else None}


def run(db: Session, item_id: str) -> None:
    """The duplicate_check job."""
    item = db.get(Item, uuid.UUID(str(item_id)))
    if item is None:
        return
    kept: list[DuplicateMatch] = []
    for _ in range(RECHECKS):
        seen = _fingerprint(item)
        kept = check(db, item)
        db.commit()  # an edit made while this ran is visible after this
        db.refresh(item)
        if _fingerprint(item) == seen:
            break
    emit(db, "desk", "item.duplicates", {"item_id": str(item.id), "count": len(kept),
                                         "best": round(kept[0].score, 2) if kept else None})


def _fingerprint(item: Item) -> tuple:
    """What the check reads: when this changes during a check (the desk edits, or picks the reporter), it runs again.
    A second job for the same story is skipped while one runs (the queue's dedupe key), so the job checks itself."""
    return (item.headline, item.body, item.reporter_id, item.sender_contact, item.slug_key, item.kind)


def queue(db: Session, item: Item, delay: float = 0) -> None:
    from app.jobs import enqueue

    enqueue(db, "duplicate_check", {"item_id": str(item.id)}, delay=delay, dedupe_key=f"duplicate_check:{item.id}")
