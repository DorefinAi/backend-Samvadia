"""Desk tag controls (brain phase 1, stage A2): the 7 tags with their sources on the story, editing and confirming
them through the existing PATCH (version check), the quick "tags are right" on reject, and the label saved with each
decision. No model is called: phase 1 has no AI run, so tags_shown stays false."""
import uuid

from tests.integration.test_desk_decisions import _story, desk  # noqa: F401  (desk is a fixture)


def _item(client, iid):
    return client.get(f"/desk/items/{iid}").json()["item"]


def _patch(client, iid, **fields):
    return client.patch(f"/desk/items/{iid}", json={"version": _item(client, iid)["version"], **fields})


def _decision(iid):
    from sqlalchemy import text

    from app.db import session_scope
    with session_scope() as db:
        return db.execute(text("SELECT final_tags, ai_run_id, tags_shown, tags_complete FROM decisions "
                               "WHERE item_id = :i ORDER BY created_at DESC LIMIT 1"), {"i": iid}).one()


def test_the_story_shows_every_tag_and_its_source(desk):  # noqa: F811
    tags = _item(desk, _story())["brain_tags"]
    assert set(tags) == {"reporter", "district", "beat", "event", "entities", "urgency", "sensitivity", "complete"}
    assert tags["beat"] == {"value": None, "source": None} and tags["complete"] is False


def test_an_edit_sets_the_value_and_makes_it_human(desk):  # noqa: F811
    iid = _story()
    r = _patch(desk, iid, beat="Crime", urgency="TODAY", sensitivity="VERIFY", entities=["Chomu police", " "],
               district_code="jpr", event_name="Chomu bus accident")
    assert r.status_code == 200, r.text
    tags = r.json()["item"]["brain_tags"]
    assert tags["beat"] == {"value": "Crime", "source": "human"}
    assert tags["entities"]["value"] == ["Chomu police"]
    assert tags["district"]["code"] == "JPR" and tags["district"]["source"] == "human"
    assert tags["event"]["name"] == "Chomu bus accident" and tags["event"]["source"] == "human"
    assert tags["complete"] is False  # reporter not confirmed yet
    r = _patch(desk, iid, confirm_tags=["reporter"])
    assert r.json()["item"]["brain_tags"]["complete"] is True


def test_bad_tag_values_are_refused(desk):  # noqa: F811
    iid = _story()
    for fields in ({"beat": "Human Interest"}, {"urgency": "NOW"}, {"sensitivity": "SECRET"},
                   {"entities": ["a", "b", "c", "d"]}, {"district_code": "XXX"}, {"event_id": str(uuid.uuid4())},
                   {"confirm_tags": ["colour"]}):
        assert _patch(desk, iid, **fields).status_code == 422, fields
    assert _item(desk, iid)["brain_tags"]["beat"]["source"] is None


def test_a_stale_version_is_refused(desk):  # noqa: F811
    iid = _story()
    version = _item(desk, iid)["version"]
    assert desk.patch(f"/desk/items/{iid}", json={"version": version, "beat": "Civic"}).status_code == 200
    assert desk.patch(f"/desk/items/{iid}", json={"version": version, "beat": "Crime"}).status_code == 409
    assert _item(desk, iid)["brain_tags"]["beat"]["value"] == "Civic"


def test_an_existing_event_is_reused(desk):  # noqa: F811
    a, b = _story(conversation_key="c-a"), _story(conversation_key="c-b")
    event = _patch(desk, a, event_name="Jaipur fire").json()["item"]["brain_tags"]["event"]
    tags = _patch(desk, b, event_id=event["id"]).json()["item"]["brain_tags"]
    assert tags["event"] == {"id": event["id"], "name": "Jaipur fire", "source": "human"}


def test_reject_with_tags_right_saves_a_complete_label(desk):  # noqa: F811
    iid = _story()
    _patch(desk, iid, beat="Accident", urgency="BREAKING", event_name="Chomu bus accident")
    r = desk.post(f"/desk/items/{iid}/reject", json={"reason": "not_newsworthy", "tags_confirmed": True})
    assert r.status_code == 200, r.text
    final, run_id, shown, done = _decision(iid)
    assert done is True and shown is False and run_id is None  # phase 1: no AI run, nothing shown
    assert final["beat"] == "Accident" and final["urgency"] == "BREAKING"
    assert final["event"]["name"] == "Chomu bus accident" and final["event"]["is_new"] is True
    assert set(final["sources"].values()) == {"human"}


def test_a_decision_without_confirmation_is_not_complete(desk):  # noqa: F811
    iid = _story()
    _patch(desk, iid, beat="Civic")
    desk.post(f"/desk/items/{iid}/reject", json={"reason": "quality"})
    final, _, shown, done = _decision(iid)
    assert done is False and shown is False and final["beat"] == "Civic" and final["sources"]["beat"] == "human"
