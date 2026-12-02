"""The Octopus feed on the Vartamaan AI address (FEED_LINK_BASE, FEED_TITLE, FEED_SINCE for a move to a new address),
and the WhatsApp story window (4 minutes of quiet closes a story; owner, 2 Dec 2026). Real migrations and Postgres."""
import uuid
from datetime import datetime, timedelta, timezone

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


def _wa(text, at, wa_id="919800000001", n=[0]):
    from app.db import session_scope
    from app.intake import add_message

    n[0] += 1
    with session_scope() as db:
        item, _, created = add_message(db, source="whatsapp", external_id=f"wamid.{n[0]}-{uuid.uuid4()}",
                                       sender_contact=wa_id, sender_name="Ram", text=text, received_at=at, raw={},
                                       conversation_key=wa_id, reporter=None)
        return item.id, created


def test_four_minutes_of_quiet_closes_a_whatsapp_story():
    from app.config import get_settings
    assert get_settings().whatsapp_merge_seconds == 240

    start = NOW - timedelta(minutes=30)
    first, created = _wa("बस हादसा", start)
    assert created
    assert _wa("photo caption", start + timedelta(minutes=3)) == (first, False)  # within 4 min of the last one
    assert _wa("more", start + timedelta(minutes=6, seconds=30)) == (first, False)  # 3.5 min after the last one
    later, created = _wa("दूसरी खबर", start + timedelta(minutes=11))  # 4.5 min of quiet: a new story
    assert created and later != first
    other, created = _wa("another number", start + timedelta(minutes=11), wa_id="919800000002")
    assert created and other not in (first, later)  # one chat per number


def test_a_bad_feed_since_stops_the_start_instead_of_the_feed():
    import pytest
    from pydantic import ValidationError

    from app.config import Settings
    with pytest.raises(ValidationError, match="FEED_SINCE"):
        Settings(feed_since="03-12-2026 10:00")
    assert Settings(feed_since=" 2026-12-03T10:00:00+05:30 ").feed_since == "2026-12-03T10:00:00+05:30"
