"""Portal v2 stories are saved on arrival (before the desk decides) in Vartamaan_DND, laid out like the district's own
folders, with the story text as <SLUG>.txt; approving leaves the files where they are. Local test folders only."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.integration.test_desk_decisions import desk  # noqa: F401  (fixtures)
from tests.integration.test_duplicates import _reporter
from tests.integration.test_portal_cloud import _items, _pull, cloud  # noqa: F401
from tests.integration.test_portal_v2 import _shared

IST = timezone(timedelta(hours=5, minutes=30))
TODAY = datetime.now(IST).strftime("%d%m%y")
MONTH = datetime.now(IST).strftime("%b").upper()  # the month folder of TODAY, in Jaipur's style (DEC, JAN ...)


def _month(day) -> str:
    return day.strftime("%b").upper()


@pytest.fixture
def folders(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Location
    s = get_settings()
    drive = tmp_path / "drive"
    (drive / "JAIPUR" / MONTH / TODAY).mkdir(parents=True)  # the district's own style: JAIPUR/DEC/<DDMMYY>
    up = tmp_path / "SamvadiaFTP"
    for k, v in {"ftp_upload_on": "approve", "ftp_upload_dir": str(up), "ftp_write_root": "/Vartamaan_DND",
                 "ftp_base_dir": "/Vartamaan_DND", "ftp_host": "", "newsroom_drive_dir": str(drive)}.items():
        monkeypatch.setattr(s, k, v)
    with session_scope() as db:
        was = db.get(Location, "JPR").ftp_folder
        db.get(Location, "JPR").ftp_folder = "JAIPUR"
    yield up
    with session_scope() as db:  # the locations table is shared by the tests that follow
        db.get(Location, "JPR").ftp_folder = was


def _close_and_upload(item_id):
    from app.db import session_scope
    from app.intake import finalize
    from app.jobs import run_one
    from app.models import Item
    with session_scope() as db:
        finalize(db, db.get(Item, item_id))
    while run_one(["media"]):
        pass


def _state(item_id):
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        i = db.get(Item, item_id)
        return i.intake_state, i.slug, i.ftp_folder


def test_a_v2_story_is_saved_on_arrival_in_the_district_style_under_vartamaan_dnd(desk, cloud, folders):  # noqa: F811
    _reporter("KAMALKANT")
    sid = _shared(cloud, headline="चौमूं में टैंकर पलटा", body="टैंकर पलट गया।\nदो घायल।")
    assert _pull() == 1
    [item] = _items(sid)
    _close_and_upload(item.id)
    state, slug, folder = _state(item.id)
    assert state == "on_ftp", state  # no approve needed: saved on arrival
    assert folder == f"/Vartamaan_DND/JAIPUR/{MONTH}/{TODAY}/{slug}"
    txt = folders / "Vartamaan_DND" / "JAIPUR" / MONTH / TODAY / slug / f"{slug}.txt"
    assert txt.read_bytes().decode("utf-8-sig") == "चौमूं में टैंकर पलटा\n\nटैंकर पलट गया।\nदो घायल।\n"


def test_approving_leaves_the_files_and_saves_nothing_again(desk, cloud, folders):  # noqa: F811
    _reporter("KAMALKANT")
    sid = _shared(cloud)
    _pull()
    [item] = _items(sid)
    _close_and_upload(item.id)
    before = sorted(p.name for p in folders.rglob("*") if p.is_file())
    r = desk.post(f"/desk/items/{item.id}/approve", json={})
    assert r.status_code == 200, r.text
    state, slug, folder = _state(item.id)
    from app.jobs import run_one
    while run_one(["media"]):
        pass
    assert _state(item.id)[2] == folder and sorted(p.name for p in folders.rglob("*") if p.is_file()) == before


def test_the_text_is_written_once_when_the_upload_runs_again(desk, cloud, folders):  # noqa: F811
    from app.db import session_scope
    from app.jobs import enqueue
    from app.models import Item
    _reporter("KAMALKANT")
    sid = _shared(cloud)
    _pull()
    [item] = _items(sid)
    _close_and_upload(item.id)
    with session_scope() as db:
        enqueue(db, "ftp_upload", {"item_id": str(item.id)}, dedupe_key=f"again:{uuid.uuid4()}")
    from app.jobs import run_one
    while run_one(["media"]):
        pass
    slug = _state(item.id)[1]
    assert len(list((folders / "Vartamaan_DND").rglob("*.txt"))) == 1


def test_a_story_with_no_district_folder_goes_straight_into_vartamaan_dnd(desk, cloud, folders):  # noqa: F811
    from app.db import session_scope
    from app.models import Location
    with session_scope() as db:
        db.get(Location, "JPR").ftp_folder = None
    _reporter("KAMALKANT")
    sid = _shared(cloud)
    _pull()
    [item] = _items(sid)
    _close_and_upload(item.id)
    state, slug, folder = _state(item.id)
    assert state == "on_ftp" and folder == f"/Vartamaan_DND/{slug}"
    assert (folders / "Vartamaan_DND" / slug / f"{slug}.txt").exists()


def test_a_district_the_ftp_does_not_have_falls_back(desk, cloud, folders):  # noqa: F811
    from app.db import session_scope
    from app.models import Location
    with session_scope() as db:
        db.get(Location, "JPR").ftp_folder = "NOWHERE"
    _reporter("KAMALKANT")
    sid = _shared(cloud)
    _pull()
    [item] = _items(sid)
    _close_and_upload(item.id)
    state, slug, folder = _state(item.id)
    assert state == "on_ftp" and folder == f"/Vartamaan_DND/{slug}"


def test_an_undated_slug_without_a_district_gets_its_day(desk, cloud, folders):  # noqa: F811
    from app.db import session_scope
    from app.models import Item, Location
    with session_scope() as db:
        db.get(Location, "JPR").ftp_folder = None
    _reporter("KAMALKANT")
    sid = _shared(cloud)
    _pull()
    [item] = _items(sid)
    with session_scope() as db:
        row = db.get(Item, item.id)
        row.slug, row.slug_edited = "BUS_HADSA", True
        day = row.received_at.astimezone(IST).strftime("%d%m%y")
    _close_and_upload(item.id)
    state, slug, folder = _state(item.id)
    assert (state, slug, folder) == ("on_ftp", "BUS_HADSA", f"/Vartamaan_DND/{day}_BUS_HADSA")


# ---------------------------------------------------------------- the move at approval (PORTAL_MOVE_ON_APPROVE)
@pytest.fixture
def live_like(tmp_path, monkeypatch):
    """The newsroom drive is also where story uploads go (A:\\ holds Vartamaan_DND and the district folders)."""
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Location
    s = get_settings()
    drive = tmp_path / "A"
    yesterday = datetime.now(IST) - timedelta(days=1)
    (drive / "JAIPUR" / _month(yesterday) / yesterday.strftime("%d%m%y")).mkdir(parents=True)
    for k, v in {"ftp_upload_on": "approve", "ftp_upload_dir": str(drive), "newsroom_drive_dir": str(drive),
                 "ftp_write_root": "/Vartamaan_DND", "ftp_base_dir": "/Vartamaan_DND", "ftp_host": "",
                 "portal_move_on_approve": True}.items():
        monkeypatch.setattr(s, k, v)
    with session_scope() as db:
        was = db.get(Location, "JPR").ftp_folder
        db.get(Location, "JPR").ftp_folder = "JAIPUR"
    yield drive
    with session_scope() as db:
        db.get(Location, "JPR").ftp_folder = was


def _arrive(cloud, drive, **over):
    _reporter("KAMALKANT")
    sid = _shared(cloud, **over)
    _pull()
    [item] = _items(sid)
    _close_and_upload(item.id)
    state, slug, folder = _state(item.id)
    (drive / folder.lstrip("/") / "v.mp4").write_bytes(b"video")  # the reporter's own upload, beside the text
    return item.id, slug, folder


def _run_jobs():
    from app.jobs import run_one
    while run_one(["media"]):
        pass


def _stories(item_id):
    from sqlalchemy import select
    from app.db import session_scope
    from app.models import Story
    with session_scope() as db:
        return [s.state for s in db.scalars(select(Story).where(Story.item_id == item_id))]


def test_approving_moves_the_whole_folder_to_the_districts_real_place_and_then_feeds(desk, cloud, live_like):  # noqa: F811
    item_id, slug, folder = _arrive(cloud, live_like)
    assert folder.startswith(f"/Vartamaan_DND/JAIPUR/{MONTH}/")
    r = desk.post(f"/desk/items/{item_id}/approve", json={})
    assert r.status_code == 200, r.text
    assert _stories(item_id) == ["waiting"] and _state(item_id)[0] == "uploading"  # not in the feed before the move
    _run_jobs()
    state, _, new = _state(item_id)
    day = folder.split("/")[4]
    assert state == "on_ftp" and new == f"/JAIPUR/{MONTH}/{day}/{slug}"
    assert not (live_like / "Vartamaan_DND" / "JAIPUR" / MONTH / day / slug).exists()
    assert sorted(p.name for p in (live_like / "JAIPUR" / MONTH / day / slug).iterdir()) == [f"{slug}.txt", "v.mp4"]
    assert _stories(item_id) == ["ready"]  # the feed follows the move


def test_a_rejected_story_stays_in_vartamaan_dnd(desk, cloud, live_like):  # noqa: F811
    item_id, slug, folder = _arrive(cloud, live_like)
    r = desk.post(f"/desk/items/{item_id}/reject", json={"reason": "quality", "note": "x"})
    assert r.status_code == 200, r.text
    _run_jobs()
    assert _state(item_id)[2] == folder and (live_like / folder.lstrip("/") / "v.mp4").exists()


def test_a_name_clash_in_the_real_folder_keeps_both_files(desk, cloud, live_like):  # noqa: F811
    item_id, slug, folder = _arrive(cloud, live_like)
    day = folder.split("/")[4]
    real = live_like / "JAIPUR" / MONTH / day / slug
    real.mkdir(parents=True)
    (real / "v.mp4").write_bytes(b"someone elses")
    desk.post(f"/desk/items/{item_id}/approve", json={})
    _run_jobs()
    assert sorted(p.name for p in real.iterdir()) == [f"{slug}.txt", "v.mp4", "v_2.mp4"]
    assert (real / "v.mp4").read_bytes() == b"someone elses"  # never over a file that was there


def test_a_story_with_no_district_folder_is_not_moved_and_the_desk_is_told(desk, cloud, live_like):  # noqa: F811
    from app.db import session_scope
    from app.models import Item, Location
    with session_scope() as db:
        db.get(Location, "JPR").ftp_folder = None
    item_id, slug, folder = _arrive(cloud, live_like)
    desk.post(f"/desk/items/{item_id}/approve", json={})
    _run_jobs()
    with session_scope() as db:
        item = db.get(Item, item_id)
        assert item.intake_state == "on_ftp" and item.ftp_folder == folder and "Not moved" in (item.intake_note or "")
    assert _stories(item_id) == ["ready"] and (live_like / folder.lstrip("/") / "v.mp4").exists()


def test_with_the_switch_off_the_folder_stays_and_the_feed_is_immediate(desk, cloud, live_like, monkeypatch):  # noqa: F811
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "portal_move_on_approve", False)
    item_id, slug, folder = _arrive(cloud, live_like)
    desk.post(f"/desk/items/{item_id}/approve", json={})
    _run_jobs()
    assert _state(item_id)[2] == folder and _stories(item_id) == ["ready"]


def test_the_text_file_can_be_switched_off(desk, cloud, folders, monkeypatch):  # noqa: F811
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "portal_save_text_file", False)
    _reporter("KAMALKANT")
    sid = _shared(cloud)
    _pull()
    [item] = _items(sid)
    _close_and_upload(item.id)
    assert _state(item.id)[0] == "on_ftp" and list(folders.rglob("*.txt")) == []


# ---------------------------------------------------------------- review fixes on the move
def test_a_clash_that_differs_only_in_letter_case_never_overwrites(desk, cloud, live_like):  # noqa: F811
    item_id, slug, folder = _arrive(cloud, live_like)
    day = folder.split("/")[4]
    real = live_like / "JAIPUR" / MONTH / day / slug
    real.mkdir(parents=True)
    (real / "V.MP4").write_bytes(b"someone elses")
    (real / f"{slug}.TXT").write_bytes(b"staff text")
    desk.post(f"/desk/items/{item_id}/approve", json={})
    _run_jobs()
    assert (real / "V.MP4").read_bytes() == b"someone elses" and (real / f"{slug}.TXT").read_bytes() == b"staff text"
    names = sorted(p.name for p in real.iterdir())
    assert len(names) == 4 and "v_2.mp4" in [n.lower() for n in names]


def _admin(make_user):
    from fastapi.testclient import TestClient
    from app.main import app
    from tests.integration.conftest import PASSWORD
    make_user("admin1", "admin", name="Admin")
    client = TestClient(app)
    r = client.post("/auth/login", json={"username": "admin1", "password": PASSWORD})
    assert r.status_code == 200, r.text
    client.headers["X-CSRF"] = r.json()["csrf_token"]
    return client


def test_a_failed_move_can_be_retried_by_the_desk(desk, cloud, live_like, make_user):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    item_id, slug, folder = _arrive(cloud, live_like)
    desk.post(f"/desk/items/{item_id}/approve", json={})
    with session_scope() as db:  # as if the move had failed for good
        db.get(Item, item_id).intake_state = "ftp_failed"
        db.execute(__import__("sqlalchemy").text("delete from jobs where type = 'portal_move'"))
    r = _admin(make_user).post(f"/desk/items/{item_id}/retry-ftp")
    assert r.status_code == 200, r.text
    _run_jobs()
    assert _state(item_id)[0] == "on_ftp" and _state(item_id)[2].startswith(f"/JAIPUR/{MONTH}/") and _stories(item_id) == ["ready"]


def test_a_move_still_not_done_after_an_hour_fails_visibly(desk, cloud, live_like):  # noqa: F811
    from app.db import session_scope
    from app.jobs import enqueue, now
    item_id, slug, folder = _arrive(cloud, live_like)
    desk.post(f"/desk/items/{item_id}/approve", json={})
    _run_jobs()  # the first move ran
    from app.models import Item
    with session_scope() as db:  # put it back as if still waiting, and ask again with an old start time
        item = db.get(Item, item_id)
        item.ftp_folder, item.intake_state = folder, "uploading"
        enqueue(db, "portal_move", {"item_id": str(item_id), "since": (now() - timedelta(hours=2)).isoformat()},
                dedupe_key=f"old:{item_id}", max_attempts=1)
    _run_jobs()
    state, _, f = _state(item_id)
    assert state == "ftp_failed" and f == folder


def test_a_story_sharing_its_folder_with_an_undecided_one_moves_later(desk, cloud, live_like):  # noqa: F811
    from sqlalchemy import text
    from app.db import session_scope
    a_id, slug, folder = _arrive(cloud, live_like)
    _reporter("KAMALKANT2")
    sid = _shared(cloud, reporter_code="KAMALKANT")  # the same slug again: a second story shares the folder
    _pull()
    b_id = [i for i in _items(sid)][0].id
    _close_and_upload(b_id)
    assert _state(b_id)[2] == folder
    desk.post(f"/desk/items/{a_id}/approve", json={})
    _run_jobs()
    assert _state(a_id)[2] == folder and _stories(a_id) == ["ready"]  # in the feed, folder not moved yet
    desk.post(f"/desk/items/{b_id}/reject", json={"reason": "quality", "note": "x"})
    with session_scope() as db:  # the 15-minute check is due
        db.execute(text("update jobs set run_after = now() where type = 'portal_move' and status = 'pending'"))
    _run_jobs()
    assert _state(a_id)[2].startswith(f"/JAIPUR/{MONTH}/") and _state(b_id)[2] == _state(a_id)[2]


def test_the_media_path_rewrite_treats_special_characters_literally():
    from app.tasks import _like_prefix
    assert _like_prefix("/Vartamaan_DND/A%B/x") == "/vartamaan\\_dnd/a\\%b/x/%"
