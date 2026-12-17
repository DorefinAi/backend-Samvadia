"""Spooled WhatsApp deliveries (collected from the Cloudflare edge) are stored by the worker's drain() without losing or
doubling any. Real API code, migrations and Postgres."""
import json
from datetime import datetime, timedelta, timezone

import pytest

NOW = datetime.now(timezone.utc)


@pytest.fixture
def spool(monkeypatch, tmp_path):
    from app.config import get_settings
    from app.services import whatsapp_spool

    monkeypatch.setattr(get_settings(), "whatsapp_spool_dir", str(tmp_path / "spool"))
    whatsapp_spool._tries.clear()
    keep = whatsapp_spool.spool
    keep.folder = tmp_path / "spool"
    return keep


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


def test_drain_stores_spooled_deliveries_in_order_and_empties_the_spool(spool):
    from app.services import whatsapp_spool

    spool(_delivery("wamid.D1"))
    spool(_delivery("wamid.D2"))
    assert whatsapp_spool.waiting() == 2
    assert whatsapp_spool.drain() == 2
    assert {"wamid.D1", "wamid.D2"} <= _stored()
    assert whatsapp_spool.waiting() == 0


def test_a_delivery_that_cannot_be_stored_stays_for_the_next_run(spool, monkeypatch):
    from app.api import webhooks
    from app.services import whatsapp_spool

    spool(_delivery("wamid.D3"))
    real = webhooks._store

    def down(payload):
        raise ConnectionError("database down")
    monkeypatch.setattr(webhooks, "_store", down)
    assert whatsapp_spool.drain() == 0
    assert whatsapp_spool.waiting() == 1 and "wamid.D3" not in _stored()
    monkeypatch.setattr(webhooks, "_store", real)  # the database is back
    assert whatsapp_spool.drain() == 1
    assert "wamid.D3" in _stored() and whatsapp_spool.waiting() == 0


def test_the_same_delivery_twice_is_stored_once(spool):
    from app.services import whatsapp_spool

    raw = _delivery("wamid.D4")
    spool(raw)
    spool(raw)  # collected twice (an unconfirmed pull)
    assert whatsapp_spool.drain() == 2
    from sqlalchemy import func, select

    from app.db import session_scope
    from app.models import Message
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Message).where(Message.external_id == "wamid.D4")) == 1


def test_a_corrupt_spool_file_is_set_aside_and_the_rest_still_stored(spool):
    from app.services import whatsapp_spool

    spool.folder.mkdir(parents=True, exist_ok=True)
    (spool.folder / "0_corrupt.json").write_bytes(b"{broken")
    spool(_delivery("wamid.D5"))
    assert whatsapp_spool.drain() == 1
    assert (spool.folder / "bad" / "0_corrupt.json").exists()
    assert "wamid.D5" in _stored()
