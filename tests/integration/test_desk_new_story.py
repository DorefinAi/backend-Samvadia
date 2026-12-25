"""The "+ New story" form and its file uploads (owner, 19 Dec 2026): POST /desk/items, the chunked desk uploads
(/desk/items/{id}/uploads, /desk/uploads/...), GET /desk/footage/search with no story. Real API, migrations and
Postgres; no FTP is reached (story saves go to a local folder, FTP listings are faked)."""
import hashlib
import io
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)
from tests.integration.test_upload_on_approve import _run, local_ftp  # noqa: F401


@pytest.fixture
def storage_dir(tmp_path, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "storage_backend", "local")
    monkeypatch.setattr(get_settings(), "local_storage_dir", str(tmp_path / "storage"))
    return tmp_path / "storage"


@pytest.fixture
def small_parts(monkeypatch):
    """Parts of 10 bytes, so a file of a few parts is a few bytes."""
    from app.services import desk_uploads
    monkeypatch.setattr(desk_uploads, "PART_SIZE", 10)
    return 10


def _reporter(code="RAM", city="JPR", active=True, phone="919800001111"):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Reporter
    with session_scope() as db:
        r = Reporter(org_id=get_settings().org_id, name=code.title(), slug_code=code, city_code=city,
                     district_code="JPR", phone=phone, active=active)
        db.add(r)
        db.flush()
        return str(r.id)


def _form(reporter_id, **over):
    body = {"client_id": str(uuid.uuid4()), "reporter_id": reporter_id, "headline": "Chomu bus accident",
            "body": "Three hurt when a bus overturned near Chomu.", "district_code": None, "category": None,
            "priority": "normal", "slug": "221226_JPR_BUS_HADSA_AV_RAM", "footage_path": None}
    body.update(over)
    return body


def _create(desk, body, status=201):  # noqa: F811
    r = desk.post("/desk/items", json=body)
    assert r.status_code == status, r.text
    return r.json()


def _count(model, **where):
    from app.db import session_scope
    with session_scope() as db:
        q = select(func.count()).select_from(model)
        for k, v in where.items():
            q = q.where(getattr(model, k) == v)
        return db.scalar(q)


# --- POST /desk/items ------------------------------------------------------------------------------------------

def test_a_new_story_is_made_with_its_slug_and_waits_for_approve(desk, local_ftp):  # noqa: F811
    from app.db import session_scope
    from app.models import Audit, Event, Item
    rid = _reporter()
    form = _form(rid)
    out = _create(desk, form)
    item = out["item"]
    assert item["source"] == "desk" and item["kind"] == "story" and item["review_state"] == "pending"
    assert item["intake_state"] == "ready" and item["slug"] and item["slug"].endswith("_RAM")
    assert item["headline"] == "Chomu bus accident" and item["body"].startswith("Three hurt")
    assert item["reporter"]["id"] == rid and item["sender_name"] == "Ram"
    assert "unread_count" in item and "duplicates" in item and "media" in item  # as GET /desk/items/{id}
    assert desk.get(f"/desk/items/{item['id']}").json()["item"]["slug"] == item["slug"]
    with session_scope() as db:
        row = db.get(Item, uuid.UUID(item["id"]))
        assert row.conversation_key == f"desk:{form['client_id']}" and row.received_at is not None
        audit = db.scalars(select(Audit).where(Audit.action == "item.create")).all()
        assert [a.target_id for a in audit] == [item["id"]] and audit[0].actor_id is not None
        types = [e.type for e in db.scalars(select(Event).where(Event.app == "desk"))]
        assert "item.created" in types

    r = desk.post(f"/desk/items/{item['id']}/approve", json={})  # FTP_UPLOAD_ON=approve: ready for Approve
    assert r.status_code == 200, r.text


def test_the_same_client_id_returns_the_same_story(desk, local_ftp):  # noqa: F811
    from app.models import Item
    rid = _reporter()
    form = _form(rid)
    first = _create(desk, form)["item"]
    again = _create(desk, {**form, "headline": "changed"}, status=200)["item"]
    assert again["id"] == first["id"] and again["headline"] == first["headline"]
    assert _count(Item, source="desk") == 1


def test_two_forms_with_one_client_id_at_once_make_one_story(desk, local_ftp, monkeypatch):  # noqa: F811
    """The second request passed the first look before the first one committed: the unique index stops its insert,
    and it answers 200 with the first one's story."""
    from app.api import desk as desk_api
    from app.models import Item
    rid = _reporter()
    form = _form(rid)
    first = _create(desk, form)["item"]
    real, calls = desk_api._desk_story, []

    def not_yet(db, client_id):  # the first look misses it, as if the other request had not committed yet
        calls.append(1)
        return None if len(calls) == 1 else real(db, client_id)
    monkeypatch.setattr(desk_api, "_desk_story", not_yet)
    again = _create(desk, form, status=200)["item"]
    assert again["id"] == first["id"] and len(calls) == 2 and _count(Item, source="desk") == 1


def test_an_unknown_or_inactive_reporter_is_a_404(desk, local_ftp):  # noqa: F811
    assert desk.post("/desk/items", json=_form(str(uuid.uuid4()))).status_code == 404
    gone = _reporter(code="OLD", phone="919800009999", active=False)
    r = desk.post("/desk/items", json=_form(gone))
    assert r.status_code == 404 and r.json()["detail"] == "Reporter not found."


@pytest.mark.parametrize("field,value,says", [
    ("headline", "   ", "Type a headline."),
    ("headline", "x" * 161, "at most 160"),
    pytest.param("body", "x" * 40003, "3 over the limit", id="body-too-long"),
    ("category", "Gossip", "category must be one of"),
    ("priority", "urgent", "priority must be one of"),
    ("slug", "??", "Slug is required"),
    ("district_code", "ZZZ", "Unknown district ZZZ"),
])
def test_bad_fields_are_a_422_with_a_sentence(desk, local_ftp, field, value, says):  # noqa: F811
    from app.models import Item
    r = desk.post("/desk/items", json=_form(_reporter(), **{field: value}))
    assert r.status_code == 422 and isinstance(r.json()["detail"], str) and says in r.json()["detail"], r.text
    assert _count(Item) == 0


def test_a_typed_slug_is_kept_and_district_category_priority_are_set(desk, local_ftp):  # noqa: F811
    rid = _reporter()
    item = _create(desk, _form(rid, slug="191226_BUN_BUS_HADSA_AV_RAM", district_code="bun", category="Accident",
                               priority="breaking"))["item"]
    assert (item["slug"], item["slug_edited"], item["intake_state"]) == ("191226_BUN_BUS_HADSA_AV_RAM", True, "ready")
    assert (item["district"]["code"], item["category"], item["priority"]) == ("BUN", "Accident", "breaking")
    assert item["district_decided"] is True  # the desk's pick: never overwritten by the rules


def test_a_story_without_a_slug_waits_for_the_desk_and_no_slug_is_made(desk, local_ftp):  # noqa: F811
    item = _create(desk, _form(_reporter(), slug=None))["item"]
    assert item["slug"] is None and item["intake_state"] == "needs_desk" and item["intake_note"] is None
    r = desk.post(f"/desk/items/{item['id']}/approve", json={})
    assert r.status_code == 409 and "no slug yet" in r.text


def test_a_footage_folder_is_picked_like_put_footage(desk, local_ftp, monkeypatch):  # noqa: F811
    from app.api import desk as desk_api
    from app.db import session_scope
    from app.models import Item, Location
    from app.services import footage

    with session_scope() as db:
        top = db.get(Location, "JPR").ftp_folder
    folder = f"/{top.strip('/')}/DEC/191226/BUS"
    seen = []

    class Remote:
        def close(self):
            pass
    monkeypatch.setattr(desk_api, "_connect", lambda: Remote())
    monkeypatch.setattr(footage, "files_at", lambda lister, path: seen.append(path) or footage.Match(
        path, "manual", [{"name": "a.mp4", "size": 7, "modified": None}], 7))
    item = _create(desk, _form(_reporter(), footage_path=folder))["item"]
    assert item["footage"]["status"] == "manual" and item["footage"]["path"] == folder and seen == [folder]

    r = desk.post("/desk/items", json=_form(_reporter(code="SITA", phone="919800002222"), footage_path="/elsewhere"))
    assert r.status_code == 422 and "inside a district folder" in r.json()["detail"]
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Item)) == 1  # nothing made for the wrong path


# --- uploads ---------------------------------------------------------------------------------------------------

def _start(desk, item_id, name="clip.mts", size=25, content_type="application/octet-stream", status=201):  # noqa: F811
    r = desk.post(f"/desk/items/{item_id}/uploads", json={"filename": name, "size": size,
                                                          "content_type": content_type})
    assert r.status_code == status, r.text
    return r.json()


def _put(desk, upload_id, n, data, status=200):  # noqa: F811
    r = desk.put(f"/desk/uploads/{upload_id}/parts/{n}", content=data,
                 headers={"Content-Type": "application/octet-stream"})
    assert r.status_code == status, r.text
    return r.json()


def test_a_file_in_parts_becomes_a_file_of_the_story(desk, local_ftp, storage_dir, small_parts):  # noqa: F811
    from app.db import session_scope
    from app.models import Job, Media
    from app.services import desk_uploads, storage
    item = _create(desk, _form(_reporter()))["item"]
    data = bytes(range(25))
    up = _start(desk, item["id"], size=len(data))
    assert up == {"upload_id": up["upload_id"], "part_size": 10, "parts": 3, "parts_done": []}
    uid = up["upload_id"]

    assert _put(desk, uid, 3, data[20:]) == {"n": 3}  # any order
    _put(desk, uid, 1, data[:10])
    _put(desk, uid, 1, data[:10])  # again: fine
    _put(desk, uid, 2, data[10:19], status=422)  # one byte short: not kept
    _put(desk, uid, 4, b"x", status=422)  # no such part
    state = desk.get(f"/desk/uploads/{uid}").json()
    assert state["parts_done"] == [1, 3] and state["state"] == "uploading" and state["parts"] == 3

    r = desk.post(f"/desk/uploads/{uid}/complete")
    assert r.status_code == 409 and r.json()["missing"] == [2] and r.json()["detail"]["missing"] == [2]

    _put(desk, uid, 2, data[10:20])
    r = desk.post(f"/desk/uploads/{uid}/complete")
    assert r.status_code == 200, r.text
    media_id = r.json()["media_id"]
    assert desk.post(f"/desk/uploads/{uid}/complete").json() == {"media_id": media_id}  # twice: the same file
    assert desk.get(f"/desk/uploads/{uid}").json()["state"] == "done"
    assert not desk_uploads.folder(uid).exists()  # parts gone

    with session_scope() as db:
        m = db.get(Media, uuid.UUID(media_id))
        assert (m.state, m.source, m.original_name, m.size_bytes) == ("in_storage", "desk", "clip.mts", 25)
        assert m.content_type == "video/mp2t" and m.kind == "video"  # from the ending, not octet-stream
        assert m.sha256 == hashlib.sha256(data).hexdigest() and str(m.item_id) == item["id"]
        assert storage.local_path(m.storage_key).read_bytes() == data
        jobs = db.scalars(select(Job).where(Job.type == "desk_media_previews")).all()
        assert [(j.queue, j.payload["media_id"]) for j in jobs] == [("previews", media_id)]
    shown = desk.get(f"/desk/items/{item['id']}").json()["item"]["media"]
    assert [x["id"] for x in shown] == [media_id]


def test_uploads_are_checked_before_they_start(desk, local_ftp, storage_dir, monkeypatch):  # noqa: F811
    from app.config import get_settings
    item = _create(desk, _form(_reporter()))["item"]
    r = desk.post(f"/desk/items/{item['id']}/uploads", json={"filename": "notes.docm", "size": 10})
    assert r.status_code == 415 and "not a photo, video, audio file or document" in r.json()["detail"]
    monkeypatch.setattr(get_settings(), "max_upload_mb", 1)
    r = desk.post(f"/desk/items/{item['id']}/uploads", json={"filename": "a.mp4", "size": 2 * 1024 * 1024})
    assert r.status_code == 413 and "over 1 MB" in r.json()["detail"]
    assert desk.post(f"/desk/items/{item['id']}/uploads", json={"filename": "a.mp4", "size": 0}).status_code == 422
    assert desk.post(f"/desk/items/{uuid.uuid4()}/uploads", json={"filename": "a.mp4", "size": 5}).status_code == 404
    assert desk.post(f"/desk/items/{item['id']}/reject", json={"reason": "quality"}).status_code == 200
    r = desk.post(f"/desk/items/{item['id']}/uploads", json={"filename": "a.mp4", "size": 5})
    assert r.status_code == 409 and "only before the desk decides" in r.json()["detail"]


def test_a_cancelled_upload_removes_its_parts(desk, local_ftp, storage_dir, small_parts):  # noqa: F811
    from app.services import desk_uploads
    item = _create(desk, _form(_reporter()))["item"]
    uid = _start(desk, item["id"], name="a.jpg", size=15, content_type="image/jpeg")["upload_id"]
    _put(desk, uid, 1, b"0123456789")
    assert desk_uploads.part_path(uid, 1).is_file()
    r = desk.delete(f"/desk/uploads/{uid}")
    assert r.status_code == 200 and r.json() == {"upload_id": uid, "state": "cancelled"}
    assert not desk_uploads.folder(uid).exists()
    assert desk.delete(f"/desk/uploads/{uid}").status_code == 200  # again: fine
    _put(desk, uid, 2, b"01234", status=409)
    assert desk.post(f"/desk/uploads/{uid}/complete").status_code == 409
    assert desk.get(f"/desk/uploads/{uid}").json()["state"] == "cancelled"
    assert desk.get(f"/desk/uploads/{uuid.uuid4()}").status_code == 404


def test_a_file_completed_after_approve_still_reaches_the_story_folder(desk, local_ftp, storage_dir,  # noqa: F811
                                                                       small_parts):
    from app.db import session_scope
    from app.models import Item, Media
    item = _create(desk, _form(_reporter()))["item"]
    early = _start(desk, item["id"], name="early.jpg", size=4, content_type="image/jpeg")["upload_id"]
    late = _start(desk, item["id"], name="late.jpg", size=4, content_type="image/jpeg")["upload_id"]
    _put(desk, early, 1, b"AAAA")
    _put(desk, late, 1, b"BBBB")
    assert desk.post(f"/desk/uploads/{early}/complete").status_code == 200
    assert desk.post(f"/desk/items/{item['id']}/approve", json={}).status_code == 200
    _run()  # the approved story is saved: early.jpg only
    with session_scope() as db:
        assert db.get(Item, uuid.UUID(item["id"])).intake_state == "on_ftp"
    r = desk.post(f"/desk/uploads/{late}/complete")  # started before Approve, finished after it
    assert r.status_code == 200, r.text
    with session_scope() as db:
        row = db.get(Item, uuid.UUID(item["id"]))
        assert row.intake_state == "collecting"  # its other files were saved: this one goes too
        folder = row.slug
    _run("default")  # finalize: the approved story uploads again
    _run()
    with session_scope() as db:
        row = db.get(Item, uuid.UUID(item["id"]))
        states = {m.original_name: m.state for m in db.scalars(select(Media).where(Media.item_id == row.id))}
    assert row.intake_state == "on_ftp" and states == {"early.jpg": "on_ftp", "late.jpg": "on_ftp"}
    assert (local_ftp / "Vartamaan_DND" / folder / "late.jpg").read_bytes() == b"BBBB"


def test_a_file_started_and_completed_while_the_upload_runs_is_taken_by_it(desk, local_ftp, storage_dir,  # noqa: F811
                                                                            small_parts):
    """Approved and not yet in the feed: a new file is still taken (review fix 1), and completed while the story is
    "uploading" the upload saves it with the others (tasks._ftp_upload also retries for files landing mid-write)."""
    from app.db import session_scope
    from app.models import Item, Media
    item = _create(desk, _form(_reporter()))["item"]
    assert desk.post(f"/desk/items/{item['id']}/approve", json={}).status_code == 200
    uid = _start(desk, item["id"], name="b.jpg", size=4, content_type="image/jpeg")["upload_id"]
    _put(desk, uid, 1, b"DDDD")
    assert desk.post(f"/desk/uploads/{uid}/complete").status_code == 200
    with session_scope() as db:
        assert db.get(Item, uuid.UUID(item["id"])).intake_state == "uploading"  # left to the running upload
    _run()
    with session_scope() as db:
        row = db.get(Item, uuid.UUID(item["id"]))
        states = [m.state for m in db.scalars(select(Media).where(Media.item_id == row.id))]
    assert row.intake_state == "on_ftp" and states == ["on_ftp"]
    # now in the feed: no new file starts
    assert "in the feed already" in _start(desk, item["id"], name="c.jpg", size=3, status=409)["detail"]


def test_a_file_completed_after_a_merge_joins_the_merged_story(desk, local_ftp, storage_dir, small_parts):  # noqa: F811
    from app.db import session_scope
    from app.models import Media
    rid = _reporter()
    a = _create(desk, _form(rid, headline="first"))["item"]
    b = _create(desk, _form(rid, headline="second"))["item"]
    uid = _start(desk, b["id"], name="b.jpg", size=4, content_type="image/jpeg")["upload_id"]
    _put(desk, uid, 1, b"CCCC")
    versions = {i: desk.get(f"/desk/items/{i}").json()["item"]["version"] for i in (a["id"], b["id"])}
    r = desk.post("/desk/items/merge", json={"items": [{"id": i, "version": v} for i, v in versions.items()]})
    assert r.status_code == 200, r.text
    media_id = desk.post(f"/desk/uploads/{uid}/complete").json()["media_id"]
    with session_scope() as db:
        m = db.get(Media, uuid.UUID(media_id))
        assert str(m.item_id) == a["id"] and str(m.origin_item_id) == b["id"]  # an un-merge gives it back to b


def test_a_stale_upload_is_cleaned_up_by_the_hourly_job(desk, local_ftp, storage_dir, small_parts):  # noqa: F811
    from sqlalchemy import update

    from app.db import session_scope
    from app.jobs import now
    from app.models import DeskUpload
    from app.services import desk_uploads
    from app.tasks import cleanup
    item = _create(desk, _form(_reporter()))["item"]
    old = _start(desk, item["id"], name="a.jpg", size=15, content_type="image/jpeg")["upload_id"]
    fresh = _start(desk, item["id"], name="b.jpg", size=15, content_type="image/jpeg")["upload_id"]
    _put(desk, old, 1, b"0123456789")
    _put(desk, fresh, 1, b"0123456789")
    with session_scope() as db:
        db.execute(update(DeskUpload).where(DeskUpload.id == uuid.UUID(old))
                   .values(updated_at=now() - timedelta(days=2)))
    with session_scope() as db:
        cleanup(db, {})
    assert desk.get(f"/desk/uploads/{old}").json()["state"] == "cancelled" and not desk_uploads.folder(old).exists()
    assert desk.get(f"/desk/uploads/{fresh}").json()["state"] == "uploading"
    assert desk_uploads.part_path(fresh, 1).is_file()


def test_the_preview_job_makes_a_thumbnail_of_a_desk_photo(desk, local_ftp, storage_dir):  # noqa: F811
    from PIL import Image

    from app.db import session_scope
    from app.models import Media
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (200, 30, 30)).save(buf, "JPEG")
    data = buf.getvalue()
    item = _create(desk, _form(_reporter()))["item"]
    uid = _start(desk, item["id"], name="photo.jpg", size=len(data), content_type="image/jpeg")["upload_id"]
    _put(desk, uid, 1, data)
    media_id = desk.post(f"/desk/uploads/{uid}/complete").json()["media_id"]
    _run("previews")
    with session_scope() as db:
        m = db.get(Media, uuid.UUID(media_id))
        assert m.thumb_key and (m.width, m.height) == (64, 48)


# --- GET /desk/footage/search ------------------------------------------------------------------------------------

def test_the_new_story_footage_search_needs_a_district_and_answers_like_the_story_search(desk, monkeypatch):  # noqa: F811
    from datetime import datetime, timezone

    from app.api import desk as desk_api
    from app.services import footage_search
    from app.services.ftp import Entry
    monkeypatch.setattr(desk_api, "_connect", lambda: pytest.fail("the FTP was reached"))
    asked = {}

    def search(lister, district, *, dates, query, hint):
        asked.update(district=district.code, dates=dates, query=query, hint=hint, ttl=lister.ttl)
        return [("/JAIPUR/DEC/191226/BUS", Entry("BUS", True, 0, datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)))], 1
    monkeypatch.setattr(footage_search, "search", search)

    assert desk.get("/desk/footage/search").status_code == 422
    assert desk.get("/desk/footage/search", params={"district": "JPR", "days": 8}).status_code == 422
    r = desk.get("/desk/footage/search", params={"district": "jpr", "q": "bus", "days": 2, "fresh": "true"})
    assert r.status_code == 200, r.text
    assert r.json() == {"district": "JPR", "days": 2, "total": 1, "results": [
        {"name": "BUS", "path": "/JAIPUR/DEC/191226/BUS", "dir": True, "size": 0, "modified": "2026-12-19T06:00:00Z"}]}
    assert asked["district"] == "JPR" and asked["query"] == "bus" and asked["hint"] == "" and asked["ttl"] == 0
    assert len(asked["dates"]) == 5  # today, two days either side
