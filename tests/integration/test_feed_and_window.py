"""The Octopus feed on the Vartamaan AI address (FEED_LINK_BASE, FEED_TITLE, FEED_SINCE for a move to a new address),
and the WhatsApp story window (5 minutes from the story's first message; desk module B, 8 Dec 2026). Real migrations and Postgres."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from lxml import etree

NOW = datetime.now(timezone.utc)


def _ready_story(slug, published_hours_ago, make_user):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item, Story, User
    from sqlalchemy import select

    with session_scope() as db:
        user = db.scalar(select(User).limit(1))
        at = NOW - timedelta(hours=published_hours_ago)
        item = Item(org_id=get_settings().org_id, source="whatsapp", headline=slug, body="text", slug=slug,
                    intake_state="on_ftp", review_state="approved", received_at=at, last_message_at=at)
        db.add(item)
        db.flush()
        sid = uuid.uuid4()
        db.add(Story(id=sid, org_id=item.org_id, item_id=item.id, version=1, kind="original", slug=slug, title=slug,
                     description="जयपुर:\n\ntext", district="Jaipur", guid=f"vartmaan-{sid}-v1", read_seconds=3,
                     state="ready", published_at=at, created_by=user.id))


def _feed(client):
    r = client.get("/feed/feed-secret/feed.xml")
    assert r.status_code == 200, r.text
    return etree.fromstring(r.content)


def test_feed_uses_the_vartamaan_link_and_since_hides_older_stories(make_user, monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.main import app

    monkeypatch.setattr(get_settings(), "feed_daily", False)
    make_user("desk1", "assignment_desk")
    _ready_story("021226_JPR_OLD_AV_RAM", 30, make_user)
    _ready_story("021226_JPR_NEW_AV_RAM", 1, make_user)
    client = TestClient(app)

    rss = _feed(client)
    assert rss.findtext("channel/title") == "Vartamaan AI News Wire"
    links = [i.findtext("link") for i in rss.iterfind("channel/item")]
    assert links == ["https://samvadia.vartamaanai.com/wire/021226_JPR_NEW_AV_RAM",
                     "https://samvadia.vartamaanai.com/wire/021226_JPR_OLD_AV_RAM"]

    # moved to a new address 2 hours ago: only what went live since is listed, so nothing is imported twice
    monkeypatch.setattr(get_settings(), "feed_since", (NOW - timedelta(hours=2)).isoformat())
    assert [i.findtext("link").rsplit("/", 1)[1] for i in _feed(client).iterfind("channel/item")] == [
        "021226_JPR_NEW_AV_RAM"]
    monkeypatch.setattr(get_settings(), "feed_since", "2099-01-01T00:00:00")  # no offset: IST
    assert list(_feed(client).iterfind("channel/item")) == []


def test_a_head_check_is_not_a_reading_of_the_stories(make_user):
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import FeedLog
    from fastapi.testclient import TestClient

    from app.main import app
    make_user("desk1", "assignment_desk")
    _ready_story("021226_JPR_NEW_AV_RAM", 1, make_user)
    client = TestClient(app)
    assert client.head("/feed/feed-secret/feed.xml").status_code == 200
    _feed(client)
    with session_scope() as db:
        assert db.scalars(select(FeedLog.status).order_by(FeedLog.id.desc()).limit(2)).all() == [200, 204]


def test_day_start_is_midnight_ist_with_two_hours_for_late_stories():
    from app.api.feed import day_start

    def ist(day, hour, minute=0):
        return datetime(2026, 12, day, hour, minute, tzinfo=timezone(timedelta(hours=5, minutes=30)))

    assert day_start(ist(23, 13), ist(23, 12, 58)) == ist(23, 0)
    assert day_start(ist(23, 13), None) == ist(23, 0)
    assert day_start(ist(23, 0, 30), ist(23, 0, 28)) == ist(22, 22, 30)  # 23:58 is still listed
    assert day_start(ist(23, 2), ist(23, 1, 58)) == ist(23, 0)
    assert day_start(ist(23, 9), ist(22, 21)) == ist(22, 21)  # not read since 21:00: later stories wait for Octopus


def test_a_new_day_clears_the_feed_but_not_what_octopus_has_not_read(make_user):
    from fastapi.testclient import TestClient

    from app.db import session_scope
    from app.main import app
    from app.models import FeedLog

    make_user("desk1", "assignment_desk")
    _ready_story("021226_JPR_OLD_AV_RAM", 30, make_user)
    _ready_story("021226_JPR_NEW_AV_RAM", 1, make_user)
    with session_scope() as db:  # Octopus last read the feed before both
        db.add(FeedLog(client_ip="x", status=200, item_count=0, at=NOW - timedelta(hours=31)))
        db.add(FeedLog(client_ip="x", status=404, item_count=0, at=NOW - timedelta(minutes=5)))  # refused: not a read
    client = TestClient(app)

    def slugs():
        return [i.findtext("link").rsplit("/", 1)[1] for i in _feed(client).iterfind("channel/item")]

    assert slugs() == ["021226_JPR_NEW_AV_RAM", "021226_JPR_OLD_AV_RAM"]
    assert slugs() == ["021226_JPR_NEW_AV_RAM"]  # read once: yesterday's is gone, today's stays
    assert slugs() == ["021226_JPR_NEW_AV_RAM"]


def _wa(text, at, wa_id="919800000001", n=[0]):
    from app.db import session_scope
    from app.intake import add_message

    n[0] += 1
    with session_scope() as db:
        item, _, created = add_message(db, source="whatsapp", external_id=f"wamid.{n[0]}-{uuid.uuid4()}",
                                       sender_contact=wa_id, sender_name="Ram", text=text, received_at=at, raw={},
                                       conversation_key=wa_id, reporter=None)
        return item.id, created


@pytest.fixture
def five_minute_window(monkeypatch):
    """These tests are about the automatic window. Owner, 19 Dec 2026: it is off by default (WHATSAPP_MERGE_SECONDS=0,
    the desk clubs messages by hand), so they set the 300 s they were written for."""
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "whatsapp_merge_seconds", 300)


def test_a_whatsapp_story_takes_five_minutes_from_its_first_message(five_minute_window):
    """Desk module B (8 Dec 2026): a fixed window of WHATSAPP_MERGE_SECONDS (300) from the story's FIRST message;
    messages in a row never stretch it (it used to be 4 minutes of quiet since the last one)."""
    from app.config import get_settings
    assert get_settings().whatsapp_merge_seconds == 300

    start = (NOW - timedelta(hours=2)).replace(minute=1, second=0, microsecond=0)  # hh:01:00
    first, created = _wa("बस हादसा", start)
    assert created
    # a chain, each message within a minute of the last: all inside 5 minutes of the first, all one story
    for minute in (1, 2, 3, 4):
        assert _wa(f"more {minute}", start + timedelta(minutes=minute)) == (first, False)
    assert _wa("hh:05:59", start + timedelta(minutes=4, seconds=59)) == (first, False)
    assert _wa("hh:06:00 exactly", start + timedelta(minutes=5)) == (first, False)  # the window's last second
    later, created = _wa("hh:06:01", start + timedelta(minutes=5, seconds=1))  # the chain did not slide the window
    assert created and later != first
    assert _wa("hh:08", start + timedelta(minutes=7)) == (later, False)  # the new story's own 5 minutes
    other, created = _wa("another number", start + timedelta(minutes=2), wa_id="919800000002")
    assert created and other not in (first, later)  # one chat per number


def test_a_message_sent_before_the_open_story_but_delivered_second_joins_it(five_minute_window):
    """Review P2: WhatsApp delivers out of order; a message stamped before the story's first one still joins while
    the story is open (within one window of it), and becomes its first message."""
    from app.db import session_scope
    from app.models import Item

    start = NOW - timedelta(hours=3)
    first, _ = _wa("first", start, wa_id="919800000003")
    late, created = _wa("delivered late, sent before", start - timedelta(seconds=30), wa_id="919800000003")
    assert not created and late == first
    with session_scope() as db:
        item = db.get(Item, first)
        assert item.received_at == start - timedelta(seconds=30)  # the story starts at its earliest message
        assert item.last_message_at == start
        assert "delivered late, sent before" in item.body
    # one stamped more than a window before the story is another story
    older, created = _wa("an hour before", start - timedelta(hours=1), wa_id="919800000003")
    assert created and older != first


def test_finalize_waits_for_the_end_of_the_window_from_the_first_message(five_minute_window):
    from types import SimpleNamespace

    from app.api.webhooks import finalize_delay

    first = datetime(2026, 12, 8, 10, 1, tzinfo=timezone.utc)
    item = SimpleNamespace(received_at=first, created_at=first + timedelta(seconds=2))  # we got it 2 s later
    assert finalize_delay(item, at=first + timedelta(seconds=2)) == 300
    assert finalize_delay(item, at=first + timedelta(minutes=4, seconds=59)) == 3  # a later message: not 300 more
    assert finalize_delay(item, at=first + timedelta(minutes=5, seconds=2)) == 0
    assert finalize_delay(item, at=first + timedelta(hours=1)) == 0


def test_a_burst_delivered_late_gets_its_window_from_when_we_got_it(five_minute_window):
    """Review P3: the phone was offline for an hour; the burst arrives now. The window runs from our receipt of its
    first message, so the rest of the burst still joins before the story closes (it used to close at once)."""
    from types import SimpleNamespace

    from app.api.webhooks import finalize_delay

    sent = datetime(2026, 12, 8, 10, 1, tzinfo=timezone.utc)
    got = sent + timedelta(hours=1)
    item = SimpleNamespace(received_at=sent, created_at=got)
    assert finalize_delay(item, at=got) == 300
    assert finalize_delay(item, at=got + timedelta(seconds=10)) == 290
    assert finalize_delay(item, at=got + timedelta(minutes=5)) == 0
    # a phone clock ahead of ours: its own stamp is the later start, as before
    ahead = SimpleNamespace(received_at=got + timedelta(seconds=60), created_at=got)
    assert finalize_delay(ahead, at=got) == 360


def test_the_webhook_schedules_finalize_at_the_end_of_the_window(monkeypatch, five_minute_window):
    from sqlalchemy import select

    from app.api.webhooks import store_one
    from app.db import session_scope
    from app.models import Job
    from app.services import whatsapp

    sent = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=2)
    msgs = [whatsapp.IncomingMessage(id=f"wamid.fin-{n}", wa_id="919800000004", sender_name="Ram", text=t,
                                     received_at=at, raw={}) for n, (t, at) in
            enumerate([("first", sent), ("second", sent + timedelta(minutes=1))])]
    with session_scope() as db:
        for m in msgs:
            store_one(db, m)
    from app.models import Item
    with session_scope() as db:
        runs = sorted(db.scalars(select(Job.run_after).where(Job.type == "finalize_item")))
        got = db.scalar(select(Item.created_at))
    assert len(runs) == 2
    # both jobs at our receipt of the first message + 5 minutes, not at the last + 5 minutes; sent 2 minutes before
    # it reached us, the window still runs its full 5 minutes from then (review P3)
    end = got + timedelta(seconds=300)
    assert all(abs((r - end).total_seconds()) < 5 for r in runs)
    assert all(r > sent + timedelta(seconds=300) for r in runs)


def test_a_bad_feed_since_stops_the_start_instead_of_the_feed():
    import pytest
    from pydantic import ValidationError

    from app.config import Settings
    with pytest.raises(ValidationError, match="FEED_SINCE"):
        Settings(feed_since="03-12-2026 10:00")
    assert Settings(feed_since=" 2026-12-03T10:00:00+05:30 ").feed_since == "2026-12-03T10:00:00+05:30"
