"""SAVE_IN_DISTRICTS_ONLY (owner, 23 Dec 2026): nothing is saved in Vartamaan_DND. A story without a district folder that can
take it is stopped at Approve, with the reason, instead of being saved somewhere else."""
import uuid

import pytest

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)
from tests.integration.test_save_on_newsroom_drive import _approve, _jaipur_story, drive  # noqa: F401
from tests.integration.test_portal_cloud import cloud  # noqa: F401
from tests.integration.test_upload_on_approve import _state

pytestmark = pytest.mark.usefixtures("slug_date_always_trusted")


@pytest.fixture(autouse=True)
def only(monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "save_in_districts_only", True)
    monkeypatch.setattr(get_settings(), "district_at_approve", True)


def _set(item_id, **fields):
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        for k, v in fields.items():
            setattr(item, k, v)


def _refused(desk, item_id, body=None):  # noqa: F811
    r = desk.post(f"/desk/items/{item_id}/approve", json=body or {})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "district_needed"
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        assert item.review_state == "pending" and item.ftp_folder is None  # nothing decided, nothing saved
    return r.json()["detail"]["message"]


def test_a_story_with_a_district_is_saved_in_it(drive, desk, monkeypatch):  # noqa: F811
    item_id = _jaipur_story(monkeypatch)
    _approve(desk, item_id)
    assert _state(item_id)[2].startswith("/JAIPUR/DEC/031226/")
    assert not (drive / "Vartamaan_DND").exists()


def test_no_district_is_refused_everywhere(drive, desk, monkeypatch):  # noqa: F811
    item_id = _jaipur_story(monkeypatch)
    _set(item_id, district_code=None)
    assert desk.get("/desk/meta").json()["district"]["no_district"] is False
    assert desk.post(f"/desk/items/{item_id}/approve", json={"no_district": True}).status_code == 422
    assert desk.post(f"/desk/items/{item_id}/district", json={"code": None}).status_code == 422
    _refused(desk, item_id)
    _set(item_id, tag_sources={"district": "human"})  # "No district" chosen before the rule
    assert "Pick the story's district" in _refused(desk, item_id)
    assert not (drive / "Vartamaan_DND").exists()


def test_a_district_without_its_folder_on_the_drive_is_said_and_another_can_be_picked(drive, desk, monkeypatch):  # noqa: F811
    item_id = _jaipur_story(monkeypatch)
    _set(item_id, district_code="KOT")  # no Kota folder on this drive
    assert "Kota" in _refused(desk, item_id)
    r = desk.post(f"/desk/items/{item_id}/approve", json={"district_code": "JPR"})
    assert r.status_code == 200, r.text


def test_a_folder_sorted_by_tehsil_needs_one_in_the_slug(drive, desk, monkeypatch):  # noqa: F811
    from app.db import session_scope
    from app.models import Location
    for t in ("CHOMU(JAIPUR)", "HARMADA", "SAMBHAR(JAIPUR)"):
        (drive / "KOTA" / "December" / t).mkdir(parents=True)
    with session_scope() as db:
        was = db.get(Location, "KOT").ftp_folder
        db.get(Location, "KOT").ftp_folder = "KOTA"
    try:
        item_id = _jaipur_story(monkeypatch)
        _set(item_id, district_code="KOT")
        assert "tehsil" in _refused(desk, item_id)
    finally:
        with session_scope() as db:
            db.get(Location, "KOT").ftp_folder = was


def test_a_folder_that_cannot_be_read_is_said_before_anything_is_approved(drive, desk, monkeypatch):  # noqa: F811
    from app.services import save_place

    def broken(*a, **k):
        raise FileNotFoundError("November 25 ")
    item_id = _jaipur_story(monkeypatch)
    monkeypatch.setattr(save_place, "place", broken)
    assert "could not be read" in _refused(desk, item_id)


def test_a_drive_that_is_away_does_not_stop_the_approval(drive, desk, monkeypatch, tmp_path):  # noqa: F811
    from app.config import get_settings
    item_id = _jaipur_story(monkeypatch)
    monkeypatch.setattr(get_settings(), "newsroom_drive_dir", str(tmp_path / "unplugged"))
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200  # the save waits for the drive


def test_the_desks_answers_are_never_cached(desk):  # noqa: F811
    for path in ("/desk/items", "/desk/meta", "/me"):
        assert desk.get(path).headers["cache-control"] == "no-store"


def test_a_reporter_app_story_waits_for_approve_and_is_saved_in_its_district(drive, desk, monkeypatch, cloud):  # noqa: F811
    from datetime import datetime, timedelta, timezone

    from app.services import footage
    from tests.integration.test_duplicates import _reporter
    from tests.integration.test_portal_arrival_save import _close_and_upload
    from tests.integration.test_portal_cloud import _items, _pull
    from tests.integration.test_portal_v2 import _shared
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d%m%y")
    (drive / "JAIPUR" / "DEC" / today).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(footage, "compute", lambda lister, item: None)
    _reporter("KAMALKANT")
    sid = _shared(cloud)
    assert _pull() == 1
    [item] = _items(sid)
    _close_and_upload(item.id)
    state, slug, folder = _state(str(item.id))
    assert (state, folder) == ("ready", None) and slug  # nothing saved before the desk decides
    _approve(desk, str(item.id))
    state, slug, folder = _state(str(item.id))
    assert folder.startswith("/JAIPUR/") and slug in folder
    assert not (drive / "Vartamaan_DND").exists() and not list(drive.rglob("*.txt"))


def test_an_approved_story_whose_folder_was_gone_is_saved_after_another_district_is_picked(drive, desk, monkeypatch):  # noqa: F811
    from app.jobs import run_one
    from app.services import save_place
    item_id = _jaipur_story(monkeypatch)
    _set(item_id, district_code="KOT")  # no Kota folder; the drive did not answer when the desk pressed Approve
    monkeypatch.setattr(save_place, "refusal", lambda *a: None)
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    while run_one(["media"]):
        pass
    assert _state(item_id)[0] == "ftp_failed" and _state(item_id)[2] is None
    r = desk.post(f"/desk/items/{item_id}/district", json={"code": "JPR"})
    assert r.status_code == 200, r.text
    while run_one(["media"]):
        pass
    assert _state(item_id)[2].startswith("/JAIPUR/") and not (drive / "Vartamaan_DND").exists()
    assert desk.post(f"/desk/items/{item_id}/district", json={"code": "KOT"}).status_code == 409  # decided and saved


def test_a_story_changed_while_the_drive_was_read_is_not_approved_on_the_old_check(drive, desk, monkeypatch):  # noqa: F811
    from app.services import save_place
    item_id = _jaipur_story(monkeypatch)
    monkeypatch.setattr(save_place, "refusal", lambda *a: _set(item_id, district_code="KOT"))
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 409
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        assert db.get(Item, uuid.UUID(item_id)).review_state == "pending"


def test_nothing_is_saved_before_approve_whatever_the_upload_switch_says(drive, desk, monkeypatch):  # noqa: F811
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "ftp_upload_on", "close")
    item_id = _jaipur_story(monkeypatch)
    assert _state(item_id)[0] == "ready" and _state(item_id)[2] is None
    _approve(desk, item_id)
    assert _state(item_id)[2].startswith("/JAIPUR/")


def test_two_people_approving_at_once_publish_the_story_once(drive, desk, monkeypatch):  # noqa: F811
    """The second Approve read the story before the first one committed; under the lock it sees it decided."""
    from sqlalchemy import func, select

    from app.api import desk as desk_api
    from app.db import session_scope
    from app.models import Story
    item_id = _jaipur_story(monkeypatch)
    asked = []

    def slow_check(db, item, code, place):  # returns without a rollback, as for footage that is on the drive already
        if not asked:
            asked.append(1)
            assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
        return None
    monkeypatch.setattr(desk_api, "_no_folder", slow_check)
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 409
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Story).where(Story.item_id == uuid.UUID(item_id))) == 1
