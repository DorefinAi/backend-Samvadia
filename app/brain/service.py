"""The brain's entry point: suggest(db, item, desk="assignment"). The worker calls it; nothing on the desk waits for it.

Builds the prompt from the story and its rule tags, offers the same district's recent events (EVENT_CANDIDATE_WINDOW_
HOURS, at most 5), calls the model, checks the answer and saves the run to ai_runs: failed runs too, with their
errors. It never sets reporter or district, never changes the story's tags (showing suggestions is stage D, behind
BRAIN_ASSIST_ENABLED), and never raises for a model problem.
"""
import logging
import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.brain import DESKS, NotEnabled, config, llm_client, prompt, retrieval, serving
from app.config import get_settings
from app.models import AiRun, Item, StoryEvent
from app.services.slug import IST

log = logging.getLogger("brain")


def story_facts(item: Item) -> dict:
    """What the prompt shows about a story: the rule tags and the desk's facts, not the model's."""
    district = item.district
    return {
        "received_ist": item.received_at.astimezone(IST).strftime("%Y-%m-%d %H:%M") if item.received_at else "",
        "source": item.source,
        "reporter_name": item.reporter.name if item.reporter else item.sender_name,
        "district_name": district.name if district else None,
        "sub_location": item.sub_location,
        "district_confidence": item.district_confidence,
        "story_format": item.story_type,
        "priority_hint": "BREAKING" if item.priority == "breaking" else "NONE",
        "footage": item.footage_status,
        "subject": item.headline or "",
        "slug_typed": item.reporter_slug,
        "body": item.body or "",
    }


def candidates(db: Session, item: Item) -> list[dict]:
    """Up to 5 events of the story's district last seen within EVENT_CANDIDATE_WINDOW_HOURS, newest first."""
    if not item.district_code or item.received_at is None:
        return []
    since = item.received_at - timedelta(hours=get_settings().event_candidate_window_hours)
    rows = db.scalars(select(StoryEvent).where(StoryEvent.org_id == item.org_id,
                                               StoryEvent.district_code == item.district_code,
                                               StoryEvent.last_seen >= since)
                      .order_by(StoryEvent.last_seen.desc()).limit(prompt.MAX_CANDIDATE_EVENTS)).all()
    return [{"id": str(e.id), "name": e.name, "last_seen": e.last_seen.astimezone(IST).strftime("%Y-%m-%d")}
            for e in rows]


def suggest(db: Session, item: Item, desk: str = "assignment") -> AiRun:
    """One brain run for the story, saved (and returned) whatever happens. Raises NotEnabled for a desk other than
    "assignment" (the editorial desk prompt is not built)."""
    if desk not in DESKS:
        raise NotEnabled(f"the {desk} desk brain is not enabled")
    cfg = config.load()
    rejects = config.reject_codes(db)
    facts = story_facts(item)
    cands = candidates(db, item)
    messages = prompt.build_messages(cfg, rejects, facts, cands, retrieval.past_examples(db, item))
    model = serving.active_model()
    result = llm_client.call(messages, prompt.output_schema(cfg, list(rejects)), model.lora)
    errors = list(result.errors)
    if result.parsed is not None and not errors:
        errors = prompt.validate_output(
            result.parsed, story_text=f"{facts['subject']}\n{facts['body'][:prompt.BODY_MAX_CHARS]}",
            candidate_ids={c["id"] for c in cands}, beats=cfg.beats, reject_codes=set(rejects))
    run = AiRun(id=uuid.uuid4(), org_id=item.org_id, item_id=item.id, desk=desk,
                prompt_version=prompt.PROMPT_VERSION, model_version=model.model_version,
                adapter_version=model.adapter_version, prompt_messages=messages, raw_output=result.raw or None,
                parsed_output=result.parsed, errors=errors, latency_ms=result.latency_ms)
    db.add(run)
    db.flush()
    if errors:
        log.warning("brain run for item %s: %s", item.id, "; ".join(errors)[:300], extra={"item_id": str(item.id)})
    return run


def usable(run: AiRun) -> dict | None:
    """The run's answer when it passed every check, else None (the desk works the story by hand)."""
    return run.parsed_output if not run.errors else None
