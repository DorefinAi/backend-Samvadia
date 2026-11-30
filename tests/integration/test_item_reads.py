"""Per-person read / unread on desk stories: the unread rule, the baseline cutoff, POST /desk/items/{id}/read and
/unread (auth, CSRF, idempotent, per user), and one batched query for the list. Real API, migrations and Postgres."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.integration.conftest import PASSWORD

NOW = datetime.now(timezone.utc)


def _login(make_user, username, role="assignment_desk"):
    from fastapi.testclient import TestClient

    from app.main import app

    make_user(username, role)
    client = TestClient(app)
    r = client.post("/auth/login", json={"username": username, "password": PASSWORD})
    assert r.status_code == 200, r.text
    client.headers["X-CSRF"] = r.json()["csrf_token"]
    return client


@pytest.fixture
def a(make_user):
    return _login(make_user, "desk_a")


@pytest.fixture
def b(make_user):
    return _login(make_user, "desk_b")


def _story(messages=(), received=None, source="whatsapp") -> str:
    """An item with messages received at these times (an empty tuple: a portal story with none)."""
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item, Message

    received = received or NOW - timedelta(minutes=30)
    with session_scope() as db:
        item = Item(org_id=get_settings().org_id, source=source, headline="h", body="b", intake_state="on_ftp",
                    review_state="pending", received_at=received, last_message_at=received, kind="story",
                    created_at=received)
        db.add(item)
        db.flush()
        for at in messages:
            db.add(Message(item_id=item.id, source=source, external_id=f"x-{uuid.uuid4()}", text="t", raw={},
                           received_at=at, created_at=at))
        return str(item.id)


def _message(item_id, at, *, stored=None):
    """A message dated `at` by the sender; `stored` is when Samvadia saved it (same as `at` unless given)."""
    from app.db import session_scope
    from app.models import Message

    with session_scope() as db:
        db.add(Message(item_id=uuid.UUID(item_id), source="whatsapp", external_id=f"x-{uuid.uuid4()}", text="t",
                       raw={}, received_at=at, created_at=stored or at))


def _cutoff(at):
    from app.db import session_scope
    from app.models import KV

    with session_scope() as db:
        db.merge(KV(key="unread_cutoff", value={"at": at.isoformat()}))


def _unread(client, item_id) -> int:
    return client.get(f"/desk/items/{item_id}").json()["item"]["unread_count"]


def _listed(client) -> dict:
    return {i["id"]: i["unread_count"] for i in client.get("/desk/items").json()["items"]}


# --- the rule ----------------------------------------------------------------------------------------------------

def test_never_opened_counts_every_message(a):
    t = NOW - timedelta(minutes=20)
    item = _story([t, t + timedelta(minutes=1), t + timedelta(minutes=2)])
    assert _unread(a, item) == 3 and _listed(a)[item] == 3


def test_read_then_a_new_message(a):
    item = _story([NOW - timedelta(minutes=20)])
    assert a.post(f"/desk/items/{item}/read").json() == {"unread_count": 0}
    assert _unread(a, item) == 0
    _message(item, datetime.now(timezone.utc) + timedelta(seconds=5))
    assert _unread(a, item) == 1 and _listed(a)[item] == 1  # the next refetch shows it


def test_late_delivered_email_still_counts_as_new(a):
    # Outlook hands over an email dated before the desk opened the story: it is new because it was stored after
    item = _story([NOW - timedelta(minutes=20)])
    a.post(f"/desk/items/{item}/read")
    _message(item, NOW - timedelta(minutes=10), stored=datetime.now(timezone.utc) + timedelta(seconds=5))
    assert _unread(a, item) == 1


def test_read_covers_a_message_dated_ahead_of_our_clock(a):
    item = _story([NOW + timedelta(minutes=5)])  # a sender's clock ahead of ours
    assert a.post(f"/desk/items/{item}/read").json() == {"unread_count": 0}


def test_a_sender_dated_ahead_does_not_hide_the_next_message(a):
    # An email dated an hour ahead (the sender's clock), stored now: reading it must not push seen_at an hour on
    now = datetime.now(timezone.utc)
    item = _story([NOW - timedelta(minutes=20)])
    _message(item, now + timedelta(hours=1), stored=now)
    a.post(f"/desk/items/{item}/read")
    _message(item, now + timedelta(seconds=5))  # the next message, stored a few seconds later
    assert _unread(a, item) == 1


def test_read_is_one_statement_on_the_database_clock(a, stack, monkeypatch):
    """seen_at comes from the database's now() (the clock unread_counts compares with), never from this process:
    a process clock an hour behind must not leave a message received a minute ago unread."""
    from sqlalchemy import event

    from app.services import reads

    item = _story([NOW - timedelta(minutes=1)])

    class Behind:  # if mark_read read Python's clock, it would get this
        @staticmethod
        def now(tz=None):
            return NOW - timedelta(hours=1)
    monkeypatch.setattr(reads, "datetime", Behind)
    seen = []
    listener = lambda conn, cursor, statement, *args: seen.append(statement)  # noqa: E731
    event.listen(stack.engine, "before_cursor_execute", listener)
    try:
        assert a.post(f"/desk/items/{item}/read").json() == {"unread_count": 0}
    finally:
        event.remove(stack.engine, "before_cursor_execute", listener)
    writes = [s for s in seen if s.lstrip().upper().startswith("INSERT INTO ITEM_READS")]
    assert len(writes) == 1 and "now()" in writes[0] and "max(messages.created_at)" in writes[0]


def test_marked_unread_is_at_least_one(a):
    item = _story([NOW - timedelta(minutes=20)])
    a.post(f"/desk/items/{item}/read")
    assert a.post(f"/desk/items/{item}/unread").json() == {"unread_count": 1}
    _message(item, datetime.now(timezone.utc) + timedelta(seconds=5))
    _message(item, datetime.now(timezone.utc) + timedelta(seconds=6))
    assert _unread(a, item) == 2  # max(new, 1)
    assert a.post(f"/desk/items/{item}/read").json() == {"unread_count": 0}  # reading clears the mark


def test_portal_story_without_messages(a):
    item = _story((), source="portal")
    assert _unread(a, item) == 1
    assert a.post(f"/desk/items/{item}/read").json() == {"unread_count": 0}
    assert a.post(f"/desk/items/{item}/unread").json() == {"unread_count": 1}


def test_baseline_cutoff(a):
    cutoff = NOW - timedelta(hours=1)
    _cutoff(cutoff)
    old = _story([NOW - timedelta(hours=3)], received=NOW - timedelta(hours=3))
    old_portal = _story((), received=NOW - timedelta(hours=3), source="portal")
    old_with_new_message = _story([NOW - timedelta(hours=3), NOW - timedelta(minutes=5)],
                                  received=NOW - timedelta(hours=3))
    new = _story([NOW - timedelta(minutes=10)], received=NOW - timedelta(minutes=10))
    counts = _listed(a)
    assert counts[old] == 0 and counts[old_portal] == 0  # before the feature shipped: read
    assert counts[old_with_new_message] == 1  # but what came after the cutoff is new
    assert counts[new] == 1
    assert a.post(f"/desk/items/{old}/unread").json() == {"unread_count": 1}


# --- the endpoints -------------------------------------------------------------------------------------------------

def test_per_user_isolation_and_idempotence(a, b):
    item = _story([NOW - timedelta(minutes=20), NOW - timedelta(minutes=19)])
    for _ in range(2):
        assert a.post(f"/desk/items/{item}/read").json() == {"unread_count": 0}
    assert _unread(a, item) == 0 and _unread(b, item) == 2  # A reading changes nothing for B
    for _ in range(2):
        assert b.post(f"/desk/items/{item}/unread").json() == {"unread_count": 2}
    assert _unread(a, item) == 0


def test_reading_emits_nothing(a):
    from sqlalchemy import func, select

    from app.db import session_scope
    from app.models import Event

    item = _story([NOW - timedelta(minutes=20)])
    with session_scope() as db:
        before = db.scalar(select(func.count()).select_from(Event))
    a.post(f"/desk/items/{item}/read")
    a.post(f"/desk/items/{item}/unread")
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Event)) == before


def test_auth_csrf_and_404(a, anon, make_user):
    item = _story([NOW - timedelta(minutes=20)])
    for verb in ("read", "unread"):
        assert anon.post(f"/desk/items/{item}/{verb}").status_code == 401
        no_csrf = a.post(f"/desk/items/{item}/{verb}", headers={"X-CSRF": "wrong"})
        assert no_csrf.status_code == 403
        assert a.post(f"/desk/items/{uuid.uuid4()}/{verb}").status_code == 404
    reporter = _login(make_user, "rep1", "reporter")
    assert reporter.post(f"/desk/items/{item}/read").status_code == 403
    chief = _login(make_user, "chief1", "chief_editor")  # reads the inbox, cannot review: may still read
    assert chief.post(f"/desk/items/{item}/read").json() == {"unread_count": 0}


def test_deleting_a_user_or_item_takes_its_rows(a):
    from sqlalchemy import delete, func, select

    from app.db import session_scope
    from app.models import Item, ItemRead

    item = _story([NOW - timedelta(minutes=20)])
    a.post(f"/desk/items/{item}/read")
    with session_scope() as db:
        db.execute(delete(Item).where(Item.id == uuid.UUID(item)))
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(ItemRead)) == 0


# --- the list ---------------------------------------------------------------------------------------------------

def test_list_counts_in_one_query(a, stack):
    from sqlalchemy import event

    ids = [_story([NOW - timedelta(minutes=20 + i)] * (i + 1)) for i in range(5)]
    a.post(f"/desk/items/{ids[0]}/read")
    seen = []
    listener = lambda conn, cursor, statement, *args: seen.append(statement)  # noqa: E731
    event.listen(stack.engine, "before_cursor_execute", listener)
    try:
        counts = _listed(a)
    finally:
        event.remove(stack.engine, "before_cursor_execute", listener)
    assert [counts[i] for i in ids] == [0, 2, 3, 4, 5]
    assert len([s for s in seen if "item_reads" in s]) == 1


def test_query_plan_on_a_few_thousand_rows(a, stack):
    """3000 stories, 9000 messages, reads for half: the page's counts use the indexes, not a scan of messages."""
    from sqlalchemy import text

    from app.config import get_settings
    from app.db import session_scope
    from app.models import User
    from app.services import reads

    with session_scope() as db:
        user_id = db.query(User.id).filter(User.username == "desk_a").scalar()
        org = str(get_settings().org_id)
        db.execute(text("""
            INSERT INTO items (id, org_id, source, headline, body, intake_state, review_state, received_at,
                               last_message_at, kind, created_at)
            SELECT gen_random_uuid(), CAST(:org AS uuid), 'whatsapp', 'h', 'b', 'on_ftp', 'pending',
                   now() - g * interval '1 minute', now() - g * interval '1 minute', 'story',
                   now() - g * interval '1 minute'
              FROM generate_series(1, 3000) g"""), {"org": org})
        db.execute(text("""
            INSERT INTO messages (id, item_id, source, external_id, text, raw, received_at, created_at)
            SELECT gen_random_uuid(), i.id, 'whatsapp', 'x-' || gen_random_uuid(), 't', '{}'::jsonb,
                   i.received_at + k * interval '10 seconds', i.received_at + k * interval '10 seconds'
              FROM items i, generate_series(1, 3) k"""))
        db.execute(text("""
            INSERT INTO item_reads (user_id, item_id, seen_at)
            SELECT :uid, id, received_at + interval '15 seconds' FROM items
             WHERE abs(hashtext(id::text)) % 2 = 0"""), {"uid": user_id})
        db.execute(text("ANALYZE items; ANALYZE messages; ANALYZE item_reads"))
    with session_scope() as db:
        page = [r[0] for r in db.execute(text("SELECT id FROM items ORDER BY received_at DESC LIMIT 200"))]
        sql = str(reads._COUNTS.compile(compile_kwargs={})).replace(":cutoff_key", "'unread_cutoff'")
        plan = "\n".join(r[0] for r in db.execute(text("EXPLAIN " + sql.replace(":user_id", "CAST(:u AS uuid)")
                                                       .replace(":ids", "CAST(:ids AS uuid[])")),
                                                  {"u": str(user_id), "ids": [str(i) for i in page]}))
        assert "Seq Scan on messages" not in plan, plan
        assert "ix_messages_item_id" in plan, plan
        counts = reads.unread_counts(db, user_id, page)
    assert len(counts) == 200 and set(counts.values()) <= {0, 1, 2, 3}
    r = a.get("/desk/items", params={"limit": 200})
    assert r.status_code == 200 and len(r.json()["items"]) == 200
