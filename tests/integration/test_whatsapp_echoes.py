"""Replies the newsroom sends from its WhatsApp Business app (Meta's smb_message_echoes, coexistence) show in the
reporter's story conversation as 'out' messages, and never in the story's text, unread count or the silence check.
Real API code, migrations and Postgres."""
import uuid
from datetime import datetime, timedelta, timezone

NOW = datetime.now(timezone.utc)
NEWSROOM = "919100000001"


def _number():
    return "9198" + str(uuid.uuid4().int)[:8]


def _incoming(mid, sender, text, at):
    msg = {"id": mid, "from": sender, "timestamp": str(int(at.timestamp())), "type": "text", "text": {"body": text}}
    return {"entry": [{"changes": [{"field": "messages", "value": {"contacts": [], "messages": [msg]}}]}]}


def _echo(mid, to, at, kind="text", body=None):
    m = {"id": mid, "from": NEWSROOM, "to": to, "timestamp": str(int(at.timestamp())), "type": kind}
    m[kind] = body if body is not None else {"body": "Photo blurry, send again"}
    return {"entry": [{"changes": [{"field": "smb_message_echoes",
                                    "value": {"messaging_product": "whatsapp", "message_echoes": [m]}}]}]}


def _story(db, sender):
    from sqlalchemy import select

    from app.models import Item
    return db.scalar(select(Item).where(Item.source == "whatsapp", Item.conversation_key == sender)
                     .order_by(Item.received_at.desc()))


def _messages(db, item):
    from sqlalchemy import select

    from app.models import Message
    return db.scalars(select(Message).where(Message.item_id == item.id).order_by(Message.received_at)).all()


def test_a_reply_joins_the_reporters_story_as_out_and_stays_out_of_its_text():
    from app.api.webhooks import _store
    from app.db import session_scope
    from app.intake import reporter_copy
    from app.serialize import message_out

    sender, mid = _number(), f"wamid.E-{uuid.uuid4().hex[:8]}"
    _store(_incoming(f"wamid.I-{uuid.uuid4().hex[:8]}", sender, "जयपुर में आज सड़क हादसा", NOW - timedelta(minutes=5)))
    with session_scope() as db:
        before = _story(db, sender)
        body, headline, version = before.body, before.headline, before.intake_state
    _store(_echo(mid, sender, NOW - timedelta(minutes=2)))
    with session_scope() as db:
        item = _story(db, sender)
        msgs = _messages(db, item)
        assert [m.direction for m in msgs] == ["in", "out"]
        out = msgs[1]
        assert out.external_id == mid and out.text == "Photo blurry, send again" and out.sender_contact == NEWSROOM
        assert (item.body, item.headline, item.intake_state) == (body, headline, version)
        assert "blurry" not in reporter_copy(db, item)[1]
        assert message_out(out)["direction"] == "out"


def test_a_file_reply_is_labelled_and_never_downloaded():
    from sqlalchemy import func, select

    from app.api.webhooks import _store
    from app.db import session_scope
    from app.models import Media

    sender = _number()
    _store(_incoming(f"wamid.I-{uuid.uuid4().hex[:8]}", sender, "बाड़मेर से खबर", NOW - timedelta(minutes=5)))
    _store(_echo(f"wamid.E-{uuid.uuid4().hex[:8]}", sender, NOW - timedelta(minutes=1), kind="document",
                 body={"id": "MEDIA1", "mime_type": "application/pdf", "filename": "guide.pdf", "caption": "read this"}))
    with session_scope() as db:
        item = _story(db, sender)
        out = [m for m in _messages(db, item) if m.direction == "out"]
        assert len(out) == 1 and out[0].text == "[Document sent: guide.pdf] read this"
        assert db.scalar(select(func.count()).select_from(Media).where(Media.item_id == item.id)) == 0


def test_a_reply_with_no_story_in_the_last_day_is_not_kept_and_starts_none():
    from sqlalchemy import func, select

    from app.api.webhooks import _store
    from app.db import session_scope
    from app.models import Item, Message

    sender, mid = _number(), f"wamid.E-{uuid.uuid4().hex[:8]}"
    _store(_incoming(f"wamid.I-{uuid.uuid4().hex[:8]}", sender, "पुरानी खबर", NOW - timedelta(days=3)))
    _store(_echo(mid, sender, NOW))
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Message).where(Message.external_id == mid)) == 0
        assert db.scalar(select(func.count()).select_from(Item).where(Item.conversation_key == sender)) == 1


def test_the_same_reply_delivered_twice_is_stored_once():
    from sqlalchemy import func, select

    from app.api.webhooks import _store
    from app.db import session_scope
    from app.models import Message

    sender, mid = _number(), f"wamid.E-{uuid.uuid4().hex[:8]}"
    _store(_incoming(f"wamid.I-{uuid.uuid4().hex[:8]}", sender, "अजमेर खबर", NOW - timedelta(minutes=5)))
    _store(_echo(mid, sender, NOW))
    _store(_echo(mid, sender, NOW))
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Message).where(Message.external_id == mid)) == 1


def test_a_reply_never_counts_as_unread(make_user):
    from app.api.webhooks import _store
    from app.db import session_scope
    from app.services import reads

    sender = _number()
    user = make_user(f"echo{uuid.uuid4().hex[:8]}", "assignment_desk")
    _store(_incoming(f"wamid.I-{uuid.uuid4().hex[:8]}", sender, "कोटा खबर", NOW - timedelta(minutes=5)))
    with session_scope() as db:
        item_id = _story(db, sender).id
        reads.mark_read(db, user, item_id)
    _store(_echo(f"wamid.E-{uuid.uuid4().hex[:8]}", sender, NOW))
    with session_scope() as db:
        assert reads.unread_counts(db, user, [item_id])[item_id] == 0


def test_a_reply_goes_to_the_story_its_story_was_merged_into():
    from app.api.webhooks import _store, store_echo
    from app.db import session_scope
    from app.models import Item
    from app.services import whatsapp

    a, b = _number(), _number()
    _store(_incoming(f"wamid.I-{uuid.uuid4().hex[:8]}", a, "पहली खबर", NOW - timedelta(minutes=9)))
    _store(_incoming(f"wamid.I-{uuid.uuid4().hex[:8]}", b, "दूसरी खबर", NOW - timedelta(minutes=8)))
    with session_scope() as db:
        src, target = _story(db, a), _story(db, b)
        src.merged_into, src.review_state = target.id, "merged"
        target_id = target.id
    echo = whatsapp.parse_echoes(_echo(f"wamid.E-{uuid.uuid4().hex[:8]}", a, NOW))[0]
    with session_scope() as db:
        assert store_echo(db, echo)
    with session_scope() as db:
        assert [m.direction for m in _messages(db, db.get(Item, target_id))] == ["in", "out"]
        src = _story(db, a)
        assert "out" not in [m.direction for m in _messages(db, src)]  # the merged-away story got no reply


def _status(mid, status, at):
    s = {"id": mid, "status": status, "timestamp": str(int(at.timestamp())), "recipient_id": "x"}
    return {"entry": [{"changes": [{"field": "messages", "value": {"statuses": [s]}}]}]}


def test_a_replys_ticks_move_forward_only_and_failed_shows():
    from sqlalchemy import select

    from app.api.webhooks import _store
    from app.db import session_scope
    from app.models import Message
    from app.serialize import message_out

    sender, mid = _number(), f"wamid.E-{uuid.uuid4().hex[:8]}"
    _store(_incoming(f"wamid.I-{uuid.uuid4().hex[:8]}", sender, "टोंक खबर", NOW - timedelta(minutes=5)))
    _store(_echo(mid, sender, NOW - timedelta(minutes=3)))

    def ticks():
        with session_scope() as db:
            m = db.scalar(select(Message).where(Message.external_id == mid))
            return m.delivery_status, message_out(m)["delivery_status"]

    assert ticks() == (None, None)  # a reply typed on the phone gets no ticks until Meta sends one
    _store(_status(mid, "sent", NOW - timedelta(minutes=3)))
    assert ticks()[0] == "sent"
    _store(_status(mid, "failed", NOW - timedelta(minutes=2)))
    assert ticks()[0] == "failed"
    _store(_status(mid, "read", NOW - timedelta(minutes=1)))  # it arrived after all
    assert ticks()[0] == "read"
    _store(_status(mid, "delivered", NOW - timedelta(minutes=2)))  # late, out of order: never moves back
    _store(_status(mid, "failed", NOW))  # a read reply stays read
    assert ticks()[0] == "read"


def test_the_tick_rules():
    from app.services.whatsapp import tick_moves_on

    assert tick_moves_on(None, "sent") and tick_moves_on("sent", "delivered") and tick_moves_on("delivered", "read")
    assert not tick_moves_on("read", "delivered") and not tick_moves_on("delivered", "sent")
    assert tick_moves_on("delivered", "failed") and not tick_moves_on("read", "failed")
    assert tick_moves_on("failed", "delivered") and tick_moves_on("failed", "read")
    assert not tick_moves_on("failed", "failed") and not tick_moves_on("read", "read")
    assert not tick_moves_on("sent", "deleted") and not tick_moves_on("sent", None)


def test_a_tick_that_comes_before_its_reply_is_applied_when_the_reply_comes():
    from sqlalchemy import select

    from app.api.webhooks import PENDING_TICK_PREFIX, _store
    from app.db import session_scope
    from app.models import KV, Message

    sender, mid = _number(), f"wamid.E-{uuid.uuid4().hex[:8]}"
    _store(_incoming(f"wamid.I-{uuid.uuid4().hex[:8]}", sender, "सीकर खबर", NOW - timedelta(minutes=5)))
    _store(_status(mid, "delivered", NOW - timedelta(minutes=2)))  # the reply's own delivery is still on its way
    _store(_status(mid, "read", NOW - timedelta(minutes=1)))
    with session_scope() as db:
        assert db.get(KV, PENDING_TICK_PREFIX + mid).value["status"] == "read"
    _store(_echo(mid, sender, NOW - timedelta(minutes=3)))
    with session_scope() as db:
        assert db.scalar(select(Message.delivery_status).where(Message.external_id == mid)) == "read"
        assert db.get(KV, PENDING_TICK_PREFIX + mid) is None  # used up


def test_cleanup_drops_old_held_ticks_whose_reply_never_came():
    from sqlalchemy import update

    from app.api.webhooks import PENDING_TICK_PREFIX, _store
    from app.db import session_scope
    from app.models import KV
    from app.tasks import cleanup

    old, fresh = f"wamid.O-{uuid.uuid4().hex[:8]}", f"wamid.F-{uuid.uuid4().hex[:8]}"
    _store(_status(old, "read", NOW))
    _store(_status(fresh, "read", NOW))
    with session_scope() as db:
        db.execute(update(KV).where(KV.key == PENDING_TICK_PREFIX + old)
                   .values(updated_at=NOW - timedelta(hours=7)))
    with session_scope() as db:
        cleanup(db, {})
    with session_scope() as db:
        assert db.get(KV, PENDING_TICK_PREFIX + old) is None
        assert db.get(KV, PENDING_TICK_PREFIX + fresh) is not None


def test_a_reply_joins_a_story_still_active_after_a_day_and_never_one_started_after_it():
    from app.api.webhooks import _store
    from app.db import session_scope

    sender = _number()
    _store(_incoming(f"wamid.I-{uuid.uuid4().hex[:8]}", sender, "लंबी खबर शुरू", NOW - timedelta(hours=30)))
    with session_scope() as db:  # still active: the reporter wrote again an hour ago
        old = _story(db, sender)
        old.last_message_at, old_id = NOW - timedelta(hours=1), old.id
    _store(_echo(f"wamid.E-{uuid.uuid4().hex[:8]}", sender, NOW - timedelta(minutes=30)))
    _store(_incoming(f"wamid.I-{uuid.uuid4().hex[:8]}", sender, "नई खबर बाद में", NOW - timedelta(minutes=10)))
    with session_scope() as db:
        from app.models import Item
        newer = _story(db, sender)
        assert newer.id != old_id
        assert [m.direction for m in _messages(db, db.get(Item, old_id))] == ["in", "out"]
        assert [m.direction for m in _messages(db, newer)] == ["in"]


def test_a_reply_and_a_tick_tell_only_the_desk(monkeypatch):
    from app.api import webhooks

    calls = []
    real = webhooks.item_changed

    def spy(db, item, type_="item.updated", **kw):
        calls.append(kw)
        return real(db, item, type_, **kw)
    sender, mid = _number(), f"wamid.E-{uuid.uuid4().hex[:8]}"
    webhooks._store(_incoming(f"wamid.I-{uuid.uuid4().hex[:8]}", sender, "झुंझुनूं खबर", NOW - timedelta(minutes=5)))
    monkeypatch.setattr(webhooks, "item_changed", spy)
    webhooks._store(_echo(mid, sender, NOW - timedelta(minutes=2)))
    webhooks._store(_status(mid, "read", NOW))
    assert calls == [{"reporter": False, "portal": False}] * 2


def _incoming_and_echo(in_mid, echo_mid, sender, at):
    payload = _incoming(in_mid, sender, "चूरू खबर", at - timedelta(minutes=1))
    payload["entry"][0]["changes"].append(_echo(echo_mid, sender, at)["entry"][0]["changes"][0])
    return payload


def test_a_bad_reply_never_stops_the_reporters_message_in_the_same_delivery(monkeypatch):
    from sqlalchemy import func, select

    from app.api import webhooks
    from app.db import session_scope
    from app.models import Message

    def broken(db, msg):
        raise ValueError("odd reply")
    monkeypatch.setattr(webhooks, "store_echo", broken)
    sender, in_mid = _number(), f"wamid.I-{uuid.uuid4().hex[:8]}"
    webhooks._store(_incoming_and_echo(in_mid, f"wamid.E-{uuid.uuid4().hex[:8]}", sender, NOW))
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Message).where(Message.external_id == in_mid)) == 1


def test_a_database_error_on_a_reply_fails_the_delivery_so_it_is_stored_again(monkeypatch):
    import pytest
    from sqlalchemy import func, select
    from sqlalchemy.exc import OperationalError

    from app.api import webhooks
    from app.db import session_scope
    from app.models import Message

    def down(db, msg):
        raise OperationalError("insert", {}, Exception("lock timeout"))
    monkeypatch.setattr(webhooks, "store_echo", down)
    sender, in_mid = _number(), f"wamid.I-{uuid.uuid4().hex[:8]}"
    with pytest.raises(OperationalError):
        webhooks._store(_incoming_and_echo(in_mid, f"wamid.E-{uuid.uuid4().hex[:8]}", sender, NOW))
    with session_scope() as db:  # nothing half-stored: the spool keeps the delivery and the next run stores it all
        assert db.scalar(select(func.count()).select_from(Message).where(Message.external_id == in_mid)) == 0


def test_an_echo_without_a_recipient_is_dropped():
    from app.services import whatsapp

    payload = _echo("wamid.E-noto", "", NOW)
    assert whatsapp.parse_echoes(payload) == []


def test_a_status_for_an_unknown_or_incoming_message_changes_nothing():
    from sqlalchemy import select

    from app.api.webhooks import _store
    from app.db import session_scope
    from app.models import Message

    sender, mid = _number(), f"wamid.I-{uuid.uuid4().hex[:8]}"
    _store(_incoming(mid, sender, "धौलपुर खबर", NOW - timedelta(minutes=5)))
    _store(_status(mid, "read", NOW))  # an incoming message never carries ticks
    _store(_status("wamid.unknown", "read", NOW))
    with session_scope() as db:
        assert db.scalar(select(Message.delivery_status).where(Message.external_id == mid)) is None


def test_an_incoming_message_shows_when_it_was_taken_in():
    from sqlalchemy import select

    from app.api.webhooks import _store
    from app.db import session_scope
    from app.models import Message
    from app.serialize import message_out

    sender, mid = _number(), f"wamid.I-{uuid.uuid4().hex[:8]}"
    _store(_incoming(mid, sender, "भरतपुर खबर", NOW - timedelta(hours=2)))  # waited in Cloudflare
    with session_scope() as db:
        out = message_out(db.scalar(select(Message).where(Message.external_id == mid)))
    sent, taken = datetime.fromisoformat(out["received_at"]), datetime.fromisoformat(out["taken_in_at"])
    assert taken - sent > timedelta(hours=1) and out["direction"] == "in" and out["delivery_status"] is None


def test_incoming_parsing_ignores_echoes_and_echo_parsing_ignores_incoming():
    from app.services import whatsapp

    sender = _number()
    assert whatsapp.parse_webhook(_echo("wamid.E-x", sender, NOW)) == []
    assert whatsapp.parse_echoes(_incoming("wamid.I-x", sender, "x", NOW)) == []
    assert whatsapp.parse_echoes(_echo("wamid.R", sender, NOW, kind="reaction", body={"emoji": "👍"})) == []
    [e] = whatsapp.parse_echoes(_echo("wamid.E-y", sender, NOW))
    assert e.wa_id == sender and e.media_id is None
