"""Training leg, step 1: desk decisions -> chat-format JSONL (train / val).

Each example is the exact prompt the model saw (ai_runs.prompt_messages) plus the desk's final answer as the reply.
Ported from vartmaan_brain_v2/training/build_dataset.py, changed to this backend:
- reads our decisions joined to ai_runs (decisions.ai_run_id), the org as a uuid
- only decisions with tags_complete (every tag shown and confirmed or edited) and the current PROMPT_VERSION
- blind stories are left out: tags_shown false means the AI's tags were not on screen, so nothing was confirmed
- time split, never random: the last --val-days are validation, so one ongoing event cannot leak into both halves
- overrides (the desk's answer differs from the model's) count --override-weight times in train

Exit codes: 0 built, 3 not enough data (keep collecting, do not train), 1 a real error.

  DATABASE_URL=postgresql://... python -m app.brain.training.build_dataset --db --org <uuid> --out data/desk-v20261207
  (the database URL is read from the environment, never the command line, where the process list would show the
  password)
  python -m app.brain.training.build_dataset --jsonl decisions.jsonl --out data/test     (offline / tests)
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.brain.prompt import (FIELDS, PROMPT_VERSION, REPORTER_LINE, SLUG_LINE, STORY_END, STORY_START, target_json,
                              validate_output)

EXIT_BUILT, EXIT_ERROR, EXIT_NOT_ENOUGH = 0, 1, 3
ACTION_OF = {"approve": "APPROVE", "reject": "REJECT", "hold": "HOLD"}
NOT_STORY_TEXT = (REPORTER_LINE, SLUG_LINE)  # lines inside the fence that are not the story

SQL = """
SELECT d.id::text AS decision_id, d.created_at AS decided_at, d.action, d.reject_reason, d.final_tags,
       d.slug_final, d.headline_final, d.tags_shown, d.tags_complete,
       r.prompt_version, r.prompt_messages, r.parsed_output
FROM decisions d
JOIN ai_runs r ON r.id = d.ai_run_id
WHERE d.org_id = CAST(:org AS uuid)
  AND d.tags_complete AND d.tags_shown
  AND r.prompt_version = :pv
  AND d.created_at >= now() - make_interval(days => :days)
ORDER BY d.created_at
"""


def _query(database_url: str, sql: str, params: dict | None = None) -> list[dict]:
    """One query on its own engine, closed afterwards (the script runs once a week; no pool is left open)."""
    from sqlalchemy import create_engine, text
    url = database_url.replace("postgresql://", "postgresql+psycopg://", 1) if database_url.startswith(
        "postgresql://") else database_url
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(text(sql), params or {})]
    finally:
        engine.dispose()


def load_db(database_url: str, org: str, days: int) -> list[dict]:
    return _query(database_url, SQL, {"org": org, "pv": PROMPT_VERSION, "days": days})


def load_jsonl(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _ts(v) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


def _json(v):
    return json.loads(v) if isinstance(v, str) else v


def story_text_of(messages: list[dict]) -> str:
    """The fenced story in the user message (what entities must be copied from): subject and text only. The
    reporter's name and typed slug sit inside the fence too (prompt v2) but are not story text, so an entity copied
    from them is not accepted (review R7)."""
    user = messages[-1]["content"]
    start, end = user.find(STORY_START), user.rfind(STORY_END)
    fenced = user[start + len(STORY_START):end] if 0 <= start < end else user
    return "\n".join(line for line in fenced.splitlines() if not line.startswith(NOT_STORY_TEXT))


def desk_answer(row: dict) -> tuple[dict, dict] | None:
    """(the desk's final answer in the model's fields, the gold event {id, is_new}); None for a decision that is not a
    labelled triage call (reopen, a hold without tags...)."""
    action = ACTION_OF.get(str(row.get("action") or "").lower())
    tags = _json(row.get("final_tags")) or {}
    if action is None or not tags:
        return None
    ev = tags.get("event") or {}
    is_new = bool(ev.get("is_new"))
    answer = {
        "action": action,
        "reject_reason": row.get("reject_reason") if action == "REJECT" else None,
        "beat": tags.get("beat"),
        "event": {"id": None if is_new else ev.get("id"), "new_name": ev.get("name") if is_new else None},
        "entities": list(tags.get("entities") or [])[:3],
        "urgency": tags.get("urgency"),
        "sensitivity": tags.get("sensitivity"),
        "slug": row.get("slug_final") or tags.get("slug") or "",
        "headline": row.get("headline_final") or tags.get("headline") or "",
    }
    return answer, {"id": ev.get("id"), "is_new": is_new}


def to_example(row: dict, beats, reject_codes) -> dict | None:
    msgs = _json(row["prompt_messages"])
    if not (len(msgs) == 2 and msgs[0]["role"] == "system" and msgs[1]["role"] == "user"):
        return None
    got = desk_answer(row)
    if got is None:
        return None
    answer, gold_event = got
    cand_ids = {answer["event"]["id"]} if answer["event"]["id"] else set()
    if validate_output(answer, story_text=story_text_of(msgs), candidate_ids=cand_ids, beats=beats,
                       reject_codes=reject_codes):
        return None  # an incomplete or invalid label: skip rather than teach noise
    model = _json(row.get("parsed_output")) or {}
    override = any(model.get(k) != answer.get(k) for k in FIELDS)
    return {"messages": msgs + [{"role": "assistant", "content": target_json(answer)}],
            "meta": {"decision_id": row["decision_id"], "decided_at": _ts(row["decided_at"]).isoformat(),
                     "is_override": override, "action": answer["action"], "beat": answer["beat"],
                     "gold_event": gold_event}}


def build(rows: list[dict], *, out: Path, beats, reject_codes, val_days: int = 7, max_train: int = 6000,
          override_weight: int = 2, min_train: int = 1500, seed: int = 3407) -> tuple[int, dict]:
    """(exit code, stats). Writes train.jsonl, val.jsonl and stats.json when it builds."""
    rows = [r for r in rows if r.get("prompt_version") == PROMPT_VERSION and r.get("tags_complete")
            and r.get("tags_shown")]  # the same filter the SQL applies (for JSONL input)
    exs = [e for e in (to_example(r, beats, reject_codes) for r in rows) if e is not None]
    stats = {"prompt_version": PROMPT_VERSION, "rows_read": len(rows), "usable": len(exs),
             "skipped": len(rows) - len(exs)}
    if not exs:
        return EXIT_NOT_ENOUGH, {**stats, "reason": "no usable decisions"}
    exs.sort(key=lambda e: _ts(e["meta"]["decided_at"]))  # by time, not text: offsets may differ
    cutoff = _ts(exs[-1]["meta"]["decided_at"]) - timedelta(days=val_days)
    train = [e for e in exs if _ts(e["meta"]["decided_at"]) < cutoff][-max_train:]
    val = [e for e in exs if _ts(e["meta"]["decided_at"]) >= cutoff]
    stats.update(train_unique=len(train), val=len(val), val_from=cutoff.isoformat())
    if len(train) < min_train:
        return EXIT_NOT_ENOUGH, {**stats, "reason": f"only {len(train)} training examples (< {min_train})"}
    weighted = [e for e in train for _ in range(override_weight if e["meta"]["is_override"] else 1)]
    random.Random(seed).shuffle(weighted)
    out.mkdir(parents=True, exist_ok=True)
    for name, data in (("train", weighted), ("val", val)):
        with open(out / f"{name}.jsonl", "w", encoding="utf-8") as f:
            f.writelines(json.dumps(e, ensure_ascii=False) + "\n" for e in data)
    stats.update(built_at=datetime.now(timezone.utc).isoformat(), train_weighted=len(weighted),
                 overrides_in_train=sum(e["meta"]["is_override"] for e in train),
                 train_action_mix=dict(Counter(e["meta"]["action"] for e in train)),
                 train_beat_mix=dict(Counter(str(e["meta"]["beat"]) for e in train)))
    (out / "stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    return EXIT_BUILT, stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--db", action="store_true", help="read the decisions from DATABASE_URL (environment)")
    src.add_argument("--jsonl")
    ap.add_argument("--org", help="the org id (uuid); default ORG_ID")
    ap.add_argument("--out", required=True)
    ap.add_argument("--window-days", type=int, default=90)
    ap.add_argument("--val-days", type=int, default=7)
    ap.add_argument("--max-train", type=int, default=6000)
    ap.add_argument("--override-weight", type=int, default=2)
    ap.add_argument("--min-train", type=int, default=1500)
    ap.add_argument("--beats-file", help="brain_config.json (default: the backend's)")
    ap.add_argument("--reject-codes", help="comma list; default: the reject_reasons table (or the seeded codes)")
    a = ap.parse_args(argv)
    try:
        from app.brain import config
        from app.config import get_settings
        if a.beats_file:
            beats = tuple(json.loads(Path(a.beats_file).read_text(encoding="utf-8"))["beats"])
        else:
            beats = config.load().beats
        org = a.org or str(get_settings().org_id)
        database_url = os.environ.get("DATABASE_URL", "") if a.db else ""
        if a.db and not database_url:
            raise RuntimeError("--db needs DATABASE_URL in the environment")
        rows = load_db(database_url, org, a.window_days) if a.db else load_jsonl(a.jsonl)
        if a.reject_codes:
            rejects = {c.strip() for c in a.reject_codes.split(",") if c.strip()}
        elif a.db:
            rejects = {r["code"] for r in _query(database_url, "SELECT code FROM reject_reasons WHERE active")}
        else:
            rejects = {r.get("reject_reason") for r in rows if r.get("reject_reason")}
        code, stats = build(rows, out=Path(a.out), beats=beats, reject_codes=rejects, val_days=a.val_days,
                            max_train=a.max_train, override_weight=a.override_weight, min_train=a.min_train)
    except Exception as e:  # a real error: the weekly script alerts
        print(f"build_dataset failed: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_ERROR
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
