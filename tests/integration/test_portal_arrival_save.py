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


@pytest.fixture
def folders(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Location
    s = get_settings()
    drive = tmp_path / "drive"
    (drive / "JAIPUR" / "DEC" / TODAY).mkdir(parents=True)  # the district's own style: JAIPUR/DEC/<DDMMYY>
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
    assert folder == f"/Vartamaan_DND/JAIPUR/DEC/{TODAY}/{slug}"
    txt = folders / "Vartamaan_DND" / "JAIPUR" / "DEC" / TODAY / slug / f"{slug}.txt"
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
