"""SAVE_TEST_FOLDER with a portal story saved on arrival and moved on Approve (PORTAL_MOVE_ON_APPROVE): the whole move
happens inside the test folder; the real district folders on the drive are never touched."""
import pytest

from tests.integration.test_desk_decisions import desk  # noqa: F401  (fixtures)
from tests.integration.test_portal_arrival_save import MONTH, _arrive, _run_jobs, _state, live_like  # noqa: F401
from tests.integration.test_portal_cloud import cloud  # noqa: F401


@pytest.fixture
def test_folder(live_like, monkeypatch):  # noqa: F811
    from app.config import get_settings
    s = get_settings()
    monkeypatch.setattr(s, "save_on_newsroom_drive", True)
    monkeypatch.setattr(s, "save_test_folder", "T")
    monkeypatch.setattr(s, "ftp_upload_dir", "")
    return live_like


def test_the_move_on_approve_stays_inside_the_test_folder(desk, cloud, test_folder):  # noqa: F811
    drive = test_folder
    item_id, slug, folder = _arrive(cloud, drive / "T")
    assert folder.startswith(f"/Vartamaan_DND/JAIPUR/{MONTH}/")
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run_jobs()
    state, _, new = _state(item_id)
    day = folder.split("/")[4]
    assert state == "on_ftp" and new == f"/JAIPUR/{MONTH}/{day}/{slug}"
    assert (drive / "T" / "JAIPUR" / MONTH / day / slug / "v.mp4").is_file()
    assert not any((drive / "JAIPUR").rglob(slug))  # the real district folders are untouched
