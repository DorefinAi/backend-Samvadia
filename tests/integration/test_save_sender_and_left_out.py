"""Owner, 24 Dec 2026: the desk saves who a chat is from; a file taken off a story in New story is not saved with it;
Re-fetch starts the footage search over."""
import uuid
from datetime import datetime, timedelta, timezone

from tests.integration.test_camera_ingest import _reporter, _story
from tests.integration.test_desk_decisions import desk  # noqa: F401
from tests.integration.conftest import PASSWORD
from tests.integration.test_upload_on_approve import _closed_story, _run, _state, local_ftp  # noqa: F401

PHONE = "919000001111"


def _client(make_user, username, role):
    from fastapi.testclient import TestClient

    from app.main import app
    make_user(username, role)
    client = TestClient(app)
    client.headers["X-CSRF"] = client.post("/auth/login", json={"username": username, "password": PASSWORD}).json()["csrf_token"]
    return client


def _save(client, iid, **body):
    return client.post("/desk/reporters/sender", json={"item_id": iid, **body})


NEW = {"name": "Nayi Reporter", "slug_code": "NAYI", "district_code": "DNP"}


def _get(desk, iid):  # noqa: F811
    return desk.get(f"/desk/items/{iid}").json()["item"]


def test_the_desk_saves_a_new_sender_and_their_waiting_stories_follow(make_user):
    client = _client(make_user, "desk1", "assignment_desk")
    at = datetime.now(timezone.utc)
    a = _story("one", at=at, key="a", sender_contact=PHONE)
    b = _story("two", at=at, key="b", sender_contact=PHONE)
    old = _story("old", at=at - timedelta(days=9), key="c", sender_contact=PHONE)
    other = _story("other", at=at, key="d", sender_contact="919000002222")
    r = _save(client, a, **NEW)
    assert r.status_code == 200, r.text
    assert r.json()["stories"] == 2 and r.json()["reporter"]["phones"] == [PHONE] and r.json()["reporter"]["district_code"] == "DNP"
    got = [_get(client, i) for i in (a, b, old, other)]
    assert [(i["reporter"] or {}).get("name") for i in got] == ["Nayi Reporter", "Nayi Reporter", None, None]
    assert got[0]["version"] == 2 and got[2]["version"] == 1  # a screen opened before is told it changed
    assert got[0]["district"]["code"] == "DNP" and got[0]["slug"] is None  # a slug only from the reporter or Generate
    from app.db import session_scope
    from app.intake import find_reporter
    with session_scope() as db:
        assert find_reporter(db, phone=PHONE).name == "Nayi Reporter"  # their next message is known
    again = _save(client, b, **{**NEW, "name": "Other Name"})
    assert again.status_code == 409 and "Nayi Reporter" in again.json()["detail"]


def test_the_desk_adds_to_a_saved_reporter_but_changes_nothing_else(make_user):
    from app.db import session_scope
    from app.models import Reporter, ReporterEmail, ReporterPhone
    client = _client(make_user, "desk1", "assignment_desk")
    rid = _reporter()
    with session_scope() as db:
        r = db.get(Reporter, rid)
        r.phone, r.district_code = "919000003333", "JPR"
        r.phones.append(ReporterPhone(phone="919000003333"))
        r.email = "kamal@example.com"
        r.emails.append(ReporterEmail(email="kamal@example.com"))
    at = datetime.now(timezone.utc)
    phone = _story("one", at=at, key="a", sender_contact=PHONE)
    r = _save(client, phone, reporter_id=str(rid), district_code="DNP", name="Changed", slug_code="CHANGED")
    assert r.status_code == 200, r.text
    got = r.json()["reporter"]
    bare = _reporter(name="Bina Zila")
    two = _story("two", at=at, key="b", sender_contact="919000005555")
    assert _save(client, two, reporter_id=str(bare)).status_code == 422  # no district anywhere
    assert _save(client, two, reporter_id=str(bare), district_code="DNP").json()["reporter"]["district_code"] == "DNP"
    assert got["phones"] == ["919000003333", PHONE] and got["emails"] == ["kamal@example.com"]
    assert (got["name"], got["district_code"], got["slug_code"]) == ("Kamal Kant Vyas", "JPR", "KAMAL")
    assert client.patch(f"/desk/reporters/{rid}", json={"name": "X"}).status_code == 403  # changing stays with admins


def test_the_desk_fills_in_a_missing_district_once(make_user):
    """Owner, 26 Dec 2026: the same button for a reporter saved without a district; any desk user picks it."""
    from app.db import session_scope
    from app.models import Item, Reporter, ReporterEmail, ReporterPhone
    client = _client(make_user, "desk1", "assignment_desk")
    rid = _reporter(name="Bina Zila")
    with session_scope() as db:
        r = db.get(Reporter, rid)
        r.district_code = r.city_code = None
        r.phone, r.email = PHONE, "bina@example.com"
        r.phones.append(ReporterPhone(phone=PHONE))
        r.emails.append(ReporterEmail(email="bina@example.com"))
    at = datetime.now(timezone.utc)
    a = _story("one", at=at, key="a", sender_contact=PHONE)
    mail = _story("two", at=at, key="b", sender_contact="bina@example.com")
    has_one = _story("three", at=at, key="c", sender_contact=PHONE)
    not_story = _story("four", at=at, key="d", sender_contact=PHONE)
    old = _story("five", at=at - timedelta(days=9), key="e", sender_contact=PHONE)
    with session_scope() as db:
        for iid in (a, mail, has_one, not_story, old):
            db.get(Item, uuid.UUID(iid)).reporter_id = rid
        db.get(Item, uuid.UUID(mail)).source = "outlook"
        db.get(Item, uuid.UUID(has_one)).district_code = "JPR"
        db.get(Item, uuid.UUID(not_story)).kind = "not_a_story"
    assert _save(client, a, **NEW).status_code == 409  # not as somebody new
    assert _save(client, a, reporter_id=str(_reporter(name="Koi Aur")), district_code="DNP").status_code == 409
    assert _save(client, a, reporter_id=str(rid)).status_code == 422  # still no district
    assert _save(_client(make_user, "chief1", "chief_editor"), a, reporter_id=str(rid), district_code="DNP").status_code == 403
    r = _save(client, a, reporter_id=str(rid), district_code="DNP", sub_district="Sikrai", name="Changed", slug_code="CHANGED")
    assert r.status_code == 200, r.text
    got = r.json()["reporter"]
    assert (got["name"], got["district_code"], got["sub_district"]) == ("Bina Zila", "DNP", "Sikrai")
    assert got["phones"] == [PHONE] and got["emails"] == ["bina@example.com"] and r.json()["stories"] == 2
    with session_scope() as db:
        assert [db.get(Item, uuid.UUID(i)).district_code for i in (a, mail, has_one, not_story, old)] == ["DNP", "DNP", "JPR", None, None]
        assert db.get(Item, uuid.UUID(not_story)).kind == "not_a_story"
    again = _save(client, a, reporter_id=str(rid), district_code="JPR")  # a saved district stays with the admins
    assert again.status_code == 409


def test_who_and_what_is_refused(make_user):
    from app.db import session_scope
    from app.models import Item, KnownNumber
    client = _client(make_user, "desk1", "assignment_desk")
    at = datetime.now(timezone.utc)
    iid = _story("one", at=at, key="a", sender_contact=PHONE)
    assert _save(_client(make_user, "chief1", "chief_editor"), iid, **NEW).status_code == 403
    assert _save(client, str(uuid.uuid4()), **NEW).status_code == 404
    assert _save(client, iid, **{**NEW, "name": " "}).status_code == 422
    assert _save(client, iid, **{**NEW, "district_code": None}).status_code == 422
    assert _save(client, iid, reporter_id=str(uuid.uuid4())).status_code == 422
    assert _save(client, iid, **{**NEW, "district_code": "X" * 9}).status_code == 422
    assert _save(client, _story("two", at=at, key="b"), **NEW).status_code == 422  # no number on the message
    with session_scope() as db:
        db.add(KnownNumber(phone=PHONE, name="Desk Phone", kind="desk"))
    r = _save(client, iid, **NEW)
    assert r.status_code == 409 and "Desk Phone" in r.json()["detail"]
    with session_scope() as db:
        mail = _story("three", at=at, key="m", sender_contact="New.One@Example.com")
        db.get(Item, uuid.UUID(mail)).source = "outlook"
    r = _save(client, mail, **NEW)
    assert r.status_code == 200 and r.json()["reporter"]["emails"] == ["new.one@example.com"] and r.json()["stories"] == 1


def _files(item_id, *names, state="in_storage"):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Media
    from app.services import storage
    ids = []
    with session_scope() as db:
        for name in names:
            key = f"t/{uuid.uuid4().hex}"
            path = storage.local_path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
            m = Media(item_id=uuid.UUID(item_id), source="whatsapp", original_name=name, content_type="video/mp4", kind="video",
                      state=state, storage_key=key)
            db.add(m)
            db.flush()
            ids.append(str(m.id))
    assert get_settings().storage_backend == "local"
    return ids


def test_a_file_taken_off_is_not_saved_and_can_be_put_back(local_ftp, desk, monkeypatch, tmp_path):  # noqa: F811
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Media
    monkeypatch.setattr(get_settings(), "storage_backend", "local")
    monkeypatch.setattr(get_settings(), "local_storage_dir", str(tmp_path / "store"))
    iid = _closed_story()
    keep, drop, back = _files(iid, "keep.mp4", "drop.mp4", "back.mp4")

    def left_out(*ids):
        return desk.put(f"/desk/items/{iid}/media/left-out", json={"media_ids": list(ids)})
    assert left_out(drop, back).status_code == 200
    r = left_out(drop)
    assert {m["original_name"]: m["left_out"] for m in r.json()["item"]["media"]} == {"keep.mp4": False, "drop.mp4": True, "back.mp4": False}
    assert left_out(str(uuid.uuid4())).status_code == 422
    assert desk.post(f"/desk/items/{iid}/approve", json={}).status_code == 200
    _run()
    state, _, folder = _state(iid)
    assert state == "on_ftp"
    assert sorted(p.name for p in (local_ftp / folder.strip("/")).iterdir()) == ["back.mp4", "keep.mp4"]
    with session_scope() as db:
        assert db.get(Media, uuid.UUID(drop)).state == "in_storage"  # still there, with its message
    assert left_out().status_code == 409  # decided


def test_the_desk_note_goes_when_the_sender_is_saved(desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Item, Job
    iid = _story("x", at=datetime.now(timezone.utc), sender_contact=PHONE)
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(iid))
        item.intake_state, item.intake_note = "needs_desk", "Unknown sender: pick a reporter to build the slug."
    assert _save(desk, iid, **NEW).status_code == 200
    with session_scope() as db:
        assert {"finalize_item", "check_duplicates"} & {j.type for j in db.query(Job)}
        from app.intake import finalize
        finalize(db, db.get(Item, uuid.UUID(iid)))
    assert _get(desk, iid)["intake_note"] is None


def test_a_decided_story_keeps_its_files_and_its_sender(desk, make_user):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    iid = _story("x", at=datetime.now(timezone.utc), sender_contact=PHONE)
    chief = _client(make_user, "chief1", "chief_editor")
    assert chief.put(f"/desk/items/{iid}/media/left-out", json={"media_ids": []}).status_code == 403
    with session_scope() as db:
        db.get(Item, uuid.UUID(iid)).review_state = "rejected"
    r = _save(desk, iid, **NEW)  # saved for the next messages; the decided story stays as it was
    assert r.status_code == 200 and r.json()["stories"] == 0
    assert _get(desk, iid)["reporter"] is None


def test_a_file_already_on_the_drive_stays(desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Media
    iid = _story("x", at=datetime.now(timezone.utc))
    with session_scope() as db:
        m = Media(item_id=uuid.UUID(iid), source="whatsapp", kind="video", state="on_ftp", original_name="a.mp4")
        db.add(m)
        db.flush()
        mid = str(m.id)
    assert desk.put(f"/desk/items/{iid}/media/left-out", json={"media_ids": [mid]}).status_code == 409


def test_refetch_starts_the_quick_looks_again(desk, monkeypatch):  # noqa: F811
    from app.api import desk as api
    from app.db import SessionLocal, session_scope
    from app.models import Item
    from app.services import footage
    at = datetime.now(timezone.utc)
    iid = _story("x", slug="241226_DNP_X_AV_RAM", at=at - timedelta(hours=2), kind="story", footage_status="waiting", district_code="DNP",
                 slug_key="x", reporter_slug="241226_DNP_X_AV_RAM")
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(iid))
        item.footage_wait_until = at + timedelta(hours=2)

    class Remote:
        def close(self):
            pass
    monkeypatch.setattr(api, "_connect", Remote)
    monkeypatch.setattr(footage, "compute", lambda lister, item: None)
    assert desk.post(f"/desk/items/{iid}/footage/recheck").status_code == 200
    with SessionLocal() as db:
        due = lambda m: [str(i) for i in footage.due_ids(db, datetime.now(timezone.utc) + timedelta(minutes=m))]  # noqa: E731
        assert due(1) == [] and due(3) == [iid]  # not 15
    assert desk.get("/desk/meta").json()["camera"] is False


def test_a_sub_district_is_optional_and_changes_neither_folder_nor_slug(make_user):
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Reporter
    client = _client(make_user, "desk1", "assignment_desk")
    at = datetime.now(timezone.utc)
    a = _story("one", at=at, key="a", sender_contact=PHONE)
    b = _story("two", at=at, key="b", sender_contact="919000005555")
    saved = _save(client, a, **NEW, sub_district="  Gora   Gaon ").json()["reporter"]
    assert (saved["sub_district"], saved["district_code"], saved["city_code"], saved["slug_code"]) == ("Gora Gaon", "DNP", "DNP", "NAYI")
    assert _get(client, a)["district"]["code"] == "DNP"
    plain = client.post("/desk/reporters", json={"name": "Bina Upkhand", "slug_code": "BINA", "district_code": "DNP"}).json()["reporter"]
    assert plain["sub_district"] is None
    added = client.post("/desk/reporters", json={"name": "Teesra Naam", "slug_code": "TEESRA", "district_code": "DNP", "sub_district": "Sikrai"})
    assert added.json()["reporter"]["sub_district"] == "Sikrai"
    bare = _reporter(name="Bina Zila")
    assert _save(client, b, reporter_id=str(bare), district_code="DNP", sub_district="Mahwa").json()["reporter"]["sub_district"] == "Mahwa"
    assert client.post("/desk/reporters", json={"name": "Lamba", "slug_code": "LAMBA", "district_code": "DNP", "sub_district": "x" * 81}).status_code == 422
    with session_scope() as db:
        assert db.scalar(select(Reporter.sub_district).where(Reporter.slug_code == "TEESRA")) == "Sikrai"


def test_only_an_admin_changes_a_saved_sub_district(make_user):
    desk_user = _client(make_user, "desk1", "assignment_desk")
    admin = _client(make_user, "admin1", "admin")
    made = admin.post("/desk/reporters", json={"name": "Teesra Naam", "slug_code": "TEESRA", "district_code": "DNP", "sub_district": "Sikrai"}).json()["reporter"]
    url = f"/desk/reporters/{made['id']}"
    iid = _story("one", at=datetime.now(timezone.utc), key="a", sender_contact=PHONE)
    kept = _save(desk_user, iid, reporter_id=made["id"], district_code="JPR", sub_district="Other").json()["reporter"]
    assert (kept["sub_district"], kept["district_code"]) == ("Sikrai", "DNP")
    assert desk_user.patch(url, json={"sub_district": "Other"}).status_code == 403
    assert admin.patch(url, json={"name": "Naya Naam"}).json()["reporter"]["sub_district"] == "Sikrai"  # not sent: stays
    assert admin.get("/desk/reporters", params={"q": "sikr"}).json()["reporters"][0]["id"] == made["id"]
    # another district: the place in the old one goes, unless a new one comes with it
    assert admin.patch(url, json={"district_code": "JPR"}).json()["reporter"]["sub_district"] is None
    moved = admin.patch(url, json={"district_code": "DNP", "sub_district": "Mahwa"}).json()["reporter"]
    assert (moved["sub_district"], moved["city_code"]) == ("Mahwa", "DNP")
    assert admin.patch(url, json={"sub_district": " "}).json()["reporter"]["sub_district"] is None


def test_the_desk_never_drops_or_replaces_a_saved_sub_district(make_user):
    from app.db import session_scope
    from app.models import Reporter
    client = _client(make_user, "desk1", "assignment_desk")
    bare = _reporter(name="Bina Zila")
    with session_scope() as db:
        db.get(Reporter, bare).sub_district = "Sikrai"
    iid = _story("one", at=datetime.now(timezone.utc), key="a", sender_contact=PHONE)
    got = _save(client, iid, reporter_id=str(bare), district_code="DNP", sub_district="Other").json()["reporter"]
    assert (got["district_code"], got["sub_district"]) == ("DNP", "Sikrai")
