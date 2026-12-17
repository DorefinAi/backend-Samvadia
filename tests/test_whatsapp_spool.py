"""The WhatsApp spool: atomic writes, and a poison delivery or a database outage never blocking or losing the rest."""
import json

import pytest

from app.config import get_settings
from app.services import whatsapp_spool as sp


@pytest.fixture()
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "whatsapp_spool_dir", str(tmp_path))
    sp._tries.clear()
    return tmp_path


def _spool(folder, names):
    for n in names:
        (folder / n).write_text(json.dumps({"id": n}))


def test_spool_writes_whole_files_in_arrival_order(folder):
    a = sp.spool(b'{"n": 1}')
    b = sp.spool(b'{"n": 1}')  # the same delivery twice in one tick: two files, never one overwritten
    assert a != b and sorted(folder.glob("*.json")) == [a, b]
    assert not list(folder.glob("*.tmp")) and json.loads(a.read_text()) == {"n": 1}


def test_a_poison_delivery_is_set_aside_and_does_not_block_the_rest(folder, monkeypatch):
    import app.api.webhooks as W
    stored = []

    def fake(payload):
        if payload["id"] == "1_poison.json":
            raise RuntimeError("boom")
        stored.append(payload["id"])
    monkeypatch.setattr(W, "_store", fake)
    _spool(folder, ["1_poison.json", "2_a.json", "3_b.json"])
    for i in range(sp._MAX_TRIES - 1):  # a good delivery arrives each round, so the poison one is the delivery, not the DB
        sp.drain()
        _spool(folder, [f"9_new{i}.json"])
    sp.drain()
    assert stored[:2] == ["2_a.json", "3_b.json"] and len(stored) == 2 + sp._MAX_TRIES - 1
    assert (folder / "bad" / "1_poison.json").exists()
    assert not (folder / "1_poison.json").exists()


def test_a_database_outage_keeps_every_delivery(folder, monkeypatch):
    import app.api.webhooks as W

    def down(payload):
        raise RuntimeError("db down")
    monkeypatch.setattr(W, "_store", down)
    _spool(folder, ["1_a.json", "2_b.json", "3_c.json", "4_d.json"])
    for _ in range(sp._MAX_TRIES + 5):
        assert sp.drain() == 0
    assert len(list(folder.glob("*.json"))) == 4 and not (folder / "bad").exists()
