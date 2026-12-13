"""The WhatsApp receiver and spool: verify handshake, signature, size cap, and a poison delivery not blocking the rest."""
import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app import webhook_receiver as R
from app.config import get_settings
from app.services import whatsapp_spool as sp

SECRET = "test-secret"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "whatsapp_spool_dir", str(tmp_path))
    monkeypatch.setattr(s, "whatsapp_app_secret", SECRET)
    monkeypatch.setattr(s, "whatsapp_verify_token", "tok")
    sp._tries.clear()
    return TestClient(R.app)


def sign(raw: bytes) -> dict:
    return {"X-Hub-Signature-256": "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()}


def test_verify_handshake(client):
    ok = client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "tok", "hub.challenge": "42"})
    assert ok.status_code == 200 and ok.text == "42"
    assert client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "no", "hub.challenge": "1"}).status_code == 403


def test_signed_delivery_is_spooled_and_bad_ones_refused(client, tmp_path):
    raw = json.dumps({"entry": []}).encode()
    assert client.post("/webhooks/whatsapp", content=raw, headers=sign(raw)).status_code == 200
    assert len(list(tmp_path.glob("*.json"))) == 1
    assert client.post("/webhooks/whatsapp", content=raw, headers={"X-Hub-Signature-256": "sha256=00"}).status_code == 401
    assert client.post("/webhooks/whatsapp", content=raw).status_code == 401
    junk = b"not json"
    assert client.post("/webhooks/whatsapp", content=junk, headers=sign(junk)).status_code == 400
    assert len(list(tmp_path.glob("*.json"))) == 1


def test_oversize_body_is_refused(client):
    raw = b"x" * (R.MAX_BODY + 1)
    assert client.post("/webhooks/whatsapp", content=raw, headers=sign(raw)).status_code == 413


def _spool(tmp_path, names):
    for n in names:
        (tmp_path / n).write_text(json.dumps({"id": n}))


def test_a_poison_delivery_is_set_aside_and_does_not_block_the_rest(client, tmp_path, monkeypatch):
    import app.api.webhooks as W
    stored = []
    def fake(payload):
        if payload["id"] == "1_poison.json":
            raise RuntimeError("boom")
        stored.append(payload["id"])
    monkeypatch.setattr(W, "_store", fake)
    _spool(tmp_path, ["1_poison.json", "2_a.json", "3_b.json"])
    for i in range(sp._MAX_TRIES - 1):  # a good delivery arrives each round, so the poison one is the delivery, not the DB
        sp.drain()
        _spool(tmp_path, [f"9_new{i}.json"])
    sp.drain()
    assert stored[:2] == ["2_a.json", "3_b.json"] and len(stored) == 2 + sp._MAX_TRIES - 1
    assert (tmp_path / "bad" / "1_poison.json").exists()
    assert not (tmp_path / "1_poison.json").exists()


def test_a_database_outage_keeps_every_delivery(client, tmp_path, monkeypatch):
    import app.api.webhooks as W
    def down(payload):
        raise RuntimeError("db down")
    monkeypatch.setattr(W, "_store", down)
    _spool(tmp_path, ["1_a.json", "2_b.json", "3_c.json", "4_d.json"])
    for _ in range(sp._MAX_TRIES + 5):
        assert sp.drain() == 0
    assert len(list(tmp_path.glob("*.json"))) == 4 and not (tmp_path / "bad").exists()
