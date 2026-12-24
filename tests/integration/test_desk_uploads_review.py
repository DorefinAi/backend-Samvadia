"""Review fixes for the desk's file uploads (owner, 19 Dec 2026): which stories take a file, part PUTs that hold no
database connection and are capped, Complete with no lock held during the join, disk limits, the content type, the
migration's refusal, un-merge of a headline typed after a merge, and WHATSAPP_MERGE_SECONDS=0 by default."""
import asyncio
import os
import uuid
from collections import namedtuple
from datetime import timedelta

import pytest
from sqlalchemy import select, text, update

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)
from tests.integration.test_desk_new_story import (_create, _form, _put, _reporter, _start, small_parts,  # noqa: F401
                                                   storage_dir)
from tests.integration.test_upload_on_approve import local_ftp  # noqa: F401

Usage = namedtuple("Usage", "total used free")


def _upload_row(uid):
    from app.db import session_scope
    from app.models import DeskUpload
    with session_scope() as db:
        u = db.get(DeskUpload, uuid.UUID(uid))
        db.expunge(u)
        return u


def _ready_upload(desk, item_id, data=b"0123456789ABCDE", name="a.mp4"):  # noqa: F811
    uid = _start(desk, item_id, name=name, size=len(data), content_type="video/mp4")["upload_id"]
    for n in range(0, len(data), 10):
        _put(desk, uid, n // 10 + 1, data[n:n + 10])
    return uid


# --- 1. which story takes a file -------------------------------------------------------------------------------

def test_a_merged_story_s_file_goes_to_the_story_it_was_merged_into(desk, local_ftp, storage_dir, small_parts):  # noqa: F811
    from app.db import session_scope
    from app.models import Media
    rid = _reporter()
    a = _create(desk, _form(rid, headline="first"))["item"]
    b = _create(desk, _form(rid, headline="second"))["item"]
    versions = {i: desk.get(f"/desk/items/{i}").json()["item"]["version"] for i in (a["id"], b["id"])}
    assert desk.post("/desk/items/merge", json={"items": [{"id": i, "version": v} for i, v in versions.items()]}
                     ).status_code == 200
    uid = _ready_upload(desk, b["id"])  # started on the merged story: accepted
    media_id = desk.post(f"/desk/uploads/{uid}/complete").json()["media_id"]
    with session_scope() as db:
        m = db.get(Media, uuid.UUID(media_id))
        assert (str(m.item_id), str(m.origin_item_id)) == (a["id"], b["id"])


@pytest.mark.parametrize("decided", ["rejected", "duplicate"])
def test_complete_refuses_a_story_rejected_or_made_a_duplicate_since_the_start(desk, local_ftp, storage_dir,  # noqa: F811
                                                                               small_parts, decided):
    from app.db import session_scope
    from app.models import Item, Media
    from app.services import desk_uploads
    item = _create(desk, _form(_reporter()))["item"]
    uid = _ready_upload(desk, item["id"])
    with session_scope() as db:  # decided meanwhile (the duplicate action is switched off on the desk today)
        db.get(Item, uuid.UUID(item["id"])).review_state = decided
    r = desk.post(f"/desk/uploads/{uid}/complete")
    assert r.status_code == 409 and "so the file was not added" in r.json()["detail"]
    assert _upload_row(uid).state == "cancelled" and not desk_uploads.folder(uid).exists()
    with session_scope() as db:
        assert db.scalar(select(Media.id).where(Media.item_id == uuid.UUID(item["id"]))) is None
    assert desk.post(f"/desk/items/{item['id']}/uploads", json={"filename": "a.mp4", "size": 5}).status_code == 409


# --- 2. part PUTs ----------------------------------------------------------------------------------------------

def test_a_part_streams_with_no_database_connection_held(desk, local_ftp, storage_dir, small_parts,  # noqa: F811
                                                         monkeypatch):
    import app.db
    from app.api import desk as desk_api
    item = _create(desk, _form(_reporter()))["item"]
    uid = _start(desk, item["id"], name="a.mp4", size=10, content_type="video/mp4")["upload_id"]
    real, held = desk_api._stream_part, []

    async def watch(chunks, writer, stall):
        held.append(app.db.engine.pool.checkedout())
        await real(chunks, writer, stall)
    monkeypatch.setattr(desk_api, "_stream_part", watch)
    _put(desk, uid, 1, b"0123456789")
    assert held == [0]


def test_too_many_parts_at_once_is_a_503_with_retry_after_that_the_browser_can_read(desk, local_ftp, storage_dir,  # noqa: F811
                                                                                    small_parts):
    from app.api import desk as desk_api
    from app.config import get_settings
    item = _create(desk, _form(_reporter()))["item"]
    uid = _start(desk, item["id"], name="a.mp4", size=10, content_type="video/mp4")["upload_id"]
    origin = get_settings().cors_origin_list[0]
    others = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    try:
        for o in others:
            assert desk_api._take_part_slot(o)
        r = desk.put(f"/desk/uploads/{uid}/parts/1", content=b"0123456789", headers={"Origin": origin})
        assert r.status_code == 503 and r.json()["detail"] == "Busy, try again." and r.headers["Retry-After"] == "5"
        assert "retry-after" in r.headers["access-control-expose-headers"].lower()  # a cross-origin XHR sees it
    finally:
        for o in others:
            desk_api._free_part_slot(o)
    _put(desk, uid, 1, b"0123456789")  # a place is free again
    assert desk_api._parts_running == {}


def test_two_parts_per_person_three_in_all():
    from app.api import desk as desk_api
    me, you = uuid.uuid4(), uuid.uuid4()
    try:
        assert desk_api._take_part_slot(me) and desk_api._take_part_slot(me)
        assert not desk_api._take_part_slot(me)
        assert desk_api._take_part_slot(you)
        assert not desk_api._take_part_slot(uuid.uuid4())
    finally:
        for _ in range(2):
            desk_api._free_part_slot(me)
        desk_api._free_part_slot(you)
    assert desk_api._parts_running == {}


def test_a_part_that_stops_arriving_is_dropped(tmp_path, monkeypatch):
    from app.api import desk as desk_api
    from app.config import get_settings
    from app.models import DeskUpload
    from app.services import desk_uploads
    monkeypatch.setattr(get_settings(), "local_storage_dir", str(tmp_path))
    upload = DeskUpload(id=uuid.uuid4(), size_bytes=10, part_size=10, parts=1, parts_done=[])

    async def slow():
        yield b"01234"
        await asyncio.sleep(5)
        yield b"56789"
    writer = desk_uploads.PartWriter(upload, 1)
    with pytest.raises(desk_api.PartStalled):
        asyncio.run(desk_api._stream_part(slow(), writer, 0.2))
    writer.close()
    assert not desk_uploads.part_path(upload.id, 1).exists() and list(desk_uploads.folder(upload.id).iterdir()) == []


def test_a_stalled_part_answers_408(desk, local_ftp, storage_dir, small_parts, monkeypatch):  # noqa: F811
    from app.api import desk as desk_api
    item = _create(desk, _form(_reporter()))["item"]
    uid = _start(desk, item["id"], name="a.mp4", size=10, content_type="video/mp4")["upload_id"]

    async def stalled(chunks, writer, stall):
        raise desk_api.PartStalled
    monkeypatch.setattr(desk_api, "_stream_part", stalled)
    r = desk.put(f"/desk/uploads/{uid}/parts/1", content=b"0123456789")
    assert r.status_code == 408 and "stopped arriving" in r.json()["detail"]
    assert desk_api._parts_running == {}


def test_a_part_needs_sign_in_and_csrf(desk, local_ftp, storage_dir, small_parts):  # noqa: F811
    from fastapi.testclient import TestClient

    from app.main import app
    item = _create(desk, _form(_reporter()))["item"]
    uid = _start(desk, item["id"], name="a.mp4", size=10, content_type="video/mp4")["upload_id"]
    assert TestClient(app).put(f"/desk/uploads/{uid}/parts/1", content=b"0123456789").status_code == 401
    csrf = desk.headers.pop("X-CSRF")
    try:
        assert desk.put(f"/desk/uploads/{uid}/parts/1", content=b"0123456789").status_code == 403
    finally:
        desk.headers["X-CSRF"] = csrf


# --- 3. complete: no lock held during the join -----------------------------------------------------------------

def test_complete_holds_no_lock_while_joining_and_a_second_complete_gets_202(desk, local_ftp, storage_dir,  # noqa: F811
                                                                             small_parts, monkeypatch):
    from app.db import session_scope
    from app.services import desk_uploads
    item = _create(desk, _form(_reporter()))["item"]
    uid = _ready_upload(desk, item["id"])
    real, seen = desk_uploads.join, {}

    def join(upload, key, content_type):
        with session_scope() as db:  # the row is free: another session locks it at once
            row = db.execute(text("SELECT state, storage_key FROM desk_uploads WHERE id = :id FOR UPDATE NOWAIT"),
                             {"id": uid}).one()
            seen["row"] = (row.state, row.storage_key == key)
        seen["second"] = desk.post(f"/desk/uploads/{uid}/complete")
        seen["get"] = desk.get(f"/desk/uploads/{uid}").json()
        return real(upload, key, content_type)
    monkeypatch.setattr(desk_uploads, "join", join)
    r = desk.post(f"/desk/uploads/{uid}/complete")
    assert r.status_code == 200, r.text
    assert seen["row"] == ("joining", True)
    assert seen["get"]["state"] == "joining" and seen["get"]["media_id"] is None
    assert seen["second"].status_code == 202
    assert seen["second"].json() == {"upload_id": uid, "state": "joining", "media_id": None}
    done = desk.get(f"/desk/uploads/{uid}").json()
    assert done["state"] == "done" and done["media_id"] == r.json()["media_id"]
    assert _upload_row(uid).storage_key is None


def test_a_failed_join_can_be_completed_again(desk, local_ftp, storage_dir, small_parts, monkeypatch):  # noqa: F811
    from app.services import desk_uploads
    item = _create(desk, _form(_reporter()))["item"]
    uid = _ready_upload(desk, item["id"])
    real = desk_uploads.join

    def broken(upload, key, content_type):
        raise OSError("disk went away")
    monkeypatch.setattr(desk_uploads, "join", broken)
    r = desk.post(f"/desk/uploads/{uid}/complete")
    assert r.status_code == 503 and "Try Complete again" in r.json()["detail"]
    row = _upload_row(uid)
    assert (row.state, row.storage_key, sorted(row.parts_done)) == ("uploading", None, [1, 2])
    monkeypatch.setattr(desk_uploads, "join", real)
    assert desk.post(f"/desk/uploads/{uid}/complete").status_code == 200


def test_the_cleanup_resets_a_dead_join_and_deletes_its_half_stored_file(desk, local_ftp, storage_dir,  # noqa: F811
                                                                         small_parts):
    from app.db import session_scope
    from app.jobs import now
    from app.models import DeskUpload
    from app.services import storage
    from app.tasks import cleanup
    item = _create(desk, _form(_reporter()))["item"]
    uid = _ready_upload(desk, item["id"])
    key = f"items/{item['id']}/{uuid.uuid4()}"
    half = storage.local_path(key)
    half.parent.mkdir(parents=True, exist_ok=True)
    half.write_bytes(b"half")
    with session_scope() as db:  # a join that began 40 minutes ago and whose process died
        db.execute(update(DeskUpload).where(DeskUpload.id == uuid.UUID(uid)).values(
            state="joining", storage_key=key, updated_at=now() - timedelta(minutes=40)))
    with session_scope() as db:
        cleanup(db, {})
    row = _upload_row(uid)
    assert (row.state, row.storage_key, sorted(row.parts_done)) == ("uploading", None, [1, 2])
    assert not half.exists()
    assert desk.post(f"/desk/uploads/{uid}/complete").status_code == 200


def test_a_file_being_joined_cannot_be_cancelled_or_changed(desk, local_ftp, storage_dir, small_parts):  # noqa: F811
    from app.db import session_scope
    from app.models import DeskUpload
    item = _create(desk, _form(_reporter()))["item"]
    uid = _ready_upload(desk, item["id"])
    with session_scope() as db:
        db.execute(update(DeskUpload).where(DeskUpload.id == uuid.UUID(uid)).values(state="joining"))
    assert desk.delete(f"/desk/uploads/{uid}").status_code == 409
    _put(desk, uid, 1, b"0123456789", status=409)


# --- 4. disk limits --------------------------------------------------------------------------------------------

def test_five_open_uploads_per_person_then_429(desk, local_ftp, storage_dir):  # noqa: F811
    item = _create(desk, _form(_reporter()))["item"]
    for n in range(5):
        _start(desk, item["id"], name=f"{n}.mp4", size=5)
    r = desk.post(f"/desk/items/{item['id']}/uploads", json={"filename": "6.mp4", "size": 5})
    assert r.status_code == 429 and "already sending 5 files" in r.json()["detail"]


def test_twenty_open_uploads_in_all_then_429(desk, local_ftp, storage_dir):  # noqa: F811
    from app.db import session_scope
    from app.models import DeskUpload
    item = _create(desk, _form(_reporter()))["item"]
    with session_scope() as db:
        for n in range(20):
            db.add(DeskUpload(item_id=uuid.UUID(item["id"]), created_by=None, filename=f"{n}.mp4", size_bytes=5,
                              part_size=10, parts=1, state="joining" if n % 2 else "uploading"))
    r = desk.post(f"/desk/items/{item['id']}/uploads", json={"filename": "x.mp4", "size": 5})
    assert r.status_code == 429 and "20 files are being sent" in r.json()["detail"]


def test_announced_bytes_over_the_cap_then_429(desk, local_ftp, storage_dir, monkeypatch):  # noqa: F811
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "desk_upload_open_gb", 1 / 1024)  # 1 MB
    item = _create(desk, _form(_reporter()))["item"]
    _start(desk, item["id"], name="a.mp4", size=700 * 1024)
    r = desk.post(f"/desk/items/{item['id']}/uploads", json={"filename": "b.mp4", "size": 400 * 1024})
    assert r.status_code == 429 and "allowed at once" in r.json()["detail"]


def test_low_disk_is_a_507_at_start_and_at_complete(desk, local_ftp, storage_dir, small_parts, monkeypatch):  # noqa: F811
    from app.services import desk_uploads
    item = _create(desk, _form(_reporter()))["item"]
    uid = _ready_upload(desk, item["id"])
    monkeypatch.setattr(desk_uploads.shutil, "disk_usage", lambda p: Usage(10, 9, 1024 ** 3))  # 1 GB < 2 GB
    r = desk.post(f"/desk/items/{item['id']}/uploads", json={"filename": "b.mp4", "size": 5})
    assert r.status_code == 507 and "Not enough disk space" in r.json()["detail"]
    r = desk.post(f"/desk/uploads/{uid}/complete")
    assert r.status_code == 507 and _upload_row(uid).state == "uploading"


def test_the_free_space_kept_is_three_times_a_big_file(monkeypatch):
    from app.services import desk_uploads
    monkeypatch.setattr(desk_uploads.shutil, "disk_usage", lambda p: Usage(0, 0, 10 * 1024 ** 3))
    assert desk_uploads.disk_short(3 * 1024 ** 3) is None  # 9 GB needed, 10 free
    assert "needed" in desk_uploads.disk_short(4 * 1024 ** 3)  # 12 GB needed


def test_local_storage_joins_straight_into_the_stored_file(desk, local_ftp, storage_dir, small_parts,  # noqa: F811
                                                           monkeypatch):
    from app.services import storage
    item = _create(desk, _form(_reporter()))["item"]
    uid = _ready_upload(desk, item["id"])
    monkeypatch.setattr(storage, "upload_chunks", lambda *a, **k: pytest.fail("a temp copy was made"))
    assert desk.post(f"/desk/uploads/{uid}/complete").status_code == 200


def test_the_joined_temp_file_is_always_deleted(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.models import DeskUpload
    from app.services import desk_uploads, storage
    monkeypatch.setattr(get_settings(), "local_storage_dir", str(tmp_path))
    monkeypatch.setattr(storage, "is_local", lambda: False)  # Supabase: through a temp file
    upload = DeskUpload(id=uuid.uuid4(), size_bytes=4, part_size=10, parts=1)
    desk_uploads.part_path(upload.id, 1).parent.mkdir(parents=True)
    desk_uploads.part_path(upload.id, 1).write_bytes(b"ABCD")
    temps, deleted = [], []

    def upload_chunks(key, chunks, content_type, tmp):
        temps.append(tmp)
        with open(tmp, "wb") as f:
            f.write(b"".join(chunks))
        raise ConnectionError("Supabase down")
    monkeypatch.setattr(storage, "upload_chunks", upload_chunks)
    monkeypatch.setattr(storage, "delete", lambda keys: deleted.extend(keys))
    with pytest.raises(ConnectionError):
        desk_uploads.join(upload, "items/x/y", "video/mp4")
    assert temps and not any(os.path.exists(t) for t in temps) and deleted == ["items/x/y"]


def test_an_upload_older_than_two_days_is_cancelled_even_if_touched_lately(desk, local_ftp, storage_dir,  # noqa: F811
                                                                         small_parts):
    from app.db import session_scope
    from app.jobs import now
    from app.models import DeskUpload
    from app.services import desk_uploads
    from app.tasks import cleanup
    item = _create(desk, _form(_reporter()))["item"]
    uid = _start(desk, item["id"], name="a.mp4", size=15)["upload_id"]
    _put(desk, uid, 1, b"0123456789")  # touched just now
    with session_scope() as db:
        db.execute(update(DeskUpload).where(DeskUpload.id == uuid.UUID(uid)).values(
            created_at=now() - timedelta(days=2, minutes=1)))
    with session_scope() as db:
        cleanup(db, {})
    assert _upload_row(uid).state == "cancelled" and not desk_uploads.folder(uid).exists()


# --- 5. migration ----------------------------------------------------------------------------------------------

def test_the_downgrade_is_refused_while_a_file_is_being_sent(stack):
    import logging

    from alembic import command
    from alembic.config import Config

    import app.db
    from app.config import get_settings
    from app.db import session_scope
    from app.jobs import now
    from app.models import DeskUpload, Item
    from tests.integration.conftest import ROOT
    with session_scope() as db:
        item = Item(org_id=get_settings().org_id, source="whatsapp", headline="h", body="b", intake_state="ready",
                    review_state="pending", received_at=now(), last_message_at=now())
        db.add(item)
        db.flush()
        db.add(DeskUpload(item_id=item.id, filename="a.mp4", size_bytes=5, part_size=10, parts=1, state="joining"))
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    try:
        with pytest.raises(RuntimeError, match="still being sent or joined"):
            command.downgrade(cfg, "0025")
    finally:  # alembic.ini's logging config switches loggers off; later tests read them
        for logger in logging.root.manager.loggerDict.values():
            if isinstance(logger, logging.Logger):
                logger.disabled = False
    with app.db.engine.connect() as conn:  # nothing changed
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0033"
        assert conn.execute(text("SELECT to_regclass('desk_uploads') IS NOT NULL")).scalar()


# --- 6. un-merge of an empty headline --------------------------------------------------------------------------

def test_unmerge_keeps_a_headline_the_desk_typed_after_the_merge(desk):  # noqa: F811
    from tests.integration.test_merge import _merge, _story
    from tests.integration.test_merge import _reporter as merge_reporter
    rid = merge_reporter()
    photo = _story("", minutes_ago=30, reporter_id=rid, headline="")
    text_story = _story("बस पलटी", minutes_ago=20, reporter_id=rid, headline="चौमूं में बस पलटी")
    item = _merge(desk, photo, text_story)["item"]
    r = desk.patch(f"/desk/items/{photo}", json={"version": item["version"], "headline": "चौमूं बस हादसा"})
    assert r.status_code == 200, r.text
    r = desk.post(f"/desk/items/{photo}/unmerge", json={"version": r.json()["item"]["version"]})
    assert r.status_code == 200, r.text
    assert r.json()["item"]["headline"] == "चौमूं बस हादसा"


# --- 7. content type -------------------------------------------------------------------------------------------

def test_the_content_type_comes_from_the_file_ending():
    from app.services import desk_uploads
    assert desk_uploads.content_type_for("a.mp4", "video/x-made-up") == "video/mp4"
    assert desk_uploads.content_type_for("a.MTS", "application/octet-stream") == "video/mp2t"
    assert desk_uploads.content_type_for("a.amr", "") == "audio/amr"
    assert desk_uploads.content_type_for("a.heic", None) == "image/heic"
    assert set(desk_uploads.TYPES) == desk_uploads.EXTENSIONS  # every allowed ending has its type
    # an ending with no type (none today): the browser's, only a media type, capped
    assert desk_uploads.content_type_for("a.xyz", "video/" + "x" * 300) == ("video/" + "x" * 300)[:100]
    assert desk_uploads.content_type_for("a.xyz", "text/html") == "application/octet-stream"


def test_a_stored_desk_file_has_the_ending_s_type(desk, local_ftp, storage_dir, small_parts):  # noqa: F811
    from app.db import session_scope
    from app.models import Media
    item = _create(desk, _form(_reporter()))["item"]
    uid = _start(desk, item["id"], name="clip.mov", size=4, content_type="text/plain; " + "x" * 500)["upload_id"]
    _put(desk, uid, 1, b"MOOV")
    media_id = desk.post(f"/desk/uploads/{uid}/complete").json()["media_id"]
    with session_scope() as db:
        assert db.get(Media, uuid.UUID(media_id)).content_type == "video/quicktime"


# --- 8. WHATSAPP_MERGE_SECONDS default ---------------------------------------------------------------------------

def test_whatsapp_messages_are_not_grouped_by_default():
    from app.config import Settings
    assert Settings.model_fields["whatsapp_merge_seconds"].default == 0
