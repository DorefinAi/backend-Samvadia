"""0027 and the scripts that write its tables (contact-match/nightly.py, samvadia-model/training/load_brain.py)."""
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from app.db import session_scope

ROOT = Path(__file__).resolve().parents[3]
if not (ROOT / "contact-match").exists():
    pytest.skip("the contact-match folder is not next to this backend", allow_module_level=True)
sys.path[:0] = [str(ROOT / "contact-match"), str(ROOT / "samvadia-model" / "training")]
import load_brain  # noqa: E402
import nightly  # noqa: E402

PAIR = {"phone": "919800000001", "email": "a@example.com", "verdict": "likely", "score": 5, "phone_name": "A", "email_name": "A",
        "evidence": {"text": 1}}
STORY = {"id": "s1", "file": "x.docx", "slug": "010121_JPR_X", "text": "खबर", "at": "2021-01-01T06:30:00+00:00", "format": "AV", "headline": "ह",
         "district": "JPR", "flags": [], "errors": [], "model": "m", "prompt_version": "label-v3", "sources": {"beat": "ai"},
         "tags": {"beat": "Civic", "event": None, "entities": ["क"], "urgency": "TODAY", "sensitivity": "NORMAL", "district": "JPR", "reporter": None}}


def test_a_decided_pair_is_never_changed(stack):
    with session_scope() as db:
        assert nightly.save_pairs(db, [PAIR]) == 1
        assert nightly.save_pairs(db, [{**PAIR, "verdict": "sure", "score": 9}]) == 0
        assert db.execute(text("select verdict, score, state from contact_matches")).one() == ("sure", 9, "pending")
        db.execute(text("update contact_matches set state = 'rejected'"))
        assert nightly.save_pairs(db, [PAIR]) == 0
        assert db.execute(text("select verdict, state from contact_matches")).one() == ("sure", "rejected")


def test_day_warnings(stack):
    d = date(2026, 12, 20)
    normal = {d - timedelta(days=k): 800 for k in range(1, 8)}
    assert nightly.judge(normal, d) == "no messages stored"
    assert nightly.judge({**normal, d: 100}, d).startswith("only 100")
    assert nightly.judge({**normal, d: 700}, d) is None
    with session_scope() as db:
        assert len(nightly.check_days(db, d)) == 2 * nightly.LOOK_BACK  # an empty database warns for every day
        assert len(nightly.check_days(db, d)) == 2 * nightly.LOOK_BACK
        assert db.execute(text("select count(*) from message_days")).scalar() == 2 * nightly.LOOK_BACK


def test_checked_story_is_never_overwritten(stack):
    with session_scope() as db:
        assert load_brain.save(db, [load_brain.record(STORY)]) == 1
        db.execute(text("update brain_stories set state = 'checked', beat = 'Crime'"))
        load_brain.save(db, [load_brain.record(STORY)])
        assert db.execute(text("select beat, entities from brain_stories")).one() == ("Crime", ["क"])


def test_migration_down_and_up(stack):
    from alembic import command
    from alembic.config import Config
    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    command.downgrade(cfg, "0026")
    try:
        with session_scope() as db:
            assert db.execute(text("select to_regclass('contact_matches')")).scalar() is None
    finally:
        command.upgrade(cfg, "head")
        for logger in logging.root.manager.loggerDict.values():  # alembic.ini switches loggers off; later tests read them
            if isinstance(logger, logging.Logger):
                logger.disabled = False
