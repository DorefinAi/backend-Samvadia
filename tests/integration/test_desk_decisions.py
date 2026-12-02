"""Desk decisions: reject, hold, send back, duplicate and reopen, and how a decided story is found again.
Real API, migrations and Postgres. Nothing here approves (that publishes to the feed), and no FTP is touched."""
from datetime import datetime, timedelta, timezone

import pytest

from tests.integration.conftest import PASSWORD

NOW = datetime.now(timezone.utc)
ALL_ACTIONS = "approve,reject,hold,needs_more,duplicate,reopen"


@pytest.fixture(autouse=True)
def all_actions(monkeypatch):
    """These tests cover every decision; the desk runs with approve and reject only (DESK_ACTIONS, see
    test_desk_two_actions.py), the others switched on again here."""
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "desk_actions", ALL_ACTIONS)


@pytest.fixture
def desk(make_user):
    from fastapi.testclient import TestClient

    from app.main import app

    make_user("desk1", "assignment_desk", name="Asha Desk")
    client = TestClient(app)
    r = client.post("/auth/login", json={"username": "desk1", "password": PASSWORD})
    assert r.status_code == 200, r.text
    client.headers["X-CSRF"] = r.json()["csrf_token"]
    return client


def _story(slug="271126_CHURU_JUAA_AVB_SANJAY", conversation_key="conv-1", minutes_ago=10):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item

    at = NOW - timedelta(minutes=minutes_ago)
    with session_scope() as db:
        item = Item(org_id=get_settings().org_id, source="outlook", headline=slug, body="Story text.", slug=slug,
                    reporter_slug=slug, intake_state="on_ftp", review_state="pending",
                    conversation_key=conversation_key, received_at=at, last_message_at=at)
        db.add(item)
        db.flush()
        return str(item.id)


def _decisions(item_id):
    from sqlalchemy import text

    from app.db import session_scope
    with session_scope() as db:
        return db.execute(text("SELECT action, reject_reason, note, seconds_on_item, snapshot->>'review_state' "
                               "FROM decisions WHERE item_id = :i ORDER BY created_at, id"), {"i": item_id}).all()


# --- reject: what is refused ------------------------------------------------------------------

@pytest.mark.parametrize("body, status", [
    ({}, 422),                                # no reason
    ({"reason": "made_up"}, 422),             # not a reject_reasons code
    ({"reason": "other"}, 422),               # "other" needs a note
    ({"reason": "other", "note": "  "}, 422),  # a blank note is no note
])
def test_reject_needs_a_known_reason(desk, body, status):
    iid = _story()
    assert desk.post(f"/desk/items/{iid}/reject", json=body).status_code == status
    assert desk.get(f"/desk/items/{iid}").json()["item"]["review_state"] == "pending"
    assert _decisions(iid) == []


# --- reject: how the story is flagged ---------------------------------------------------------

def test_reject_flags_the_story_and_records_the_decision(desk):
    iid = _story()
    r = desk.post(f"/desk/items/{iid}/reject",
                  json={"reason": "not_newsworthy", "note": "Routine", "seconds_on_item": 42})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert (item["review_state"], item["reject_reason"], item["reject_note"]) == ("rejected", "not_newsworthy", "Routine")
    assert item["reviewed_by"] == "Asha Desk" and item["reviewed_at"]
    assert item["status"] == "rejected"  # what the reporter portal shows
    assert [(e["action"], e["by"], e["reject_reason"], e["note"]) for e in item["desk_events"]] == \
        [("reject", "Asha Desk", "not_newsworthy", "Routine")]
    # The label's input is the story as the desk saw it: still pending, no reject in it
    assert _decisions(iid) == [("reject", "not_newsworthy", "Routine", 42, "pending")]


@pytest.mark.parametrize("action, body", [
    ("reject", {"reason": "quality"}), ("approve", {}), ("hold", {}), ("send-back", {}),
])
def test_a_rejected_story_takes_no_other_decision(desk, action, body):
    iid = _story()
    desk.post(f"/desk/items/{iid}/reject", json={"reason": "unverified"})
    r = desk.post(f"/desk/items/{iid}/{action}", json=body)
    assert r.status_code == 409, r.text
    assert "rejected" in r.json()["detail"]
    assert len(_decisions(iid)) == 1


# --- finding a rejected story again ------------------------------------------------------------

def test_a_rejected_story_is_found_again(desk):
    iid = _story()
    other = _story(slug="271126_KOTA_ROAD_AV_RAM", conversation_key="conv-2")
    desk.post(f"/desk/items/{iid}/reject", json={"reason": "no_visuals"})

    everything = desk.get("/desk/items").json()
    assert {i["id"] for i in everything["items"]} == {iid, other}  # never hidden or deleted
    assert (everything["counts"]["rejected"], everything["counts"]["pending"]) == (1, 1)

    rejected = desk.get("/desk/items", params={"review_state": "rejected"}).json()
    assert [i["id"] for i in rejected["items"]] == [iid]
    assert [i["id"] for i in desk.get("/desk/items", params={"q": "CHURU_JUAA"}).json()["items"]] == [iid]

    full = desk.get("/desk/items", params={"review_state": "rejected", "full": "true"}).json()["items"][0]
    assert full["reviewed_by"] == "Asha Desk"
    assert [e["action"] for e in full["desk_events"]] == ["reject"]

    one = desk.get(f"/desk/items/{iid}").json()["item"]
    assert one["review_state"] == "rejected" and one["body"] == "Story text."


def test_reopen_brings_it_back_and_keeps_the_history(desk):
    iid = _story()
    desk.post(f"/desk/items/{iid}/reject", json={"reason": "other", "note": "Wrong district"})
    r = desk.post(f"/desk/items/{iid}/reopen", json={"note": "Checked again"})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert (item["review_state"], item["reject_reason"], item["reject_note"]) == ("pending", None, None)
    assert [(e["action"], e["note"]) for e in item["desk_events"]] == [("reject", "Wrong district"),
                                                                        ("reopen", "Checked again")]
    assert [d[0] for d in _decisions(iid)] == ["reject", "reopen"]
    # and it can be decided again
    assert desk.post(f"/desk/items/{iid}/reject", json={"reason": "too_late"}).status_code == 200


def test_reopen_refuses_a_pending_story(desk):
    iid = _story()
    assert desk.post(f"/desk/items/{iid}/reopen", json={}).status_code == 409


# --- the other parked states -------------------------------------------------------------------

def test_held_story_can_still_be_rejected(desk):
    iid = _story()
    assert desk.post(f"/desk/items/{iid}/hold", json={}).json()["item"]["review_state"] == "held"
    r = desk.post(f"/desk/items/{iid}/reject", json={"reason": "legal_risk"})
    assert r.status_code == 200 and r.json()["item"]["review_state"] == "rejected"
    assert [d[0] for d in _decisions(iid)] == ["hold", "reject"]


def test_sent_back_story_waits_for_the_reporter(desk):
    iid = _story()
    r = desk.post(f"/desk/items/{iid}/send-back", json={"note": "Send the bytes"})
    assert r.json()["item"]["review_state"] == "sent_back" and r.json()["item"]["reject_note"] == "Send the bytes"
    assert desk.post(f"/desk/items/{iid}/reopen", json={}).json()["item"]["review_state"] == "pending"
    # still undecided: a sent-back story can be rejected (or approved) without reopening it first
    desk.post(f"/desk/items/{iid}/send-back", json={"note": "Send the bytes"})
    assert desk.post(f"/desk/items/{iid}/reject", json={"reason": "quality"}).json()["item"]["review_state"] == "rejected"


def test_duplicate_points_at_the_original_and_can_be_reopened(desk):
    original = _story(slug="271126_CHURU_JUAA_AVB_SANJAY", conversation_key="a", minutes_ago=30)
    copy = _story(slug="271126_CHURU_JUAA_AVB_SANJAY2", conversation_key="b")
    r = desk.post(f"/desk/items/{copy}/duplicate", json={"duplicate_of": original})
    item = r.json()["item"]
    assert (item["review_state"], item["duplicate_of"], item["status"]) == ("duplicate", original, "rejected")
    assert item["desk_events"][0]["duplicate_of"] == original
    assert desk.get("/desk/items", params={"review_state": "duplicate"}).json()["items"][0]["id"] == copy
    reopened = desk.post(f"/desk/items/{copy}/reopen", json={}).json()["item"]
    assert (reopened["review_state"], reopened["duplicate_of"]) == ("pending", None)


# --- what does not leak, and what a late reply does ----------------------------------------------

def test_reporter_view_and_snapshot_carry_no_desk_names(desk):
    import uuid

    from app.db import session_scope
    from app.models import Decision, Item
    from app.serialize import item_out

    iid = _story()
    desk.post(f"/desk/items/{iid}/hold", json={"note": "internal: check with bureau"})
    desk.post(f"/desk/items/{iid}/reject", json={"reason": "unverified"})
    with session_scope() as db:
        reporter_view = item_out(db.get(Item, uuid.UUID(iid)), full=True)
        assert not {"reviewed_by", "reviewed_at", "desk_events"} & reporter_view.keys()
        snapshots = [d.snapshot for d in db.query(Decision).filter(Decision.item_id == uuid.UUID(iid))]
        assert all(not {"reviewed_by", "desk_events"} & s.keys() for s in snapshots)


def test_a_reply_after_reject_starts_a_new_story(desk):
    import uuid

    from app.db import session_scope
    from app.intake import _open_item
    from app.models import Item

    iid = _story(conversation_key="thread-9")
    with session_scope() as db:
        assert str(_open_item(db, "outlook", "thread-9", NOW).id) == iid  # pending: a reply joins it
    desk.post(f"/desk/items/{iid}/reject", json={"reason": "incomplete"})
    with session_scope() as db:
        assert _open_item(db, "outlook", "thread-9", NOW) is None  # rejected: the reply becomes a new story
        assert db.get(Item, uuid.UUID(iid)).review_state == "rejected"
