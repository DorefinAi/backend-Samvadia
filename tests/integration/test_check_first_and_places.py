"""Owner, 24 Dec 2026: the desk is told before Octopus is (missing file, slug used before, slug of another district);
places inside Jhunjhunu; footage files taken off a story; the feed page shows the real feed."""
import logging
import uuid
from datetime import timedelta

import pytest

from tests.integration.conftest import PASSWORD
from tests.integration.test_desk_decisions import desk  # noqa: F401
from tests.integration.test_districts_only import _set, only  # noqa: F401
from tests.integration.test_save_on_newsroom_drive import _jaipur_story, drive  # noqa: F401
from tests.integration.test_upload_on_approve import _run, _state

pytestmark = pytest.mark.usefixtures("slug_date_always_trusted")


def _send(desk, iid, **body):  # noqa: F811
    return desk.post(f"/desk/items/{iid}/approve", json=body)


def _admin(make_user):
    from fastapi.testclient import TestClient

    from app.main import app
    make_user("boss1", "super_admin")
    client = TestClient(app)
    client.headers["X-CSRF"] = client.post("/auth/login", json={"username": "boss1", "password": PASSWORD}).json()["csrf_token"]
    return client


def _failed_file(iid):
    from app.db import session_scope
    from app.models import Item, Media
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(iid))
        db.add(Media(item_id=item.id, message_id=item.messages[0].id if item.messages else None, source="whatsapp", kind="video",
                     content_type="video/mp4", original_name="clip.mp4", state="failed", received_at=item.received_at))


def _codes(r):
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "check_first"
    return [p["code"] for p in r.json()["detail"]["problems"]]


def _review(desk, iid):  # noqa: F811
    return desk.get(f"/desk/items/{iid}").json()["item"]["review_state"]


def test_a_file_that_did_not_download_is_said_first(drive, desk, monkeypatch):  # noqa: F811
    iid = _jaipur_story(monkeypatch)
    _failed_file(iid)
    r = _send(desk, iid, confirmed=[])
    assert _codes(r) == ["files_failed"] and _review(desk, iid) == "pending"
    assert _codes(_send(desk, iid, confirmed=["same_slug"])) == ["files_failed"]  # another warning's yes is not this one's
    assert _send(desk, iid, confirmed=["files_failed"]).status_code == 200


def test_an_older_desk_is_not_asked(drive, desk, monkeypatch):  # noqa: F811
    iid = _jaipur_story(monkeypatch)
    _failed_file(iid)
    assert _send(desk, iid).status_code == 200


def test_a_slug_that_went_before_is_said_until_that_story_is_withdrawn(drive, desk, monkeypatch, make_user):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    iid = _jaipur_story(monkeypatch)
    with session_scope() as db:
        mine = db.get(Item, uuid.UUID(iid))
        twin = Item(org_id=mine.org_id, source="whatsapp", headline="Pehli khabar", body="x", sender_name="A", kind="story",
                    sender_contact="919000000009", slug=mine.slug.lower(), district_code="JPR", intake_state="ready",
                    review_state="pending", conversation_key="twin", received_at=mine.received_at, last_message_at=mine.received_at)
        db.add(twin)
        db.flush()
        tid = str(twin.id)
    assert _send(desk, tid, confirmed=[]).status_code == 200  # the first one: nothing went before
    refused = _send(desk, iid, confirmed=["same_slug"])  # sent the same day: no yes gets past it (owner, 25 Dec 2026)
    assert refused.status_code == 409 and "Pehli khabar" in refused.json()["detail"] and _review(desk, iid) == "pending"
    with session_scope() as db:  # sent the day before instead
        sent = db.get(Item, uuid.UUID(tid))
        sent.reviewed_at = sent.reviewed_at - timedelta(days=1)
    r = _send(desk, iid, confirmed=[])
    assert _codes(r) == ["same_slug"] and "Pehli khabar" in r.json()["detail"]["message"]
    assert _admin(make_user).post(f"/desk/items/{tid}/kill").status_code == 200
    assert _send(desk, iid, confirmed=[]).status_code == 200


def test_a_withdrawn_story_leaves_its_slug_free_the_same_day(drive, desk, monkeypatch, make_user):  # noqa: F811
    first = _jaipur_story(monkeypatch)
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        one = db.get(Item, uuid.UUID(first))
        two = Item(org_id=one.org_id, source="whatsapp", headline="Doosri", body="x", sender_name="A", kind="story",
                   sender_contact="919000000008", slug=one.slug, district_code="JPR", intake_state="ready",
                   review_state="pending", conversation_key="two", received_at=one.received_at, last_message_at=one.received_at)
        db.add(two)
        db.flush()
        second = str(two.id)
    assert _send(desk, second).status_code == 200
    assert _send(desk, first).status_code == 409  # an older desk, that asks nothing first, is refused too
    assert _admin(make_user).post(f"/desk/items/{second}/kill").status_code == 200
    assert _send(desk, first).status_code == 200


def test_a_location_outside_the_folders_district_is_said_and_the_folder_wins(drive, desk, monkeypatch):  # noqa: F811
    iid = _jaipur_story(monkeypatch)
    _set(iid, city_code="KOT")
    r = _send(desk, iid, confirmed=[])
    assert "location_district" in _codes(r)
    assert _send(desk, iid, confirmed=_codes(r)).status_code == 200
    from app.db import session_scope
    from app.models import Item
    from app.stories import location_for
    with session_scope() as db:
        assert location_for(db, db.get(Item, uuid.UUID(iid)))[0] == "JPR"


def test_a_slug_of_another_district_is_said(drive, desk, monkeypatch):  # noqa: F811
    iid = _jaipur_story(monkeypatch)
    _set(iid, slug="031226_KOT_COACHING_AV_X")
    r = _send(desk, iid, confirmed=[])
    assert _codes(r) == ["slug_district"] and "Kota" in r.json()["detail"]["message"] and "Jaipur" in r.json()["detail"]["message"]


def _jhunjhunu(drive):  # noqa: F811
    from app.services import footage
    footage.clear_cache()  # the top of the drive as another test's drive had it
    (drive / "Jhunjhunu" / "Jhunjhunu" / "2026" / "DECEMBER_2026" / "031226").mkdir(parents=True)
    (drive / "Jhunjhunu" / "CHIRAWA" / "021226_jjn_crw_x_av").mkdir(parents=True)


def test_a_story_is_saved_in_the_place_picked(drive, desk, monkeypatch):  # noqa: F811
    _jhunjhunu(drive)
    listed = {d["code"]: d["places"] for d in desk.get("/desk/districts").json()["districts"]}
    assert {"folder": "CHIRAWA", "name": "Chirawa"} in listed["JJN"] and listed["JPR"] == []
    iid = _jaipur_story(monkeypatch)
    _set(iid, slug="031226_JJN_BLAST_AV_X")
    assert _send(desk, iid, district_code="JPR", place="CHIRAWA").status_code == 422  # not Jaipur's
    r = _send(desk, iid, district_code="JJN", place="PILANI")
    assert r.status_code == 409 and "PILANI" in r.json()["detail"]["message"]  # not on this drive
    assert _review(desk, iid) == "pending"
    assert _send(desk, iid, district_code="JJN", place="chirawa", confirmed=[]).status_code == 200
    _run()
    assert _state(iid)[2] == "/Jhunjhunu/CHIRAWA/031226_JJN_BLAST_AV_X"
    assert (drive / "Jhunjhunu" / "CHIRAWA" / "031226_JJN_BLAST_AV_X").is_dir()


def test_without_a_place_jhunjhunu_is_saved_as_before(drive, desk, monkeypatch):  # noqa: F811
    _jhunjhunu(drive)
    iid = _jaipur_story(monkeypatch)
    _set(iid, slug="031226_JJN_BLAST_AV_X")
    assert _send(desk, iid, district_code="JJN").status_code == 200
    _run()
    assert _state(iid)[2] == "/Jhunjhunu/Jhunjhunu/2026/DECEMBER_2026/031226/031226_JJN_BLAST_AV_X"


def test_footage_files_taken_off_are_only_noted(drive, desk, monkeypatch):  # noqa: F811
    folder = drive / "JAIPUR" / "DEC" / "031226" / "GAS"
    folder.mkdir(parents=True)
    for n in ("1.mp4", "2.mp4"):
        (folder / n).write_bytes(b"x")
    iid = _jaipur_story(monkeypatch)
    path = "/JAIPUR/DEC/031226/GAS"
    _set(iid, footage_status="manual", footage_path=path, footage_files=[{"name": "1.mp4", "size": 1}, {"name": "2.mp4", "size": 1}])
    put = lambda **b: desk.put(f"/desk/items/{iid}/footage/left-out", json=b)  # noqa: E731
    r = put(path=path, names=["2.mp4"])
    assert r.status_code == 200, r.text
    assert r.json()["item"]["footage"]["left_out"] == ["2.mp4"] and len(r.json()["item"]["footage"]["files"]) == 2
    assert put(path="/JAIPUR/DEC/031226/OTHER", names=[]).status_code == 409
    assert sorted(p.name for p in folder.iterdir()) == ["1.mp4", "2.mp4"]  # the drive is untouched
    assert put(path=path, names=["2.mp4", "not there.mp4", "x\x00y"]).json()["item"]["footage"]["left_out"] == ["2.mp4"]  # only files of the folder
    _set(iid, footage_path="/JAIPUR/DEC/031226/OTHER")
    assert "left_out" not in desk.get(f"/desk/items/{iid}").json()["item"]["footage"]  # another folder: nothing is off
    _set(iid, footage_path=path)
    assert "left_out" not in put(path=path, names=[]).json()["item"]["footage"]
    _set(iid, review_state="approved")
    assert put(path=path, names=["2.mp4"]).status_code == 409


def test_the_feed_page_is_the_real_feed(drive, desk, monkeypatch, make_user):  # noqa: F811
    iid = _jaipur_story(monkeypatch)
    _send(desk, iid)
    _run()
    boss = _admin(make_user)
    assert desk.get("/desk/feed-now").status_code == 403
    now = boss.get("/desk/feed-now").json()
    slug = desk.get(f"/desk/items/{iid}").json()["item"]["slug"]
    assert now["count"] == 1 and slug in now["xml"] and "/feed/" not in now["xml"]
    assert now["stories"][0]["in_feed"] and now["stories"][0]["headline"]
    make_user("admin1", "admin")
    from fastapi.testclient import TestClient

    from app.main import app
    admin = TestClient(app)
    admin.post("/auth/login", json={"username": "admin1", "password": PASSWORD})
    theirs = admin.get("/desk/feed-now").json()
    assert theirs["xml"] is None and theirs["count"] == 1  # the raw document is for super admins
    space = boss.get("/desk/drive").json()
    assert space["connected"] and 0 < space["free_bytes"] <= space["total_bytes"]


def test_only_refused_requests_are_logged():
    from app.opslog import _routine_request
    def line(status, name="httpx"):
        return logging.LogRecord(name, logging.INFO, "", 0, 'HTTP Request: %s %s "%s %d %s"', ("GET", "http://x", "HTTP/1.1", status, ""), None)
    assert _routine_request(line(200)) and _routine_request(line(304))
    assert not _routine_request(line(500)) and not _routine_request(line(401)) and not _routine_request(line(200, "intake"))


def test_the_live_stream_can_start_a_little_earlier(desk):  # noqa: F811
    from datetime import timedelta

    from app.api.events import _before, _fetch
    from app.db import session_scope
    from app.jobs import now
    from app.models import Event
    with session_scope() as db:
        db.add(Event(app="desk", type="old", payload={}, created_at=now() - timedelta(minutes=5)))
        db.flush()
        db.add(Event(app="desk", type="new", payload={}, created_at=now() - timedelta(seconds=5)))
    assert "new" in (got := [r["type"] for r in _fetch("desk", _before(30))]) and "old" not in got


def test_the_first_replay_is_not_cut_short(desk, monkeypatch):  # noqa: F811
    import asyncio

    from app.api import events
    from app.db import session_scope
    from app.models import Event
    monkeypatch.setattr(events, "FETCH_MAX", 2)
    with session_scope() as db:
        for n in range(5):
            db.add(Event(app="desk", type=f"burst{n}", payload={}))
            db.flush()

    class Request:
        headers = {}
        cookies = dict(desk.cookies)

        async def is_disconnected(self):
            return True

    async def read():
        return "".join([part async for part in (await events.stream(Request(), app="desk", recent=30)).body_iterator])
    monkeypatch.setattr(events, "load_caller", lambda db, request: type("C", (), {"can": lambda *a: True, "can_open": lambda *a: True, "reporter": None})())
    text = asyncio.run(read())
    assert all(text.count(f"event: burst{n}\n") == 1 for n in range(5))


def test_a_place_that_was_missing_does_not_block_the_next_try(drive, desk, monkeypatch):  # noqa: F811
    _jhunjhunu(drive)
    iid = _jaipur_story(monkeypatch)
    _set(iid, slug="031226_JJN_BLAST_AV_X")
    assert _send(desk, iid, district_code="JJN", place="CHIRAWA").status_code == 200
    _set(iid, intake_state="ftp_failed", place_folder="PILANI")
    assert desk.post(f"/desk/items/{iid}/district", json={"code": "JJN"}).status_code == 200
    _run()
    assert _state(iid)[2] == "/Jhunjhunu/Jhunjhunu/2026/DECEMBER_2026/031226/031226_JJN_BLAST_AV_X"


def test_a_place_is_kept_only_when_files_are_saved(drive, desk, monkeypatch):  # noqa: F811
    _jhunjhunu(drive)
    iid = _jaipur_story(monkeypatch)
    _set(iid, slug="031226_JJN_BLAST_AV_X", ftp_folder="/Jhunjhunu/HERE")
    assert _send(desk, iid, district_code="JJN", place="CHIRAWA").status_code == 200
    assert desk.get(f"/desk/items/{iid}").json()["item"].get("place_folder") is None
