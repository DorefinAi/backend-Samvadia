"""The desk as the owner set it on 2 Dec 2026: approve (send to Octopus) and reject (with a reason) only.
A reject can be undone (24 Dec 2026). Hold, send back and duplicate are refused with 409 and left out of /desk/meta; a duplicate is rejected with
the reason "duplicate". Real API, migrations and Postgres."""
import pytest

from tests.integration.test_desk_decisions import _decisions, _story, desk  # noqa: F401  (desk is a fixture)


@pytest.mark.parametrize("path, body", [
    ("hold", {}), ("send-back", {"note": "more"}), ("duplicate", {"duplicate_of": None}),
])
def test_the_other_actions_are_switched_off(desk, path, body):  # noqa: F811
    iid = _story()
    if "duplicate_of" in body:
        body = {"duplicate_of": _story(conversation_key="other")}
    r = desk.post(f"/desk/items/{iid}/{path}", json=body)
    assert r.status_code == 409 and "switched off" in r.json()["detail"]
    assert desk.get(f"/desk/items/{iid}").json()["item"]["review_state"] == "pending"
    assert _decisions(iid) == []


def test_meta_lists_approve_reject_and_its_undo(desk):  # noqa: F811
    actions = [a["code"] for a in desk.get("/desk/meta").json()["actions"]]
    assert set(actions) == {"approve", "reject", "reopen"}


def test_a_duplicate_is_a_reject_with_the_duplicate_reason(desk):  # noqa: F811
    iid = _story()
    item = desk.post(f"/desk/items/{iid}/reject", json={"reason": "duplicate"}).json()["item"]
    assert (item["review_state"], item["reject_reason"]) == ("rejected", "duplicate")
    assert [d[:2] for d in _decisions(iid)] == [("reject", "duplicate")]
    back = desk.post(f"/desk/items/{iid}/reopen", json={})
    assert back.status_code == 200 and back.json()["item"]["review_state"] == "pending"
    assert desk.post(f"/desk/items/{iid}/reopen", json={}).status_code == 409  # nothing to undo


def test_a_story_left_held_or_sent_back_can_still_be_decided(desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Item

    held, sent = _story(conversation_key="h"), _story(conversation_key="s")
    with session_scope() as db:  # parked before the switch
        db.get(Item, held).review_state = "held"
        db.get(Item, sent).review_state = "sent_back"
    assert desk.post(f"/desk/items/{held}/reject", json={"reason": "quality"}).status_code == 200
    assert desk.post(f"/desk/items/{sent}/reject", json={"reason": "not_newsworthy"}).status_code == 200
