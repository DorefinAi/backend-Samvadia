"""The 7 story tags on the desk (brain phase 1, stage A2): reporter, district, beat, event, entities, urgency,
sensitivity. Each carries its source: rule (set by code), ai (the model set it and the desk did not touch it) or human
(the desk changed it, or explicitly confirmed it). The label saved with a decision is built here.

Editing goes through the existing PATCH /desk/items/{id} (version check, 409 on a stale version); a quick "tags are
right" works on approve and on reject (confirm_tags), so rejected stories give usable labels too. There is no second
decision path.
"""
import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.brain import config
from app.brain.config import SENSITIVITY, URGENCY
from app.config import get_settings
from app.models import AiRun, Item, Location, StoryEvent
from app.jobs import now

TAGS = ("reporter", "district", "beat", "event", "entities", "urgency", "sensitivity")
MAX_ENTITIES = 3


def _default_source(item: Item, tag: str) -> str | None:
    if tag == "reporter":
        return "rule" if item.reporter_id else None
    if tag == "district":
        return "rule" if item.district_code else None
    return None


def source(item: Item, tag: str) -> str | None:
    return (item.tag_sources or {}).get(tag) or _default_source(item, tag)


def tags_out(item: Item) -> dict:
    """What the desk shows: every tag's value and source, plus the district's confidence and town."""
    ev = item.story_event
    return {
        "reporter": {"id": str(item.reporter_id) if item.reporter_id else None, "source": source(item, "reporter")},
        "district": {"code": item.district_code, "confidence": item.district_confidence,
                     "sub_location": item.sub_location, "source": source(item, "district")},
        "beat": {"value": item.beat, "source": source(item, "beat")},
        "event": {"id": str(item.event_id) if item.event_id else None, "name": ev.name if ev else None,
                  "source": source(item, "event")},
        "entities": {"value": list(item.entities or []), "source": source(item, "entities")},
        "urgency": {"value": item.urgency, "source": source(item, "urgency")},
        "sensitivity": {"value": item.sensitivity, "source": source(item, "sensitivity")},
        "complete": complete(item),
    }


def _mark(item: Item, *tags: str, **extra) -> None:
    sources = dict(item.tag_sources or {})
    sources.update({t: "human" for t in tags})
    sources.update(extra)
    item.tag_sources = sources  # a new dict, so the JSON column is seen as changed


def apply(db: Session, item: Item, values: dict, confirm: list[str] | None = None) -> list[str]:
    """Set tag values the desk sent (beat, event_id, event_name, entities, urgency, sensitivity, district_code) and
    the tags it confirmed unchanged. Every one becomes source human. Returns the tags touched. 422 on a bad value."""
    touched: list[str] = []
    name = (values.get("event_name") or "").strip() if "event_name" in values else None
    if name is not None and not name:
        raise HTTPException(422, "event_name cannot be blank; send event_id null to clear the event.")
    if name and "event_id" in values:
        raise HTTPException(422, "Send event_name (a new event) or event_id (an existing one), not both.")
    if "beat" in values:
        beat = values["beat"]
        if beat is not None and beat not in config.load().beats:
            raise HTTPException(422, f"beat must be one of {', '.join(config.load().beats)} (or null).")
        item.beat = beat
        touched.append("beat")
    for tag, allowed in (("urgency", URGENCY), ("sensitivity", SENSITIVITY)):
        if tag in values:
            if values[tag] is not None and values[tag] not in allowed:
                raise HTTPException(422, f"{tag} must be one of {', '.join(allowed)}.")
            setattr(item, tag, values[tag])
            touched.append(tag)
    if "entities" in values:
        ents = [e.strip() for e in (values["entities"] or []) if e and e.strip()]
        if len(ents) > MAX_ENTITIES:
            raise HTTPException(422, f"At most {MAX_ENTITIES} entities.")
        item.entities = ents
        touched.append("entities")
    if "district_code" in values:
        code = (values["district_code"] or "").upper() or None
        if code and not db.scalar(select(Location.code).where(Location.code == code, Location.active)):
            raise HTTPException(422, f"Unknown district {code}.")
        if code != item.district_code:
            item.district_code = code
            item.district = db.get(Location, code) if code else None
            _restart_footage(item)
        touched.append("district")
    created = False
    if name:
        ev = StoryEvent(id=uuid.uuid4(), org_id=item.org_id, name=name[:160], beat=item.beat,
                        district_code=item.district_code)
        db.add(ev)
        db.flush()
        item.event_id, created = ev.id, True
        touched.append("event")
    elif "event_id" in values:
        eid = values["event_id"]
        if eid is not None:
            ev = db.get(StoryEvent, eid)
            if ev is None or ev.org_id != item.org_id:
                raise HTTPException(422, "Unknown event.")
            ev.last_seen = now()
        item.event_id = eid
        touched.append("event")
    for tag in confirm or []:
        if tag not in TAGS:
            raise HTTPException(422, f"Unknown tag {tag!r}; the tags are {', '.join(TAGS)}.")
        touched.append(tag)
    if touched:
        # event_new changes only when an event was sent in this request; confirming keeps what it was
        sent_event = created or "event_id" in values
        _mark(item, *touched, **({"event_new": created} if sent_event else {}))
    if "event" in touched:
        db.flush()
        db.refresh(item, ["story_event"])  # the name the desk sees in the answer
    return touched


def _restart_footage(item: Item) -> None:
    """The desk moved the story to another district: the footage search starts again there (a folder the desk picked
    by hand stays)."""
    from app.services import footage
    if item.footage_status == "manual":
        return
    item.footage_status, item.footage_path, item.footage_files, item.footage_bytes = "not_checked", None, [], 0
    item.footage_wait_until = None
    footage.start(item)


def confirm_all(item: Item) -> None:
    """The desk's quick "tags are right" (on approve or reject): every tag becomes human, unchanged."""
    _mark(item, *TAGS)


def complete(item: Item) -> bool:
    """Every tag shown and confirmed or edited by the desk."""
    return all(source(item, t) == "human" for t in TAGS)


def final(item: Item) -> dict:
    """The tags as the desk left them: saved on the decision (the training label)."""
    sources = item.tag_sources or {}
    return {
        "reporter_id": str(item.reporter_id) if item.reporter_id else None,
        "district": item.district_code, "beat": item.beat,
        "event": {"id": str(item.event_id) if item.event_id else None,
                  "name": item.story_event.name if item.story_event else None,
                  "is_new": bool(sources.get("event_new")) and item.event_id is not None},
        "entities": list(item.entities or []), "urgency": item.urgency, "sensitivity": item.sensitivity,
        "sources": {t: source(item, t) for t in TAGS},
    }


def decision_fields(db: Session, item: Item) -> dict:
    """final_tags, ai_run_id, tags_shown and tags_complete for the decision being saved. tags_shown: the AI's tags
    were on screen, i.e. assist is on, the story is not blind and it has an AI run (always False in phase 1)."""
    run_id = db.scalar(select(AiRun.id).where(AiRun.item_id == item.id).order_by(AiRun.created_at.desc()).limit(1))
    shown = bool(get_settings().brain_assist_enabled and run_id is not None and not item.blind)
    return {"final_tags": final(item), "ai_run_id": run_id, "tags_shown": shown, "tags_complete": complete(item)}
