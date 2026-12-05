"""Brain review leftovers (5 Dec 2026): an edit during an embedding (R1), the footage wait after a desk district fix
(R2), duplicate answers reach only the desk (R8), tag-only edits in the audit (22) and the event picker (23)."""
import uuid
from datetime import datetime, timedelta, timezone

from tests.integration.test_desk_decisions import _story, desk  # noqa: F401  (desk is a fixture)
from tests.integration.test_duplicates import _item as _dupe_item, _reporter




def _patch(client, iid, **fields):
    version = client.get(f"/desk/items/{iid}").json()["item"]["version"]
    return client.patch(f"/desk/items/{iid}", json={"version": version, **fields})


def test_an_edit_during_the_embedding_is_embedded_again(desk, monkeypatch):  # noqa: F811
    """R1: the queue skips a second embed job while one runs, so the running job notices the edit itself."""
    from app.brain import embedder
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item
    from app.tasks import brain_embed
    iid = _story()
    texts = []

    def fake_embed(text):
        texts.append(text)
        if len(texts) == 1:  # the desk saves an edit while the model works
            with session_scope() as other:
                other.get(Item, iid).body = "Edited while embedding."
        return [float(len(texts))] + [0.0] * 1023

    monkeypatch.setattr(get_settings(), "brain_embeddings_enabled", True)
    monkeypatch.setattr(embedder, "embed", fake_embed)
    with session_scope() as db:
        brain_embed(db, {"item_id": iid})
    assert len(texts) == 2 and texts[1].endswith("Edited while embedding.")
    with session_scope() as db:
        assert db.get(Item, iid).embedding[0] == 2.0  # the vector of the text as it is now


def test_a_district_fix_on_an_older_story_gets_the_full_footage_wait(desk):  # noqa: F811
    """R2: the wait runs from the fix, not from when the story came in (which would leave one late check)."""
    from app.db import session_scope
    from app.models import Item
    from app.services import footage
    iid = _story(minutes_ago=60 * 24 * 2)
    with session_scope() as db:
        it = db.get(Item, iid)
        it.slug_key, it.kind = "CHOMU_BUS", "story"
    _patch(desk, iid, district_code="JPR")
    with session_scope() as db:
        it = db.get(Item, iid)
        assert it.footage_status == "waiting" and it.footage_checked_at is None
        assert it.footage_wait_until >= datetime.now(timezone.utc) + footage.wait_hours() - timedelta(minutes=1)


def test_a_duplicate_answer_tells_the_desk_not_the_reporters(desk):  # noqa: F811
    """R8."""
    from sqlalchemy import func, select

    from app.db import session_scope
    from app.models import DuplicateMatch, Event
    rep = _reporter(f"R{uuid.uuid4().hex[:6]}")
    a, b = _dupe_item("one story", reporter=rep), _dupe_item("one story again", reporter=rep)
    with session_scope() as db:
        db.add(DuplicateMatch(item_id=b, other_id=a, score=0.9, level="possible", kind="possible",
                              found_by="reporter", reasons=[]))
        before = db.scalar(select(func.count()).select_from(Event).where(Event.app == "reporter"))
    assert desk.post(f"/desk/items/{b}/duplicates/{a}", json={"outcome": "confirmed"}).status_code == 200
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Event).where(Event.app == "reporter")) == before
        assert db.scalar(select(func.count()).select_from(Event).where(
            Event.app == "desk", Event.payload["item_id"].astext.in_([str(a), str(b)]))) >= 2


def test_a_tag_only_edit_shows_in_the_audit(desk):  # noqa: F811
    """22: before and after differ when only a tag changed."""
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Audit
    iid = _story()
    assert _patch(desk, iid, beat="Crime").status_code == 200
    with session_scope() as db:
        row = db.scalars(select(Audit).where(Audit.target_id == iid, Audit.action == "item.edit")
                         .order_by(Audit.id.desc()).limit(1)).one()
        assert row.before["brain_tags"]["beat"] == {"value": None, "source": None}
        assert row.after["brain_tags"]["beat"] == {"value": "Crime", "source": "human"}


def test_the_event_picker_lists_the_districts_recent_events(desk):  # noqa: F811
    """23: the desk picks an existing event instead of typing its name again (which made a second event)."""
    a, b, c = _story(conversation_key="e-a"), _story(conversation_key="e-b"), _story(conversation_key="e-c")
    _patch(desk, a, district_code="JPR", event_name="Jaipur 100% fire_drill")
    _patch(desk, c, district_code="AJM", event_name="Ajmer fair")
    _patch(desk, b, district_code="JPR")
    names = [e["name"] for e in desk.get(f"/desk/items/{b}/events").json()["events"]]
    assert "Jaipur 100% fire_drill" in names and "Ajmer fair" not in names
    found = desk.get(f"/desk/items/{b}/events", params={"q": "100%"}).json()["events"]
    assert [e["name"] for e in found] == ["Jaipur 100% fire_drill"]
    assert desk.get(f"/desk/items/{b}/events", params={"q": "0_"}).json()["events"] == []  # % and _ are literal
    assert desk.get(f"/desk/items/{uuid.uuid4()}/events").status_code == 404


def test_text_that_keeps_changing_keeps_no_old_vector(desk, monkeypatch):  # noqa: F811
    """Review of R1: after RECHECKS changed texts the job stores nothing and queues itself again."""
    from sqlalchemy import select

    from app.brain import embedder
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item, Job
    from app.tasks import brain_embed
    iid = _story()
    calls = []

    def fake_embed(text):
        calls.append(text)
        with session_scope() as other:
            other.get(Item, iid).body = f"Edit {len(calls)}"
        return [1.0] + [0.0] * 1023

    monkeypatch.setattr(get_settings(), "brain_embeddings_enabled", True)
    monkeypatch.setattr(embedder, "embed", fake_embed)
    with session_scope() as db:
        brain_embed(db, {"item_id": iid})
    with session_scope() as db:
        assert db.get(Item, iid).embedding is None
        assert db.scalar(select(Job).where(Job.dedupe_key == f"brain_embed_again:{iid}")) is not None
    assert len(calls) == 3


def test_a_duplicate_answer_waits_for_a_running_check(desk, monkeypatch):  # noqa: F811
    """R4: set_outcome takes the same lock as the duplicate check."""
    from app.brain import dedup
    from app.db import session_scope
    from app.services.duplicates import LOCK
    seen = []
    with session_scope() as db:
        real = db.execute
        monkeypatch.setattr(db, "execute", lambda stmt, *a, **k: (seen.append(stmt), real(stmt, *a, **k))[1])
        dedup.set_outcome(db, uuid.uuid4(), uuid.uuid4(), "dismissed", None)
    assert seen and seen[0] is LOCK


def test_a_normal_story_change_still_tells_the_reporter(desk):  # noqa: F811
    """R8 only skips the reporter for duplicate answers; other changes still reach them."""
    from sqlalchemy import func, select

    from app.db import session_scope
    from app.events import item_changed
    from app.models import Event, Item
    rep = _reporter(f"R{uuid.uuid4().hex[:6]}")
    iid = _dupe_item("a story for the reporter", reporter=rep)
    with session_scope() as db:
        before = db.scalar(select(func.count()).select_from(Event).where(Event.app == "reporter"))
        item_changed(db, db.get(Item, iid))
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Event).where(Event.app == "reporter")) == before + 1


def test_a_typed_name_the_district_has_is_that_event(desk):  # noqa: F811
    """Review of 23: typing an existing event's name (any case) reuses it; only a new name starts an event."""
    a, b = _story(conversation_key="n-a"), _story(conversation_key="n-b")
    _patch(desk, a, district_code="JPR")
    _patch(desk, b, district_code="JPR")
    name = f"Bassi fire {uuid.uuid4().hex[:6]}"
    first = _patch(desk, a, event_name=name).json()["item"]["brain_tags"]["event"]
    again = _patch(desk, b, event_name=name.upper()).json()["item"]["brain_tags"]["event"]
    assert again["id"] == first["id"] and again["name"] == name
    from tests.integration.test_brain_desk_tags import _decision
    desk.post(f"/desk/items/{b}/reject", json={"reason": "quality"})
    assert _decision(b)[0]["event"]["is_new"] is False
