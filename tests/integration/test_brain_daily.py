"""samvadia-model/training/brain_daily.py: which desk stories go to the brain. The AI is a stand-in."""
import json
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from app.db import session_scope

ROOT = Path(__file__).resolve().parents[3]
if not (ROOT / "contact-match").exists():
    pytest.skip("the training folder is not next to this backend", allow_module_level=True)
sys.path[:0] = [str(ROOT / "contact-match"), str(ROOT / "samvadia-model" / "training")]
import brain_daily as d  # noqa: E402

NOW = d.START + timedelta(days=1)
BODY = "जयपुर। नगर निगम ने सोमवार को शहर में सफाई अभियान चलाया और सड़कों की मरम्मत शुरू की।"


def add(db, minutes=60, **kw):
    from app.config import get_settings
    from app.models import Item
    at = NOW - timedelta(minutes=minutes)
    item = Item(**{"org_id": get_settings().org_id, "source": "whatsapp", "headline": "", "body": BODY, "intake_state": "ready",
                   "review_state": "pending", "received_at": at, "last_message_at": at, **kw})
    db.add(item)
    db.flush()
    return item.id


@pytest.fixture
def ai(monkeypatch):
    answer = {"headline": "ह", "flags": [], "beat": "Civic", "event_name": "Clean drive", "event_id": None, "entities": [],
              "urgency": "TODAY", "district": "JPR", "reporter": None}
    calls = []

    def ask(messages, schema, model):
        calls.append(messages)
        return json.dumps(answer), 1, 100
    monkeypatch.setattr(d.brain_tags, "ask", ask)
    monkeypatch.setattr(d.time, "sleep", lambda s: None)
    return calls


def test_only_settled_stories_with_text_once(stack, ai):
    with session_scope() as db:
        good = add(db)
        add(db, minutes=5)  # still coming in
        add(db, body="वीडियो")
        add(db, kind="not_a_story")
        add(db, intake_state="collecting")
        add(db, received_at=d.START - timedelta(hours=1))
        before = db.execute(text("select md5(string_agg(i::text, '|' order by id)) from items i")).scalar()
    assert d.run(stack.engine, NOW, d.START) == (1, 0)
    assert d.run(stack.engine, NOW, d.START) == (0, 0)
    with session_scope() as db:
        assert db.execute(text("select id, source, state, beat from brain_stories")).one() == (f"item:{good}", "whatsapp", "draft", "Civic")
        assert db.execute(text("select md5(string_agg(i::text, '|' order by id)) from items i")).scalar() == before  # only read


def test_changed_text_is_tagged_again_but_not_a_checked_story(stack, ai):
    with session_scope() as db:
        a, b = add(db), add(db)
    assert d.run(stack.engine, NOW, d.START) == (2, 0)
    with session_scope() as db:
        db.execute(text("update brain_stories set state = 'checked' where id = :i"), {"i": f"item:{b}"})
        db.execute(text("update items set body = body || ' नई जानकारी'"))
    assert d.run(stack.engine, NOW, d.START) == (1, 0)
    with session_scope() as db:
        got = dict(db.execute(text("select id, body like '%नई जानकारी' from brain_stories")).all())
    assert got == {f"item:{a}": True, f"item:{b}": False}


def test_stops_when_the_ai_is_down(stack, ai, monkeypatch):
    def down(*a):
        raise OSError("refused")
    monkeypatch.setattr(d.brain_tags, "ask", down)
    with session_scope() as db:
        for _ in range(5):
            add(db)
    assert d.run(stack.engine, NOW, d.START) == (0, 3)


def test_unreadable_answers_do_not_end_the_night(stack, ai, monkeypatch):
    good, calls = d.brain_tags.ask, []

    def ask(*a):
        calls.append(1)
        return ("not json", 1, 100) if len(calls) <= 4 else good(*a)
    monkeypatch.setattr(d.brain_tags, "ask", ask)
    with session_scope() as db:
        for _ in range(6):
            add(db)
    assert d.run(stack.engine, NOW, d.START) == (2, 4)


def test_an_ai_that_only_answers_nonsense_is_left_alone(stack, ai, monkeypatch):
    monkeypatch.setattr(d.brain_tags, "ask", lambda *a: ("not json", 1, 100))
    with session_scope() as db:
        for _ in range(d.UNUSABLE + 3):
            add(db)
    assert d.run(stack.engine, NOW, d.START) == (0, d.UNUSABLE)


def test_older_stories_run_when_only_unreadable_new_ones_are_due(monkeypatch, tmp_path):
    from types import SimpleNamespace
    since, answers = [], iter([(0, 3), (5, 0)])
    monkeypatch.setitem(sys.modules, "nightly", SimpleNamespace(engine=lambda: SimpleNamespace(dispose=lambda: None)))
    monkeypatch.setattr(d.live_guard, "low_priority", lambda: None)
    monkeypatch.setattr(d, "LOG", tmp_path / "daily.log")
    monkeypatch.setattr(d, "run", lambda eng, now, day, limit, until: since.append(day) or next(answers))
    monkeypatch.setattr(sys, "argv", ["brain_daily.py", "--older", "2026-12-01"])
    assert d.main() == 0
    assert since == [d.START, d.ist_day("2026-12-01")]


def test_a_follow_up_is_offered_the_event(stack, ai):
    with session_scope() as db:
        add(db, minutes=120)
    d.run(stack.engine, NOW, d.START)
    with session_scope() as db:
        add(db, body=BODY + " अभियान का दूसरा दिन।")
    d.run(stack.engine, NOW, d.START)
    assert "- none" in ai[0][1]["content"] and "Clean drive" in ai[1][1]["content"]


def test_reporter_is_the_known_sender_never_a_place():
    row = {"sender": None, "tags": {"reporter": "जयपुर"}, "sources": {"reporter": "ai"}}
    assert d.reporter(row)["tags"]["reporter"] is None
    row = {"sender": None, "tags": {"reporter": "Manoj Saini"}, "sources": {"reporter": "ai"}}
    assert d.reporter(row)["tags"]["reporter"] == "Manoj Saini"
    row = {"sender": "A B", "tags": {"reporter": "x"}, "sources": {"reporter": "ai"}}
    assert d.reporter(row)["tags"]["reporter"] == "A B" and row["sources"]["reporter"] == "registry"
    s = d.prepare({"id": 1, "source": "whatsapp", "slug": None, "headline": "जयपुर", "body": BODY, "at": NOW, "reporter": None})
    assert s["slug"] == "" and s["reporter"] is None


def test_stops_at_the_hour_and_carries_on(stack, ai):
    from datetime import datetime, timezone
    with session_scope() as db:
        add(db)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert d.run(stack.engine, NOW, d.START, until=past) == (0, 0)
    assert d.run(stack.engine, NOW, d.START, until=past + timedelta(hours=1)) == (1, 0)
    one = datetime(2026, 12, 23, 1, 0, tzinfo=d.IST)
    assert d.stop_time("06:00", one) == one.replace(hour=6)
    assert d.stop_time("06:00", one.replace(hour=7)) == one.replace(day=24, hour=6)


def test_guard_holds_when_the_graphics_memory_is_full(monkeypatch):
    import live_guard
    monkeypatch.setattr(live_guard, "memory_gb", lambda: (20.0, 20.0))
    monkeypatch.setattr(live_guard, "gpu_free_gb", lambda: 0.4)
    assert "graphics memory" in live_guard.problem(True)
