"""The separate WhatsApp receiver (app/webhook_receiver.py): it accepts and keeps Meta's deliveries without the database,
and the worker's drain() stores them later without losing or doubling any. Real API stand-ins, migrations and Postgres."""
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import pytest

SECRET = "test-app-secret"
NOW = datetime.now(timezone.utc)


@pytest.fixture
def receiver(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.webhook_receiver import app

    s = get_settings()
    monkeypatch.setattr(s, "whatsapp_app_secret", SECRET)
    monkeypatch.setattr(s, "whatsapp_verify_token", "verify-me")
    monkeypatch.setattr(s, "whatsapp_spool_dir", str(tmp_path / "spool"))
    client = TestClient(app)

    def send(raw: bytes, sig: str | None = "ok"):
        headers = {"Content-Type": "application/json"}
        if sig == "ok":
            headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
        elif sig:
            headers["X-Hub-Signature-256"] = sig
        return client.post("/webhooks/whatsapp", content=raw, headers=headers)

    send.client = client
    send.spool = tmp_path / "spool"
    return send


def _delivery(mid, text="खबर जयपुर में आज बड़ी घटना हुई", sender="919800002222"):
    ts = str(int((NOW - timedelta(minutes=1)).timestamp()))
    msg = {"id": mid, "from": sender, "timestamp": ts, "type": "text", "text": {"body": text}}
    return json.dumps({"entry": [{"changes": [{"value": {"contacts": [], "messages": [msg]}}]}]}).encode()


def _stored():
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Message
    with session_scope() as db:
        return {m.external_id for m in db.scalars(select(Message).where(Message.source == "whatsapp"))}


def _spooled(receiver):
    return sorted(p for p in receiver.spool.glob("*.json"))


def test_a_signed_delivery_is_kept_and_answered_200(receiver):
    raw = _delivery("wamid.R1")
    assert receiver(raw).status_code == 200
    files = _spooled(receiver)
    assert len(files) == 1 and files[0].read_bytes() == raw


def test_bad_or_missing_signature_keeps_nothing(receiver):
    assert receiver(_delivery("wamid.R2"), sig="sha256=deadbeef").status_code == 401
    assert receiver(_delivery("wamid.R2"), sig=None).status_code == 401
    assert _spooled(receiver) == []


def test_not_json_is_refused(receiver):
    assert receiver(b"not json").status_code == 400
    assert _spooled(receiver) == []


def test_the_verify_handshake_is_answered(receiver):
    ok = receiver.client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "verify-me",
                                                           "hub.challenge": "12345"})
    assert ok.status_code == 200 and ok.text == "12345"
    bad = receiver.client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "no",
                                                            "hub.challenge": "1"})
    assert bad.status_code == 403


def test_an_unwritable_spool_answers_500_so_meta_retries(receiver, monkeypatch):
    from app import webhook_receiver

    def boom(raw):
        raise OSError("disk full")
    monkeypatch.setattr(webhook_receiver, "spool", boom)
    assert receiver(_delivery("wamid.R3")).status_code == 500


def test_the_receiver_does_not_load_the_database():
    import subprocess
    import sys
    code = "import sys, app.webhook_receiver; sys.exit(1 if 'app.db' in sys.modules else 0)"
    assert subprocess.run([sys.executable, "-c", code], cwd=".").returncode == 0


def test_drain_stores_spooled_deliveries_in_order_and_empties_the_spool(receiver):
    from app.services import whatsapp_spool

    receiver(_delivery("wamid.D1"))
    receiver(_delivery("wamid.D2"))
    assert whatsapp_spool.waiting() == 2
    assert whatsapp_spool.drain() == 2
    assert {"wamid.D1", "wamid.D2"} <= _stored()
    assert whatsapp_spool.waiting() == 0


def test_a_delivery_that_cannot_be_stored_stays_for_the_next_run(receiver, monkeypatch):
    from app.api import webhooks
    from app.services import whatsapp_spool

    receiver(_delivery("wamid.D3"))
    real = webhooks._store

    def down(payload):
        raise ConnectionError("database down")
    monkeypatch.setattr(webhooks, "_store", down)
    assert whatsapp_spool.drain() == 0
    assert whatsapp_spool.waiting() == 1 and "wamid.D3" not in _stored()
    monkeypatch.setattr(webhooks, "_store", real)  # the database is back
    assert whatsapp_spool.drain() == 1
    assert "wamid.D3" in _stored() and whatsapp_spool.waiting() == 0


def test_the_same_delivery_twice_is_stored_once(receiver):
    from app.services import whatsapp_spool

    raw = _delivery("wamid.D4")
    receiver(raw)
    receiver(raw)  # Meta retried
    assert whatsapp_spool.drain() == 2
    from sqlalchemy import func, select

    from app.db import session_scope
    from app.models import Message
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Message).where(Message.external_id == "wamid.D4")) == 1


def test_a_corrupt_spool_file_is_set_aside_and_the_rest_still_stored(receiver):
    from app.services import whatsapp_spool

    receiver.spool.mkdir(parents=True, exist_ok=True)
    (receiver.spool / "0_corrupt.json").write_bytes(b"{broken")
    receiver(_delivery("wamid.D5"))
    assert whatsapp_spool.drain() == 1
    assert (receiver.spool / "bad" / "0_corrupt.json").exists()
    assert "wamid.D5" in _stored()
