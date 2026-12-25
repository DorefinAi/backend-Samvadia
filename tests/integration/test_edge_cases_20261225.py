"""Owner, 25 Dec 2026: "No footage" stays, the message a reply answers is shown, nothing is cut at 40,000 characters, and a
reporter is in the list once."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.integration.test_camera_ingest import _story
from tests.integration.test_desk_decisions import desk  # noqa: F401
from tests.integration.test_desk_new_story import _create, _form, _reporter
from tests.integration.test_save_sender_and_left_out import NEW, _client, _get
from tests.integration.test_upload_on_approve import local_ftp  # noqa: F401


def _row(iid):
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(iid))
        return item.footage_status, item.footage_path


def _put(desk, iid, **body):  # noqa: F811
    return desk.put(f"/desk/items/{iid}/footage", json={"version": _get(desk, iid)["version"], **body})


def test_no_footage_is_kept_until_the_desk_looks_again(desk, local_ftp):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    from app.services import footage
    iid = _create(desk, _form(_reporter(), no_footage=True))["item"]["id"]
    assert _row(iid) == ("none", None)
    with session_scope() as db:  # another slug or district does not start the search again
        footage.start(db.get(Item, uuid.UUID(iid)))
    assert _row(iid) == ("none", None)
    r = _put(desk, iid, path=None)
    assert r.status_code == 200 and _row(iid)[0] != "none"
    r = _put(desk, iid, path=None, none=True)
    assert r.status_code == 200 and r.json()["item"]["footage"]["status"] == "none"
    r = desk.post(f"/desk/items/{iid}/footage/recheck")  # Re-fetch takes it back
    assert r.status_code in (200, 502) and _row(iid)[0] != "none"


def test_a_long_story_is_kept_whole_and_one_over_the_limit_says_by_how_much(desk, local_ftp):  # noqa: F811
    iid = _create(desk, _form(_reporter(), body="ख" * 40000))["item"]["id"]
    assert len(_get(desk, iid)["body"]) == 40000
    r = desk.patch(f"/desk/items/{iid}", json={"version": _get(desk, iid)["version"], "body": "ख" * 40012})
    assert r.status_code == 422 and "12 over" in r.json()["detail"] and len(_get(desk, iid)["body"]) == 40000


@pytest.mark.parametrize("name", ["nayi reporter", "NAYIREPORTER", " Nayi  Reporter "])
def test_a_reporter_is_in_the_list_once_for_the_admin_too(make_user, name):
    boss = _client(make_user, "boss9", "super_admin")
    assert boss.post("/desk/reporters", json=NEW).status_code == 200
    r = boss.post("/desk/reporters", json={**NEW, "name": name, "slug_code": "OTHER"})
    assert r.status_code == 409 and "already in the reporter list" in r.json()["detail"]


def test_a_rename_never_makes_a_second_reporter_of_one_name(make_user):
    boss = _client(make_user, "boss9", "super_admin")
    assert boss.post("/desk/reporters", json=NEW).status_code == 200
    other = boss.post("/desk/reporters", json={**NEW, "name": "Doosra", "slug_code": "DOOSRA"}).json()["reporter"]["id"]
    assert boss.patch(f"/desk/reporters/{other}", json={"name": "nayi reporter"}).status_code == 409
    assert boss.patch(f"/desk/reporters/{other}", json={"name": "DOOSRA"}).status_code == 200


def test_a_reply_carries_the_message_it_answers_and_joins_nothing(desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Item, Message
    at = datetime.now(timezone.utc)
    first = _story("Pehli khabar", at=at - timedelta(minutes=9), key="q1")
    reply = _story("Uski byte", at=at, key="q2")
    lost = _story("Kisi aur ka jawab", at=at, key="q3")
    with session_scope() as db:
        for iid, text, wamid, context in ((first, "Pehli khabar", "wamid.A", None), (reply, "Uski byte", "wamid.B", {"id": "wamid.A"}),
                                          (lost, "Kisi aur ka jawab", "wamid.C", {"id": "wamid.GONE"})):
            item = db.get(Item, uuid.UUID(iid))
            for m in list(item.messages):
                db.delete(m)
            db.flush()
            db.add(Message(item_id=item.id, source="whatsapp", external_id=wamid, text=text, sender_contact="919000000001",
                           received_at=item.received_at, raw={"context": context} if context else {}))
    got = {i: _get(desk, i)["messages"][0]["reply_to"] for i in (first, reply, lost)}
    assert got[first] is None and got[lost] == {}
    assert got[reply]["text"] == "Pehli khabar" and got[reply]["item_id"] == first
    listed = {i["id"]: i for i in desk.get("/desk/items?full=true&limit=50&kind=all").json()["items"]}
    if reply in listed:
        assert listed[reply]["messages"][0]["reply_to"]["text"] == "Pehli khabar"
