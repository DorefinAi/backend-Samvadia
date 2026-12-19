"""The desk clubs WhatsApp messages by hand (owner, 19 Dec 2026): with WHATSAPP_MERGE_SECONDS=0 every message is its
own story, and a merge fills an empty headline and builds a missing slug from the merged text. Real API, migrations and
Postgres."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)
from tests.integration.test_merge import _audit, _get, _merge, _reporter, _story
from tests.integration.test_upload_on_approve import _run, local_ftp  # noqa: F401

pytestmark = pytest.mark.usefixtures("slug_date_always_trusted")

NOW = datetime.now(timezone.utc)


# --- merge: headline and slug ----------------------------------------------------------------------------------

def test_an_empty_headline_takes_the_first_headline_of_the_merged_stories_and_unmerge_gives_it_back(desk):  # noqa: F811
    rid = _reporter()
    photo = _story("", minutes_ago=30, reporter_id=rid, headline="")  # a photo-only first message
    blank = _story("", minutes_ago=25, reporter_id=rid, headline="")
    text = _story("बस पलटी, पांच घायल", minutes_ago=20, reporter_id=rid, headline="चौमूं में बस पलटी")
    later = _story("अस्पताल में भर्ती", minutes_ago=10, reporter_id=rid, headline="घायल अस्पताल में")
    item = _merge(desk, later, text, blank, photo)["item"]
    assert item["id"] == photo and item["headline"] == "चौमूं में बस पलटी"  # the first non-empty, in time order
    [(_, before, after)] = _audit("item.merge")
    assert before["headline"] == "" and after["headline"] == "चौमूं में बस पलटी"

    r = desk.post(f"/desk/items/{photo}/unmerge", json={"version": item["version"]})
    assert r.status_code == 200, r.text
    assert r.json()["item"]["headline"] == ""  # its own, empty one, back


def test_a_headline_the_target_has_is_kept(desk):  # noqa: F811
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid, headline="पहली खबर")
    b = _story("two", minutes_ago=20, reporter_id=rid, headline="दूसरी खबर")
    assert _merge(desk, a, b)["item"]["headline"] == "पहली खबर"


def test_a_target_without_a_slug_gets_one_built_from_the_merged_text(desk, local_ftp):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    rid = _reporter()
    photo = _story("", minutes_ago=30, reporter_id=rid, headline="", slug=None, intake_state="needs_desk")
    text = _story("Chomu bus accident, five hurt", minutes_ago=20, reporter_id=rid, headline="Chomu bus accident")
    item = _merge(desk, photo, text)["item"]
    assert item["slug"] is None
    _run("default")  # finalize, as for any story
    with session_scope() as db:
        row = db.get(Item, uuid.UUID(photo))
        assert row.slug and row.slug.endswith("_RAM") and "BUS" in row.slug and row.intake_state == "ready"
        version = row.version
    [(_, _, after)] = _audit("item.merge")
    assert after["slug_built"] is True

    r = desk.post(f"/desk/items/{photo}/unmerge", json={"version": version})
    assert r.status_code == 200, r.text
    assert r.json()["item"]["slug"] is None and r.json()["item"]["intake_state"] == "needs_desk"
    _run("default")  # built again from its own (empty) text: parked for the desk, as before the merge
    with session_scope() as db:
        row = db.get(Item, uuid.UUID(photo))
        assert row.slug is None and row.intake_state == "needs_desk" and row.intake_note


def test_a_slug_the_target_has_is_kept_by_a_merge(desk):  # noqa: F811
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid, slug="081226_JPR_BUS_HADSA_AV_RAM")
    b = _story("two", minutes_ago=20, reporter_id=rid, slug="081226_JPR_DOOSRI_AV_RAM")
    assert _merge(desk, a, b)["item"]["slug"] == "081226_JPR_BUS_HADSA_AV_RAM"
    assert _audit("item.merge")[0][2]["slug_built"] is False
    assert _get(desk, a)["slug"] == "081226_JPR_BUS_HADSA_AV_RAM"


# --- WHATSAPP_MERGE_SECONDS=0 ------------------------------------------------------------------------------------

def _delivery(*messages):
    msgs = [{"id": mid, "from": sender, "timestamp": str(int(at.timestamp())), "type": "text", "text": {"body": text}}
            for mid, sender, at, text in messages]
    return {"entry": [{"changes": [{"value": {"contacts": [], "messages": msgs}}]}]}


def _whatsapp_items():
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        return db.scalar(select(func.count()).select_from(Item).where(Item.source == "whatsapp"))


@pytest.mark.parametrize("window,stories", [(0, 3), (300, 1)])
def test_with_a_zero_window_every_whatsapp_message_is_its_own_story(monkeypatch, window, stories):
    from app.api import webhooks
    from app.config import get_settings
    from app.db import session_scope
    from app.jobs import now
    from app.models import Item, Job
    monkeypatch.setattr(get_settings(), "whatsapp_merge_seconds", window)
    sender = "919800003333"
    start = NOW - timedelta(seconds=30)
    webhooks._store(_delivery(("wamid.Z1", sender, start, "पहली खबर जयपुर")))
    webhooks._store(_delivery(("wamid.Z2", sender, start + timedelta(seconds=4), "दूसरी खबर")))
    webhooks._store(_delivery(("wamid.Z3", sender, start + timedelta(seconds=9), "तीसरी खबर")))
    assert _whatsapp_items() == stories
    with session_scope() as db:
        jobs = db.scalars(select(Job).where(Job.type == "finalize_item")).all()
        if window == 0:  # each story closes at once: nothing waits for a window
            assert len({j.payload["item_id"] for j in jobs}) == 3
            assert all(j.run_after <= now() + timedelta(seconds=1) for j in jobs)
            heads = sorted(i.headline for i in db.scalars(select(Item).where(Item.source == "whatsapp")))
            assert heads == ["तीसरी खबर", "दूसरी खबर", "पहली खबर जयपुर"]
    if window == 0:
        _run("default")
        with session_scope() as db:
            states = {i.intake_state for i in db.scalars(select(Item).where(Item.source == "whatsapp"))}
        assert "collecting" not in states  # every one closed: on the desk, to be clubbed by hand


def test_with_a_zero_window_the_finalize_delay_is_zero():
    from types import SimpleNamespace

    from app.api.webhooks import finalize_delay
    from app.config import get_settings
    s = get_settings()
    keep = s.whatsapp_merge_seconds
    try:
        s.whatsapp_merge_seconds = 0
        item = SimpleNamespace(received_at=NOW - timedelta(seconds=2), created_at=NOW - timedelta(seconds=1))
        assert finalize_delay(item, at=NOW) == 0.0
    finally:
        s.whatsapp_merge_seconds = keep


def test_zero_is_an_accepted_setting(monkeypatch):
    from app.config import Settings
    monkeypatch.setenv("WHATSAPP_MERGE_SECONDS", "0")
    assert Settings().whatsapp_merge_seconds == 0
