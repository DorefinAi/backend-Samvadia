"""Nothing missed (owner, 2 Dec 2026): no WhatsApp message or email is dropped without the desk seeing it.
WhatsApp: every message type kept, one bad message never sinks the delivery, kept failures retried and finally shown
as a warning story, a long silence logged. Outlook: Junk read too, an expired sync restarts from the last email, a
given-up email becomes a warning story, pasted photos kept, and the hourly mailbox check refetches anything missing.
Real API, migrations and Postgres; Meta and Graph are stand-ins."""
import hashlib
import hmac
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

NOW = datetime.now(timezone.utc)
SECRET = "test-app-secret"


@pytest.fixture
def wa(monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.main import app

    monkeypatch.setattr(get_settings(), "whatsapp_app_secret", SECRET)
    client = TestClient(app)

    def send(*messages, contacts=None):
        payload = {"entry": [{"changes": [{"value": {"contacts": contacts or [], "messages": list(messages)}}]}]}
        raw = json.dumps(payload).encode()
        sig = "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
        return client.post("/webhooks/whatsapp", content=raw, headers={"X-Hub-Signature-256": sig,
                                                                       "Content-Type": "application/json"})
    return send


def _m(mid, kind="text", sender="919800001111", minutes_ago=1, **body):
    ts = str(int((NOW - timedelta(minutes=minutes_ago)).timestamp()))
    m = {"id": mid, "from": sender, "timestamp": ts, "type": kind}
    if kind == "text":
        m["text"] = {"body": body.get("text", f"खबर {mid} जयपुर में आज बड़ी घटना हुई")}
    m.update({k: v for k, v in body.items() if k != "text"})
    return m


def _stored():
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Message
    with session_scope() as db:
        return {m.external_id: m.text for m in db.scalars(select(Message).where(Message.source == "whatsapp"))}


def _failures():
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import IntakeFailure
    with session_scope() as db:
        rows = db.scalars(select(IntakeFailure)).all()
        for r in rows:
            db.expunge(r)
        return {r.external_id: r for r in rows}


# --- WhatsApp ------------------------------------------------------------------------------------------------

def test_every_message_type_is_kept_except_reactions_and_stickers(wa):
    contacts = [{"name": {"formatted_name": "Ramesh Kumar"}, "phones": [{"phone": "+91 98290 12345"}]}]
    r = wa(_m("w.loc", "location", location={"latitude": 26.91, "longitude": 75.79, "name": "चौमूं थाना"}),
           _m("w.card", "contacts", contacts=contacts),
           _m("w.poll", "unsupported", errors=[{"title": "Message type unknown"}]),
           _m("w.btn", "interactive", interactive={"type": "button_reply", "button_reply": {"title": "हाँ"}}),
           _m("w.react", "reaction", reaction={"emoji": "👍"}),
           _m("w.stick", "sticker", sticker={"id": "x"}))
    assert r.status_code == 200
    got = _stored()
    assert set(got) == {"w.loc", "w.card", "w.poll", "w.btn"}
    assert "26.91" in got["w.loc"] and "चौमूं थाना" in got["w.loc"]
    assert got["w.card"] == "Contact: Ramesh Kumar +91 98290 12345"  # the number reaches the desk
    assert "did not come through" in got["w.poll"] and "send it again" in got["w.poll"]
    assert got["w.btn"] == "हाँ"


def test_a_message_without_timestamp_or_id_is_still_kept(wa):
    m = {"from": "919800001111", "type": "text", "text": {"body": "समय नहीं लिखा"}}
    assert wa(m).status_code == 200
    assert list(_stored().values()) == ["समय नहीं लिखा"]


def test_one_bad_message_does_not_sink_the_delivery_and_is_kept(wa, monkeypatch):
    from app import intake

    real = intake.add_message

    def flaky(db, **kw):
        if kw["external_id"] == "w.bad":
            raise RuntimeError("boom")
        return real(db, **kw)
    monkeypatch.setattr("app.api.webhooks.add_message", flaky)
    r = wa(_m("w.1"), _m("w.bad"), _m("w.2", sender="919800002222"))
    assert r.status_code == 200  # Meta is not asked to resend: the bad one is kept here
    assert set(_stored()) == {"w.1", "w.2"}
    kept = _failures()["w.bad"]
    assert kept.resolved_at is None and "RuntimeError: boom" in kept.error and kept.raw["id"] == "w.bad"
    assert kept.sender_contact == "919800001111"

    # fixed: the retry job stores it through the normal path
    monkeypatch.setattr("app.api.webhooks.add_message", real)
    _run("retry_intake_failures")
    assert "w.bad" in _stored()
    assert _failures()["w.bad"].resolved_how == "stored"


def test_a_message_that_keeps_failing_becomes_a_warning_story(wa, monkeypatch):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import IntakeFailure, Item
    from sqlalchemy import select, update

    def broken(db, **kw):
        raise RuntimeError("still broken")
    monkeypatch.setattr("app.api.webhooks.add_message", broken)
    assert wa(_m("w.dead", text="बस हादसे की खबर, तीन घायल")).status_code == 200
    _run("retry_intake_failures")
    assert _failures()["w.dead"].resolved_at is None and _failures()["w.dead"].attempts == 2  # not yet
    with session_scope() as db:  # older than INTAKE_RETRY_HOURS
        db.execute(update(IntakeFailure).values(
            created_at=NOW - timedelta(hours=get_settings().intake_retry_hours + 1)))
    _run("retry_intake_failures")
    row = _failures()["w.dead"]
    assert row.resolved_how == "warning_story" and row.item_id
    with session_scope() as db:
        item = db.get(Item, row.item_id)
        assert item.headline.startswith("Could not read") and "बस हादसे" in item.body
        assert (item.intake_state, item.kind, item.source) == ("needs_desk", "story", "whatsapp")
        assert "could not be stored" in item.intake_note
    _run("retry_intake_failures")  # closed: no second story
    with session_scope() as db:
        assert len(db.scalars(select(Item).where(Item.conversation_key.like("unread:%"))).all()) == 1


def test_bad_signature_is_logged_as_an_error(caplog, monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.main import app

    monkeypatch.setattr(get_settings(), "whatsapp_app_secret", SECRET)
    with caplog.at_level(logging.ERROR, logger="webhooks"):
        r = TestClient(app).post("/webhooks/whatsapp", content=b"{}", headers={"X-Hub-Signature-256": "sha256=00"})
    assert r.status_code == 401
    assert any("bad signature" in rec.getMessage() for rec in caplog.records)


def test_whatsapp_silence_in_the_day_is_logged_once(wa, caplog):
    from app.db import session_scope
    from app.services import missed

    wa(_m("w.old", minutes_ago=300))
    from app.models import Message
    from sqlalchemy import update
    noon = NOW.replace(hour=6, minute=30)  # 12:00 IST
    with session_scope() as db:
        db.execute(update(Message).values(created_at=noon - timedelta(hours=5)))
    with caplog.at_level(logging.ERROR, logger="missed"), session_scope() as db:
        assert missed.silence_check(db, at=noon)
        assert not missed.silence_check(db, at=noon + timedelta(minutes=5))  # once per silence
        night = NOW.replace(hour=20, minute=0)  # 01:30 IST
        assert not missed.silence_check(db, at=night)
    assert sum("No WhatsApp message" in r.getMessage() for r in caplog.records) == 1


# --- Outlook -------------------------------------------------------------------------------------------------

def _mail(mid, minutes_ago=5, subject=None, sender="ram@example.com", attachments=False):
    return {"id": mid, "subject": subject or f"021226_JPR_TEST_{mid}_AV_RAM",
            "from": {"emailAddress": {"address": sender, "name": "Ram"}},
            "receivedDateTime": (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "hasAttachments": attachments, "conversationId": f"conv-{mid}",
            "body": {"content": "जयपुर में आज बड़ी घटना हुई, पुलिस मौके पर पहुंची।"}}


@pytest.fixture
def graph(monkeypatch):
    """Graph stand-in: folders of messages, delta links that can expire."""
    from app.config import get_settings
    from app.services import mail

    s = get_settings()
    monkeypatch.setattr(s, "mail_fetch_since", (NOW - timedelta(days=3)).isoformat())
    monkeypatch.setattr(s, "mail_extra_folders", "junkemail")
    state = {"folders": {"inbox": [], "junkemail": []}, "expired": set(), "fail": set(), "calls": [],
             "attachments": {}}

    def folder_delta(folder, link, since=None):
        state["calls"].append((folder, link, since))
        if folder in state["fail"]:
            raise RuntimeError(f"{folder} unavailable")
        if link and folder in state["expired"]:
            state["expired"].discard(folder)
            raise mail.SyncExpired("410")
        return [m for m in state["folders"][folder] if since is None or link or m["receivedDateTime"] >=
                since.strftime("%Y-%m-%dT%H:%M:%SZ")], f"link-{folder}"

    monkeypatch.setattr(mail, "folder_delta", folder_delta)
    monkeypatch.setattr(mail, "inbox_delta", lambda link, since=None: folder_delta("inbox", link, since))
    monkeypatch.setattr(mail, "get_message", lambda i: next(m for f in state["folders"].values() for m in f
                                                           if m["id"] == i))
    monkeypatch.setattr(mail, "list_attachments", lambda i: state["attachments"].get(i, []))
    monkeypatch.setattr(mail, "message_ids", lambda folder, start, end: {
        m["id"]: m["receivedDateTime"] for m in state["folders"][folder]})
    return state


def _run(job):
    from app.db import session_scope
    from app.tasks import HANDLERS
    with session_scope() as db:
        HANDLERS[job][0](db, {})


def _mail_ids():
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Message
    with session_scope() as db:
        return set(db.scalars(select(Message.external_id).where(Message.source == "outlook")))


def test_junk_is_read_and_one_folder_failing_does_not_stop_the_inbox(graph):
    graph["folders"]["inbox"].append(_mail("m.in"))
    graph["folders"]["junkemail"].append(_mail("m.junk", sender="tip@gmail.com"))
    _run("fetch_mail")
    assert _mail_ids() == {"m.in", "m.junk"}
    graph["fail"].add("junkemail")
    graph["folders"]["inbox"].append(_mail("m.in2"))
    _run("fetch_mail")
    assert "m.in2" in _mail_ids()


def test_an_expired_sync_restarts_from_the_last_stored_email(graph):
    graph["folders"]["inbox"].append(_mail("m.a", minutes_ago=300))
    _run("fetch_mail")
    graph["folders"]["inbox"] += [_mail("m.b", minutes_ago=200), _mail("m.c", minutes_ago=10)]
    graph["expired"].add("inbox")
    graph["calls"].clear()
    _run("fetch_mail")
    assert {"m.b", "m.c"} <= _mail_ids()
    restart = [c for c in graph["calls"] if c[0] == "inbox" and c[1] is None][0][2]
    assert NOW - timedelta(minutes=300 + 125) < restart < NOW - timedelta(minutes=300 + 115)  # last email - 2 h


def test_a_pasted_photo_is_kept_and_a_logo_is_not(graph):
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Media

    graph["folders"]["inbox"].append(_mail("m.pic", attachments=True))
    graph["attachments"]["m.pic"] = [
        {"id": "a1", "name": "image001.png", "contentType": "image/png", "size": 4_000, "isInline": True},
        {"id": "a2", "name": "image002.jpg", "contentType": "image/jpeg", "size": 350_000, "isInline": True}]
    _run("fetch_mail")
    with session_scope() as db:
        assert [m.original_name for m in db.scalars(select(Media))] == ["image002.jpg"]


def test_a_given_up_email_becomes_a_warning_story(graph, monkeypatch):
    from sqlalchemy import select

    from app import tasks
    from app.db import session_scope
    from app.models import Item

    graph["folders"]["inbox"].append(_mail("m.bad", subject="बाढ़ की खबर"))
    monkeypatch.setattr(tasks, "_ingest_mail", lambda db, m: (_ for _ in ()).throw(ValueError("bad body")))
    for _ in range(tasks.MAIL_MAX_ATTEMPTS):
        _run("fetch_mail")
    with session_scope() as db:
        (item,) = db.scalars(select(Item).where(Item.conversation_key == "unread:outlook:m.bad")).all()
        assert item.headline == "Could not read: बाढ़ की खबर" and item.intake_state == "needs_desk"
        assert "ram@example.com" in item.body and "bad body" in item.intake_note


def test_the_mailbox_check_fetches_what_was_never_stored(graph, caplog):
    from app.db import session_scope
    from app.models import KV

    graph["folders"]["inbox"].append(_mail("m.ok", minutes_ago=60))
    _run("fetch_mail")
    graph["folders"]["inbox"].append(_mail("m.lost", minutes_ago=50))  # the delta never returned it
    with caplog.at_level(logging.ERROR, logger="tasks"):
        _run("mail_reconcile")
    assert any("were not stored" in r.getMessage() for r in caplog.records)
    with session_scope() as db:
        assert db.get(KV, "mail_reconcile").value["missing"] == 1
        assert "m.lost" in db.get(KV, "mail_retry").value
    _run("fetch_mail")  # fetched by id from the retry list
    assert "m.lost" in _mail_ids()
    _run("mail_reconcile")
    with session_scope() as db:
        assert db.get(KV, "mail_reconcile").value["missing"] == 0
