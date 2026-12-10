"""Saving on an FTP like the newsroom's (permission check, 7 Dec 2026): list, make folders, write new files, size and
append are allowed; read, overwrite, rename and delete are refused. A local pyftpdlib server with exactly those rights
stands in for it. Covers ftp.write_once, the upload job, FTP_DISTRICT_WRITES and "always save at Approve"."""
import ftplib
import os
import threading
import uuid
from pathlib import Path

import pytest

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)
from tests.integration.test_upload_on_approve import _closed_story, _feed_text, _run, _state

pytestmark = pytest.mark.usefixtures("slug_date_always_trusted")

SLUG = "031226_JPR_CHOMU_TEST_AV_RAM"


@pytest.fixture
def newsroom(tmp_path):
    """An FTP server with the newsroom's rights. Yields (root folder, port)."""
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler
    from pyftpdlib.servers import FTPServer

    class NoOverwrite(FTPHandler):
        def ftp_STOR(self, file, mode="w"):
            # STOR over an existing file: refused, as there; any letter case, as on that Windows server
            parent, name = os.path.split(file)
            if mode.startswith("w") and os.path.isdir(parent) and name.lower() in {
                    n.lower() for n in os.listdir(parent)}:
                self.respond("550 Permission denied.")
                return None
            return super().ftp_STOR(file, mode)

    root = tmp_path / "newsroom"
    (root / "Jaipur" / "DEC" / "031226").mkdir(parents=True)
    (root / "Vartamaan_DND").mkdir()
    auth = DummyAuthorizer()
    auth.add_user("sam", "pw", str(root), perm="elmwa")  # no r (read), d (delete), f (rename)
    NoOverwrite.authorizer, NoOverwrite.encoding = auth, "utf-8"
    server = FTPServer(("127.0.0.1", 0), NoOverwrite)  # a free port, picked by the system, no race
    stop = threading.Event()

    def loop():  # the server is closed from its own thread, after the loop has stopped
        while not stop.is_set():
            server.serve_forever(timeout=0.1, blocking=False, handle_exit=False)
        server.close_all()

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    yield root, server.address[1]
    stop.set()
    thread.join(5)
    assert not thread.is_alive(), "the test FTP server did not stop"


@pytest.fixture
def on_newsroom(newsroom, monkeypatch, tmp_path):
    """Settings pointing at that server, uploads at Approve, local Storage."""
    from app.config import get_settings
    root, port = newsroom
    s = get_settings()
    for k, v in {"ftp_host": "127.0.0.1", "ftp_port": port, "ftp_user": "sam", "ftp_password": "pw",
                 "ftp_protocol": "ftp", "ftp_upload_on": "approve", "ftp_upload_dir": "",
                 "ftp_write_root": "/Vartamaan_DND", "ftp_base_dir": "/Vartamaan_DND", "ftp_district_writes": True,
                 "storage_backend": "local", "local_storage_dir": str(tmp_path / "storage")}.items():
        monkeypatch.setattr(s, k, v)
    from app.services import footage
    footage.clear_cache()
    monkeypatch.setattr(footage, "compute", lambda lister, item: None)  # one more footage look finds nothing
    return root


def _file(tmp_path, name, data: bytes) -> str:
    p = tmp_path / name
    p.write_bytes(data)
    return str(p)


# --- the test server behaves like the newsroom's ---------------------------------------------------------------

def test_the_test_server_has_the_newsrooms_rights(on_newsroom, tmp_path):
    from app.services import ftp
    remote = ftp.connect()
    try:
        remote.put(_file(tmp_path, "a", b"12345"), "/Vartamaan_DND/a.txt")
        assert remote.size("/Vartamaan_DND/a.txt") == 5
        for refused in (lambda: remote.put(_file(tmp_path, "b", b"x"), "/Vartamaan_DND/a.txt"),
                        lambda: remote.rename("/Vartamaan_DND/a.txt", "/Vartamaan_DND/b.txt"),
                        lambda: remote.delete("/Vartamaan_DND/a.txt"),
                        lambda: remote.retrieve("/Vartamaan_DND/a.txt", str(tmp_path / "r"))):
            with pytest.raises(ftplib.error_perm, match="550"):
                refused()
    finally:
        remote.close()


# --- write_once ---------------------------------------------------------------------------------------------------

def test_write_once_writes_a_new_file(on_newsroom, tmp_path):
    from app.services import ftp
    remote = ftp.connect()
    try:
        data = os.urandom(300_000)
        assert ftp.write_once(remote, _file(tmp_path, "v", data), "/Vartamaan_DND/v.mp4", len(data), False) == "written"
    finally:
        remote.close()
    assert (on_newsroom / "Vartamaan_DND" / "v.mp4").read_bytes() == data


def test_a_cut_transfer_is_finished_by_appending_the_rest(on_newsroom, tmp_path):
    from app.services import ftp
    data = os.urandom(300_000)
    (on_newsroom / "Vartamaan_DND" / "v.mp4").write_bytes(data[:120_000])  # an earlier attempt stopped here
    remote = ftp.connect()
    try:
        assert ftp.write_once(remote, _file(tmp_path, "v", data), "/Vartamaan_DND/v.mp4", len(data), True) == "resumed"
    finally:
        remote.close()
    assert (on_newsroom / "Vartamaan_DND" / "v.mp4").read_bytes() == data


def test_a_finished_file_is_left_as_it_is(on_newsroom, tmp_path):
    from app.services import ftp
    data = b"whole file"
    (on_newsroom / "Vartamaan_DND" / "v.mp4").write_bytes(data)
    remote = ftp.connect()
    try:
        assert ftp.write_once(remote, _file(tmp_path, "v", data), "/Vartamaan_DND/v.mp4", len(data), True) == "already"
    finally:
        remote.close()


def test_a_new_file_never_goes_over_an_existing_one(on_newsroom, tmp_path):
    from app.services import ftp
    (on_newsroom / "Vartamaan_DND" / "v.mp4").write_bytes(b"theirs")
    remote = ftp.connect()
    try:
        with pytest.raises(ftp.NameTaken):
            ftp.write_once(remote, _file(tmp_path, "v", b"ours, longer"), "/Vartamaan_DND/v.mp4", 12, False)
    finally:
        remote.close()
    assert (on_newsroom / "Vartamaan_DND" / "v.mp4").read_bytes() == b"theirs"


def test_the_local_test_folder_never_writes_over_a_file_either(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.services import ftp
    monkeypatch.setattr(get_settings(), "ftp_upload_dir", str(tmp_path / "up"))
    remote = ftp.LocalDirRemote(str(tmp_path / "up"))
    (tmp_path / "up" / "Vartamaan_DND").mkdir()
    (tmp_path / "up" / "Vartamaan_DND" / "v.mp4").write_bytes(b"theirs")
    with ftp.story_writes():
        with pytest.raises(ftp.NameTaken):  # a plain copy would have replaced it without a word
            ftp.write_once(remote, _file(tmp_path, "v", b"ours, longer"), "/Vartamaan_DND/v.mp4", 12, False)
    assert (tmp_path / "up" / "Vartamaan_DND" / "v.mp4").read_bytes() == b"theirs"


def test_a_file_bigger_than_ours_is_a_broken_copy(on_newsroom, tmp_path):
    from app.services import ftp
    (on_newsroom / "Vartamaan_DND" / "v.mp4").write_bytes(b"x" * 50)
    remote = ftp.connect()
    try:
        with pytest.raises(ftp.BrokenCopy) as e:
            ftp.write_once(remote, _file(tmp_path, "v", b"y" * 10), "/Vartamaan_DND/v.mp4", 10, True)
        assert e.value.path == "/Vartamaan_DND/v.mp4"
    finally:
        remote.close()


# --- district folders are writable only when switched on, only for story uploads ---------------------------------

def test_district_folders_need_the_switch(on_newsroom, monkeypatch):  # on_newsroom: FTP_DISTRICT_WRITES on
    from app.config import get_settings
    from app.services import ftp
    story = "/Jaipur/DEC/031226/S"
    assert not ftp.is_writable(f"{story}/a.mp4", strict=True)  # outside an upload: read only
    with ftp.story_writes("Jaipur", story_folder=story):
        assert ftp.is_writable(f"{story}/a.mp4", strict=True)
        assert ftp.is_writable(story) and ftp.is_writable("/Jaipur/DEC")  # the story's folder and those above it
        assert not ftp.is_writable("/Jaipur", strict=True)  # the district's own folder is never written over
        assert not ftp.is_writable("/Ajmer/DEC/S/a.mp4", strict=True)  # only the story's own district
        assert not ftp.is_writable("/Kota/DEC/S/a.mp4", strict=True)
    with ftp.story_writes("Jaipur"):  # no story folder given: nothing in the district may be written
        assert not ftp.is_writable(f"{story}/a.mp4", strict=True) and not ftp.is_writable(story)
    monkeypatch.setattr(get_settings(), "ftp_district_writes", False)
    with ftp.story_writes("Jaipur", story_folder=story):
        assert not ftp.is_writable(f"{story}/a.mp4", strict=True)


def test_an_upload_never_writes_into_a_sibling_day_folder(on_newsroom, tmp_path):
    from app.services import ftp
    with ftp.story_writes("Jaipur", story_folder="/Jaipur/DEC/031226/S"):
        assert not ftp.is_writable("/Jaipur/DEC/041226/S/a.mp4", strict=True)
        assert not ftp.is_writable("/Jaipur/DEC/031226/OTHER_STORY/a.mp4", strict=True)
        assert not ftp.is_writable("/Jaipur/DEC/031226/a.mp4", strict=True)  # the day folder itself: no files
        remote = ftp.connect()
        try:
            with pytest.raises(ftp.FtpWriteRefused):
                remote.put(_file(tmp_path, "v", b"x"), "/Jaipur/DEC/041226/S/a.mp4")
            with pytest.raises(ftp.FtpWriteRefused):
                remote.makedirs("/Jaipur/DEC/041226/S")
            with pytest.raises(ftp.FtpWriteRefused):
                remote.append(_file(tmp_path, "v", b"x"), "/Jaipur/DEC/031226/OTHER/a.mp4", 0)
        finally:
            remote.close()
    assert not (on_newsroom / "Jaipur" / "DEC" / "041226").exists()


# --- the upload job at Approve --------------------------------------------------------------------------------------

def _story_with_files(files: dict[str, bytes], footage_status="not_checked", footage_path=None, district="JPR"):
    from app.db import session_scope
    from app.intake import add_media
    from app.models import Item
    from app.services import storage

    item_id = _closed_story(slug=SLUG)
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        item.district_code, item.footage_status, item.footage_path = district, footage_status, footage_path
        item.parsed = {"date": "2026-12-03"}
        for name, data in files.items():
            m = add_media(db, item, source="whatsapp", state="in_storage", original_name=name,
                          content_type="video/mp4" if name.endswith(".mp4") else "image/jpeg", size_bytes=len(data))
            path = Path(storage.local_path(m.storage_key))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    return item_id


def test_approve_saves_the_files_in_the_districts_day_folder(on_newsroom, desk):  # noqa: F811
    data = os.urandom(200_000)
    item_id = _story_with_files({"clip.mp4": data, "photo.jpg": b"jpeg"})
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run()
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/Jaipur/DEC/031226/{slug}"
    saved = on_newsroom / "Jaipur" / "DEC" / "031226" / slug
    assert (saved / "clip.mp4").read_bytes() == data and (saved / "photo.jpg").read_bytes() == b"jpeg"
    assert not any(saved.glob("*.part"))  # no temporary files: nothing to rename or delete
    assert f"FTP: /Jaipur/DEC/031226/{slug}/" in _feed_text()


def test_switch_off_saves_in_vartamaan_dnd(on_newsroom, desk, monkeypatch):  # noqa: F811
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "ftp_district_writes", False)
    item_id = _story_with_files({"photo.jpg": b"jpeg"})
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run()
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/Vartamaan_DND/{slug}"
    assert (on_newsroom / "Vartamaan_DND" / slug / "photo.jpg").is_file()
    assert not (on_newsroom / "Jaipur" / "DEC" / "031226" / slug).exists()


def test_footage_found_still_saves_the_whatsapp_files_and_feeds_at_once(on_newsroom, desk):  # noqa: F811
    reporters = "/Jaipur/DEC/031226/031226_JPR_CHOMU_REPORTER_AV_RAM"
    item_id = _story_with_files({"photo.jpg": b"jpeg"}, "found", reporters)
    r = desk.post(f"/desk/items/{item_id}/approve", json={})
    assert r.status_code == 200
    from app.jobs import run_one
    assert run_one(["media"])  # the upload job, first run: places the folder and saves the file
    _run()
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/Jaipur/DEC/031226/{slug}"
    assert (on_newsroom / "Jaipur" / "DEC" / "031226" / slug / "photo.jpg").is_file()
    assert f"FTP: {reporters}/" in _feed_text()  # the feed points at the reporter's own footage


def test_a_name_already_in_the_folder_gets_2(on_newsroom, desk):  # noqa: F811
    item_id = _story_with_files({"photo.jpg": b"ours"})
    folder = on_newsroom / "Jaipur" / "DEC" / "031226" / SLUG
    folder.mkdir()
    (folder / "photo.jpg").write_bytes(b"another story's file")  # a slug sent again shares the folder
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run()
    assert (folder / "photo.jpg").read_bytes() == b"another story's file"  # never written over
    assert (folder / "photo_2.jpg").read_bytes() == b"ours"


def test_a_broken_copy_is_left_and_named_for_the_desk(on_newsroom, desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Item, Media
    from sqlalchemy import select

    item_id = _story_with_files({"photo.jpg": b"ours"})
    folder = on_newsroom / "Jaipur" / "DEC" / "031226" / SLUG
    folder.mkdir()
    (folder / "photo.jpg").write_bytes(b"x" * 100)  # an earlier attempt of ours, somehow too long
    with session_scope() as db:  # that attempt had recorded the name, and begun writing it there
        media = db.scalars(select(Media).where(Media.item_id == uuid.UUID(item_id))).one()
        media.file_name, media.ftp_write_path = "photo.jpg", f"/Jaipur/DEC/031226/{SLUG}/photo.jpg"
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run()
    assert (folder / "photo_2.jpg").read_bytes() == b"ours"
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        assert item.intake_state == "on_ftp"
        assert "Remove by hand on the FTP" in item.intake_note and f"/{SLUG}/photo.jpg" in item.intake_note


def test_bad_district_folder_values_open_nothing(on_newsroom):
    from app.services import ftp
    for bad in ("/", "..", "a/../..", "../x", ".", "", None, "Jaipur/..", "Jaipur ", " Jaipur", "Jaipur.", "C:",
                "a\nb", "Jaipur/DEC", "Jai*pur", "a\\b", "CON", "nul.txt", "Com1", "LPT9.x"):
        with ftp.story_writes(bad, story_folder="/Jaipur/DEC/031226/S"):
            assert ftp.write_roots() == [ftp.write_root()], bad  # refused, never cleaned into another folder


def test_a_district_folder_is_never_made_on_the_ftp(on_newsroom, tmp_path):
    from app.services import ftp
    with ftp.story_writes("Jaipr", story_folder="/Jaipr/DEC/031226/S"):  # a typo: the folder is not on the server
        remote = ftp.connect()
        try:
            with pytest.raises(ftplib.error_perm):
                remote.makedirs("/Jaipr/DEC/031226/S")
        finally:
            remote.close()
    assert not (on_newsroom / "Jaipr").exists()


def test_a_server_that_hides_the_size_gets_no_resume(on_newsroom, tmp_path, monkeypatch):
    from app.services import ftp
    (on_newsroom / "Vartamaan_DND" / "v.mp4").write_bytes(b"half")
    remote = ftp.connect()
    monkeypatch.setattr(remote, "size", lambda path: None)
    try:
        with pytest.raises(ftp.BrokenCopy):  # it cannot know how much is there: never appends blind
            ftp.write_once(remote, _file(tmp_path, "v", b"whole file"), "/Vartamaan_DND/v.mp4", 10, True)
    finally:
        remote.close()


def _upload_now(item_id):
    from app.db import session_scope
    from app.tasks import ftp_upload
    with session_scope() as db:
        ftp_upload(db, {"item_id": item_id})


def test_another_storys_recorded_name_is_never_used(on_newsroom, desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Item, Media
    from sqlalchemy import select

    other = _story_with_files({"photo.jpg": b"theirs"})
    with session_scope() as db:  # the other story got as far as recording its name, not writing it
        db.get(Item, uuid.UUID(other)).ftp_folder = f"/Jaipur/DEC/031226/{SLUG}"
        db.scalars(select(Media).where(Media.item_id == uuid.UUID(other))).one().file_name = "photo.jpg"
    item_id = _story_with_files({"photo.jpg": b"ours"})
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run()
    folder = on_newsroom / "Jaipur" / "DEC" / "031226" / SLUG
    assert not (folder / "photo.jpg").exists() and (folder / "photo_2.jpg").read_bytes() == b"ours"


def test_a_name_that_appears_before_our_write_is_left_alone(on_newsroom, desk, monkeypatch):  # noqa: F811
    from app.services import ftp
    item_id = _story_with_files({"photo.jpg": b"ours"})
    folder = on_newsroom / "Jaipur" / "DEC" / "031226" / SLUG
    real_put = ftp.FtpRemote.put

    def put(self, local, remote_path):
        if remote_path.endswith("/photo.jpg"):  # a reporter's upload lands between our listing and our write
            Path(folder / "photo.jpg").write_bytes(b"reporter's")
        return real_put(self, local, remote_path)

    monkeypatch.setattr(ftp.FtpRemote, "put", put)
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run()
    assert (folder / "photo.jpg").read_bytes() == b"reporter's"
    assert (folder / "photo_2.jpg").read_bytes() == b"ours"
    assert _state(item_id)[0] == "on_ftp"


def test_a_name_in_other_letter_case_is_left_alone(on_newsroom, desk, monkeypatch):  # noqa: F811
    from app.services import ftp
    item_id = _story_with_files({"photo.jpg": b"ours"})
    folder = on_newsroom / "Jaipur" / "DEC" / "031226" / SLUG
    real_put = ftp.FtpRemote.put

    def put(self, local, remote_path):
        if remote_path.endswith("/photo.jpg"):  # Photo.jpg lands between our listing and our write
            Path(folder / "Photo.jpg").write_bytes(b"reporter's")
        return real_put(self, local, remote_path)

    monkeypatch.setattr(ftp.FtpRemote, "put", put)
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run()  # the Windows server refuses photo.jpg: a new name, not a 550 loop
    assert "Photo.jpg" in os.listdir(folder) and (folder / "Photo.jpg").read_bytes() == b"reporter's"
    assert (folder / "photo_2.jpg").read_bytes() == b"ours"
    assert _state(item_id)[0] == "on_ftp"


def _recorded(item_id, file_name, write_path):
    from app.db import session_scope
    from app.models import Media
    from sqlalchemy import select
    with session_scope() as db:
        media = db.scalars(select(Media).where(Media.item_id == uuid.UUID(item_id))).one()
        media.file_name, media.ftp_write_path = file_name, write_path


def test_a_name_begun_in_another_folder_is_not_ours_here(on_newsroom, desk):  # noqa: F811
    item_id = _story_with_files({"photo.jpg": b"ours"})
    # an earlier attempt began photo.jpg in Vartamaan_DND; the story's folder has since moved to the district's
    _recorded(item_id, "photo.jpg", f"/Vartamaan_DND/{SLUG}/photo.jpg")
    folder = on_newsroom / "Jaipur" / "DEC" / "031226" / SLUG
    folder.mkdir()
    (folder / "photo.jpg").write_bytes(b"ab")  # another story's shorter file of that name in the new folder
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run()
    assert (folder / "photo.jpg").read_bytes() == b"ab"  # never appended to, never called "already"
    assert (folder / "photo_2.jpg").read_bytes() == b"ours"
    assert _state(item_id)[0] == "on_ftp"


def test_a_name_whose_write_never_began_is_not_ours(on_newsroom, desk):  # noqa: F811
    item_id = _story_with_files({"photo.jpg": b"ours"})
    # the job died after recording the name, before the first byte (or a row from before ftp_write_path was kept)
    _recorded(item_id, "photo.jpg", None)
    folder = on_newsroom / "Jaipur" / "DEC" / "031226" / SLUG
    folder.mkdir()
    (folder / "photo.jpg").write_bytes(b"ab")  # meanwhile a reporter uploaded a file of that name
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run()
    assert (folder / "photo.jpg").read_bytes() == b"ab"
    assert (folder / "photo_2.jpg").read_bytes() == b"ours"
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:  # perhaps our own cut copy from before 0018: the desk is told which file to check
        note = db.get(Item, uuid.UUID(item_id)).intake_note
        assert f"Remove by hand on the FTP if it is a broken copy: /Jaipur/DEC/031226/{SLUG}/photo.jpg" in note


def test_a_name_begun_in_another_folder_leaves_no_desk_note(on_newsroom, desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    item_id = _story_with_files({"photo.jpg": b"ours"})
    _recorded(item_id, "photo.jpg", f"/Vartamaan_DND/{SLUG}/photo.jpg")
    folder = on_newsroom / "Jaipur" / "DEC" / "031226" / SLUG
    folder.mkdir()
    (folder / "photo.jpg").write_bytes(b"ab")  # not ours: our write began elsewhere
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run()
    with session_scope() as db:
        assert "Remove by hand" not in (db.get(Item, uuid.UUID(item_id)).intake_note or "")


def test_a_district_changed_after_the_folder_was_placed_still_finishes(on_newsroom, desk, monkeypatch):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    from app.services import storage
    item_id = _story_with_files({"photo.jpg": b"ours"})
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    real = storage.download
    monkeypatch.setattr(storage, "download", lambda *a, **k: (_ for _ in ()).throw(OSError("disk busy")))
    with pytest.raises(OSError):
        _upload_now(item_id)  # the folder is placed in Jaipur's day folder, nothing written yet
    with session_scope() as db:  # the desk (or a re-match) moves the story to Kota
        db.get(Item, uuid.UUID(item_id)).district_code = "KOT"
    monkeypatch.setattr(storage, "download", real)
    _upload_now(item_id)
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/Jaipur/DEC/031226/{slug}"
    assert (on_newsroom / "Jaipur" / "DEC" / "031226" / slug / "photo.jpg").read_bytes() == b"ours"


def test_a_districts_letter_case_edited_later_never_blocks_the_upload(on_newsroom, desk, monkeypatch):  # noqa: F811
    from app.db import session_scope
    from app.models import Location
    from app.services import storage
    item_id = _story_with_files({"photo.jpg": b"ours"})
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    real = storage.download
    monkeypatch.setattr(storage, "download", lambda *a, **k: (_ for _ in ()).throw(OSError("disk busy")))
    with pytest.raises(OSError):
        _upload_now(item_id)  # placed in /Jaipur/..., nothing written yet
    with session_scope() as db:
        db.get(Location, "JPR").ftp_folder = "JAIPUR"  # only the letter case changes
    try:
        monkeypatch.setattr(storage, "download", real)
        _upload_now(item_id)
    finally:
        with session_scope() as db:  # locations outlive a test: put it back
            db.get(Location, "JPR").ftp_folder = "Jaipur"
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/Jaipur/DEC/031226/{slug}"
    assert (on_newsroom / "Jaipur" / "DEC" / "031226" / slug / "photo.jpg").read_bytes() == b"ours"


def test_a_district_folder_with_a_slash_saves_in_vartamaan_dnd(on_newsroom, desk, caplog):  # noqa: F811
    from app.db import session_scope
    from app.models import Location
    with session_scope() as db:
        db.get(Location, "JPR").ftp_folder = "Jaipur/DEC"  # the upload could never write there
    try:
        item_id = _story_with_files({"photo.jpg": b"jpeg"})
        assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
        with caplog.at_level("WARNING", logger="tasks"):
            _run()
    finally:
        with session_scope() as db:  # locations outlive a test: put it back
            db.get(Location, "JPR").ftp_folder = "Jaipur"
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/Vartamaan_DND/{slug}"
    assert (on_newsroom / "Vartamaan_DND" / slug / "photo.jpg").read_bytes() == b"jpeg"
    assert any("'Jaipur/DEC'" in r.getMessage() for r in caplog.records)


def test_a_write_begun_here_is_finished(on_newsroom, desk):  # noqa: F811
    data = os.urandom(50_000)
    item_id = _story_with_files({"clip.mp4": data})
    folder = on_newsroom / "Jaipur" / "DEC" / "031226" / SLUG
    _recorded(item_id, "clip.mp4", f"/JAIPUR/DEC/031226/{SLUG}/clip.mp4")  # any letter case: the same file there
    folder.mkdir()
    (folder / "clip.mp4").write_bytes(data[:20_000])  # our earlier attempt was cut here
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run()
    assert (folder / "clip.mp4").read_bytes() == data and not (folder / "clip_2.mp4").exists()


def test_a_failed_read_reserves_no_name(on_newsroom, desk, monkeypatch):  # noqa: F811
    from app.services import storage
    item_id = _story_with_files({"photo.jpg": b"ours"})
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    real = storage.download
    monkeypatch.setattr(storage, "download", lambda *a, **k: (_ for _ in ()).throw(OSError("disk busy")))
    with pytest.raises(OSError):
        _upload_now(item_id)
    folder = on_newsroom / "Jaipur" / "DEC" / "031226" / SLUG
    # meanwhile another story's shorter file takes the name: the old code would have appended our tail to it
    (folder / "photo.jpg").write_bytes(b"ab")
    monkeypatch.setattr(storage, "download", real)
    _upload_now(item_id)
    assert (folder / "photo.jpg").read_bytes() == b"ab"  # never appended to or taken as ours
    assert (folder / "photo_2.jpg").read_bytes() == b"ours"


def test_a_second_broken_copy_stops_the_upload(on_newsroom, desk, monkeypatch):  # noqa: F811
    from app.db import session_scope
    from app.jobs import GiveUp
    from app.models import Item
    from app.services import ftp

    item_id = _story_with_files({"photo.jpg": b"ours"})
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200

    def broken(remote, local, path, size, present):
        raise ftp.BrokenCopy(path, "wrong size")

    monkeypatch.setattr(ftp, "write_once", broken)
    with pytest.raises(GiveUp, match="Two broken copies"):
        _upload_now(item_id)
    with session_scope() as db:
        note = db.get(Item, uuid.UUID(item_id)).intake_note
        assert note.startswith("Remove by hand") and "photo_2.jpg" in note and "photo.jpg" in note


def test_close_mode_writes_once_too(on_newsroom, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "ftp_upload_on", "close")
    item_id = _story_with_files({"photo.jpg": b"jpeg"})  # closed at once: the upload job is queued
    _run()
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/Vartamaan_DND/{slug}"
    assert (on_newsroom / "Vartamaan_DND" / slug / "photo.jpg").read_bytes() == b"jpeg"
