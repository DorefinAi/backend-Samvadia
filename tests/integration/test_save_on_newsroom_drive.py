"""SAVE_ON_NEWSROOM_DRIVE (owner, 19 Dec 2026): an approved story's own files go to the newsroom share (NEWSROOM_DRIVE_DIR,
A:\\) in <District>\\<Month>\\<Day>\\<SLUG>, named the way the district already names its folders; SAVE_TEST_FOLDER puts
the same layout inside a test folder; a share that is not there makes the save wait, never write elsewhere."""
import pytest

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)
from tests.integration.test_upload_on_approve import _closed_story, _run, _state

pytestmark = pytest.mark.usefixtures("slug_date_always_trusted")


@pytest.fixture
def drive(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Location
    s = get_settings()
    a = tmp_path / "A"
    (a / "JAIPUR" / "DEC" / "031226").mkdir(parents=True)  # the district's own day folder for the slug's date
    for k, v in {"save_on_newsroom_drive": True, "newsroom_drive_dir": str(a), "save_test_folder": "",
                 "ftp_upload_dir": str(tmp_path / "never"), "ftp_upload_on": "approve", "ftp_host": "",
                 "ftp_write_root": "/__reads_only__", "ftp_base_dir": "/Vartamaan_DND"}.items():
        monkeypatch.setattr(s, k, v)
    with session_scope() as db:
        was = db.get(Location, "JPR").ftp_folder
        db.get(Location, "JPR").ftp_folder = "JAIPUR"
    yield a
    with session_scope() as db:
        db.get(Location, "JPR").ftp_folder = was
    assert not (tmp_path / "never").exists()  # FTP_UPLOAD_DIR is never used while saving on the drive


def _jaipur_story(monkeypatch):
    import uuid

    from app.db import session_scope
    from app.models import Item
    from app.services import footage
    monkeypatch.setattr(footage, "compute", lambda lister, item: None)  # no reporter footage on the drive
    item_id = _closed_story()
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        item.district_code, item.parsed = "JPR", {"date": "2026-12-03"}
    return item_id


def _approve(desk, item_id):  # noqa: F811
    r = desk.post(f"/desk/items/{item_id}/approve", json={})
    assert r.status_code == 200, r.text
    _run()


def _note(item_id):
    import uuid

    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        return db.get(Item, uuid.UUID(item_id)).intake_note


def test_approved_files_go_into_the_districts_own_day_folder_on_the_drive(drive, desk, monkeypatch):  # noqa: F811
    item_id = _jaipur_story(monkeypatch)
    _approve(desk, item_id)
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/JAIPUR/DEC/031226/{slug}"
    assert (drive / "JAIPUR" / "DEC" / "031226" / slug).is_dir()


def test_the_test_folder_gets_the_same_layout_and_the_real_folders_are_untouched(drive, desk, monkeypatch):  # noqa: F811
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "save_test_folder", "Vartamaan_DND\\SAMVADIA_TEST")
    item_id = _jaipur_story(monkeypatch)
    _approve(desk, item_id)
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/JAIPUR/DEC/031226/{slug}"
    assert (drive / "Vartamaan_DND" / "SAMVADIA_TEST" / "JAIPUR" / "DEC" / "031226" / slug).is_dir()
    assert list((drive / "JAIPUR" / "DEC" / "031226").iterdir()) == []


def test_a_missing_drive_makes_the_save_wait_and_tells_the_desk(drive, desk, monkeypatch, tmp_path):  # noqa: F811
    from app.config import get_settings
    gone = tmp_path / "unplugged"
    monkeypatch.setattr(get_settings(), "newsroom_drive_dir", str(gone))
    item_id = _jaipur_story(monkeypatch)
    _approve(desk, item_id)
    state, _, folder = _state(item_id)
    assert state == "uploading" and folder is None  # waiting, nothing decided or written
    assert _note(item_id).startswith("Waiting for the newsroom drive:")
    assert not gone.exists()  # the drive's place was never made on this PC's disk

    monkeypatch.setattr(get_settings(), "newsroom_drive_dir", str(drive))  # the drive is back
    from app.db import session_scope
    from app.models import Job
    from sqlalchemy import update
    with session_scope() as db:  # the retry is due now, not in two minutes
        db.execute(update(Job).where(Job.type == "ftp_upload").values(run_after=Job.created_at))
    _run()
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/JAIPUR/DEC/031226/{slug}" and _note(item_id) is None
    assert (drive / "JAIPUR" / "DEC" / "031226" / slug).is_dir()


def test_the_save_folder_suffix_tags_only_the_storys_own_folder(drive, desk, monkeypatch):  # noqa: F811
    """Live save test (owner, 21 Dec 2026): a test login's approval -> <SLUG>_VARTAMAAN_TESTING in the real day folder."""
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "save_folder_suffix", "_VARTAMAAN_TESTING")
    monkeypatch.setattr(get_settings(), "save_folder_suffix_users", "Tester, DESK1")  # any letter case
    item_id = _jaipur_story(monkeypatch)
    _approve(desk, item_id)
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/JAIPUR/DEC/031226/{slug}_VARTAMAAN_TESTING"
    assert [p.name for p in (drive / "JAIPUR" / "DEC" / "031226").iterdir()] == [f"{slug}_VARTAMAAN_TESTING"]


@pytest.mark.parametrize("users", ["tester", ""])
def test_other_logins_approvals_are_never_tagged(drive, desk, monkeypatch, users):  # noqa: F811
    """The shared desk login approving real news during a test saves as usual; no test login named = nobody tagged."""
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "save_folder_suffix", "_VARTAMAAN_TESTING")
    monkeypatch.setattr(get_settings(), "save_folder_suffix_users", users)
    item_id = _jaipur_story(monkeypatch)
    _approve(desk, item_id)
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/JAIPUR/DEC/031226/{slug}"


@pytest.mark.parametrize("bad", ["_A\\B", "..", "x y", "a:b", "A" * 41])
def test_a_save_folder_suffix_with_path_characters_is_refused(bad):
    from pydantic import ValidationError

    from app.config import Settings
    with pytest.raises(ValidationError, match="SAVE_FOLDER_SUFFIX"):
        Settings(save_folder_suffix=bad)


@pytest.mark.parametrize("bad", ["..\\outside", "Vartamaan_DND\\..\\..", "a:b", "x\\CON"])
def test_a_test_folder_outside_the_drive_is_refused(drive, monkeypatch, bad):
    from app.config import get_settings
    from app.services import ftp
    monkeypatch.setattr(get_settings(), "save_test_folder", bad)
    with pytest.raises(RuntimeError, match="SAVE_TEST_FOLDER"):
        ftp.upload_dir()


def test_without_the_switch_the_old_upload_folder_is_used(monkeypatch, tmp_path):
    from app.config import get_settings
    from app.services import ftp
    s = get_settings()
    monkeypatch.setattr(s, "save_on_newsroom_drive", False)
    monkeypatch.setattr(s, "ftp_upload_dir", str(tmp_path))
    assert ftp.upload_dir() == str(tmp_path)


def _due_now():
    from sqlalchemy import update

    from app.db import session_scope
    from app.models import Job
    with session_scope() as db:
        db.execute(update(Job).where(Job.status == "pending").values(run_after=Job.created_at))


def _set_note(item_id, note):
    import uuid

    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        db.get(Item, uuid.UUID(item_id)).intake_note = note


def test_switch_off_and_the_read_drive_missing_waits_as_before_never_fails(drive, desk, monkeypatch, tmp_path):  # noqa: F811
    from sqlalchemy import select

    from app.config import get_settings
    from app.db import session_scope
    from app.models import Job
    s = get_settings()
    monkeypatch.setattr(s, "save_on_newsroom_drive", False)
    monkeypatch.setattr(s, "ftp_upload_dir", str(tmp_path / "local"))
    monkeypatch.setattr(s, "ftp_host", "newsroom")  # the FTP is set; its folders are read from the drive, which is gone
    monkeypatch.setattr(s, "newsroom_drive_dir", str(tmp_path / "unplugged"))
    item_id = _jaipur_story(monkeypatch)
    for _ in range(6):  # more tries than any job's max_attempts: a wait never uses one up
        _approve(desk, item_id) if _ == 0 else (_due_now(), _run())
    assert _state(item_id)[0] == "uploading"
    with session_scope() as db:
        job = db.scalars(select(Job).where(Job.type == "ftp_upload")).one()
        assert job.status == "pending" and job.attempts == 0


def test_the_desks_other_notes_survive_the_wait(drive, desk, monkeypatch, tmp_path):  # noqa: F811
    from app.config import get_settings
    item_id = _jaipur_story(monkeypatch)
    monkeypatch.setattr(get_settings(), "newsroom_drive_dir", str(tmp_path / "unplugged"))
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200  # Approve starts with a clean note
    _set_note(item_id, "Remove by hand on the FTP if it is a broken copy: /x/a.mp4")  # a note the save adds
    _run()
    _due_now()
    _run()  # a second wait: the line is not repeated
    note = _note(item_id).split("\n")
    assert len(note) == 2 and note[0].startswith("Waiting for the newsroom drive:")
    assert note[1] == "Remove by hand on the FTP if it is a broken copy: /x/a.mp4"
    monkeypatch.setattr(get_settings(), "newsroom_drive_dir", str(drive))
    _due_now()
    _run()
    assert _state(item_id)[0] == "on_ftp"
    assert _note(item_id) == "Remove by hand on the FTP if it is a broken copy: /x/a.mp4"


def test_the_drive_going_away_during_the_save_waits_instead_of_failing(drive, desk, monkeypatch, tmp_path):  # noqa: F811
    from app.config import get_settings
    from app.services import ftp
    item_id = _jaipur_story(monkeypatch)
    real = ftp.LocalDirRemote.makedirs

    def unplug(self, path):
        monkeypatch.setattr(get_settings(), "newsroom_drive_dir", str(tmp_path / "unplugged"))
        raise OSError("The network path was not found")

    monkeypatch.setattr(ftp.LocalDirRemote, "makedirs", unplug)
    _approve(desk, item_id)
    assert _state(item_id)[0] == "uploading" and _note(item_id).startswith("Waiting for the newsroom drive:")
    monkeypatch.setattr(ftp.LocalDirRemote, "makedirs", real)
    monkeypatch.setattr(get_settings(), "newsroom_drive_dir", str(drive))
    _due_now()
    _run()
    assert _state(item_id)[0] == "on_ftp" and _note(item_id) is None


def test_a_rename_waits_for_the_drive_and_clears_the_line_after(drive, desk, monkeypatch, tmp_path):  # noqa: F811
    import uuid

    from app.config import get_settings
    from app.db import session_scope
    from app.jobs import RetryLater
    from app.models import Item
    from app import tasks
    item_id = _jaipur_story(monkeypatch)
    _approve(desk, item_id)
    _, slug, old = _state(item_id)
    (drive / old.lstrip("/") / "a.jpg").write_bytes(b"x")
    new_slug = slug.replace("CHOMU", "AMER")
    with session_scope() as db:
        db.get(Item, uuid.UUID(item_id)).slug = new_slug
    monkeypatch.setattr(get_settings(), "newsroom_drive_dir", str(tmp_path / "unplugged"))
    with session_scope() as db, pytest.raises(RetryLater):
        tasks.ftp_rename(db, {"item_id": item_id, "old_folder": old})
    assert _note(item_id).startswith("Waiting for the newsroom drive:")
    monkeypatch.setattr(get_settings(), "newsroom_drive_dir", str(drive))
    with session_scope() as db:
        tasks.ftp_rename(db, {"item_id": item_id, "old_folder": old})
    assert _state(item_id)[2] == f"/JAIPUR/DEC/031226/{new_slug}" and _note(item_id) is None
    assert (drive / "JAIPUR" / "DEC" / "031226" / new_slug / "a.jpg").is_file()
