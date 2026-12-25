import pytest
"""Folder == slug, whole (owner, 8 Dec 2026): the slug the desk sees, items.ftp_folder's last part, the folder written
under FTP_UPLOAD_DIR (D:\\SamvadiaFTP), the Octopus title and the RSS "FTP:" line all carry the same whole slug.
Slugs that differ only in letter case share one folder. A slug too long for items.slug is never cut: the story waits
for the desk. Real API, migrations and Postgres; no FTP is touched."""
import posixpath
import uuid

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)
from tests.integration.test_upload_on_approve import _closed_story, _feed_text, _run, _state, local_ftp  # noqa: F401

pytestmark = pytest.mark.usefixtures("slug_date_always_trusted")

# 92 characters, typed by the reporter: under the old rule anything past 96 was cut; this one must stay whole.
# items.slug is varchar(160) since 0021: a slug up to 160 is whole, a longer one parks the story for the desk.
LONG = "031226_JPR_CHOMU_ROADWAYS_BUS_AUR_TRUCK_KI_BHIDANT_TEEN_GHAYAL_JAIPUR_REFER_KIYE_GAYE_AV_RAM"


def _approve(desk, item_id):  # noqa: F811
    r = desk.post(f"/desk/items/{item_id}/approve", json={})
    assert r.status_code == 200, r.text
    _run()


def _sent_yesterday(item_id):
    from datetime import timedelta

    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        item.reviewed_at = item.reviewed_at - timedelta(days=1)


def test_the_whole_slug_is_the_folder_everywhere(local_ftp, desk):  # noqa: F811
    assert len(LONG) <= 160
    item_id = _closed_story(slug=LONG)
    _approve(desk, item_id)
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and slug == LONG  # the desk's slug: the reporter's, whole
    assert folder == f"/Vartamaan_DND/{LONG}" and posixpath.basename(folder) == slug  # items.ftp_folder
    assert (local_ftp / "Vartamaan_DND" / LONG).is_dir()  # D:\SamvadiaFTP\Vartamaan_DND\<slug>
    shown = desk.get(f"/desk/items/{item_id}").json()["item"]
    assert shown["slug"] == LONG and shown["ftp_folder"] == folder
    feed = _feed_text()
    assert f"<title><![CDATA[{LONG}]]></title>" in feed  # the Octopus title
    assert f"FTP: /Vartamaan_DND/{LONG}/" in feed  # the RSS FTP line


def test_slugs_differing_only_in_letter_case_share_one_folder(local_ftp, desk):  # noqa: F811
    first = _closed_story(slug="031226_JPR_CHOMU_BUS_HADSA_AV_RAM")
    second = _closed_story(slug="031226_jpr_Chomu_Bus_Hadsa_AV_Ram")
    _approve(desk, first)
    again = desk.post(f"/desk/items/{second}/approve", json={})  # the same slug twice in a day is refused (25 Dec 2026)
    assert again.status_code == 409 and "sent today with this slug" in again.json()["detail"]
    _sent_yesterday(first)
    _approve(desk, second)
    assert _state(second)[1] == "031226_JPR_CHOMU_BUS_HADSA_AV_RAM"  # same_slug_ci: the first story's spelling
    assert _state(first)[2] == _state(second)[2] == "/Vartamaan_DND/031226_JPR_CHOMU_BUS_HADSA_AV_RAM"
    assert [p.name for p in (local_ftp / "Vartamaan_DND").iterdir()] == ["031226_JPR_CHOMU_BUS_HADSA_AV_RAM"]


def test_a_reporter_slug_longer_than_96_and_up_to_160_is_whole(local_ftp, desk):  # noqa: F811
    typed = LONG.replace("_AV_RAM", "_SAWAI_MANSINGH_HOSPITAL_AV_RAM")  # 116 characters: parked before 0021
    assert 96 < len(typed) <= 160
    item_id = _closed_story(slug=typed)
    state, slug, _ = _state(item_id)
    assert state == "ready" and slug == typed  # the whole slug, waiting for Approve


def test_a_reporter_slug_too_long_for_the_column_is_never_cut(local_ftp, desk):  # noqa: F811
    typed = LONG.replace("_AV_RAM", "_SAWAI_MANSINGH_HOSPITAL_ME_BHARTI_GHAYALON_KA_ILAAJ_JARI_HAI"
                                    "_DOCTOR_NE_BATAYA_AV_RAM")
    assert len(typed) == 170
    item_id = _closed_story(slug=typed)
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        assert item.intake_state == "needs_desk" and item.slug is None and item.ftp_folder is None
        assert "170 characters" in item.intake_note and "never cut" in item.intake_note
    assert not local_ftp.exists() or not any(local_ftp.rglob("*CHOMU*"))  # nothing written anywhere


LONGEST = LONG.replace("_AV_RAM", "_" + ("HOSPITAL_" * 8)[:67] + "_AV_RAM")  # 160: exactly at the limit


def test_a_160_character_reporter_slug_is_saved_whole(local_ftp, desk):  # noqa: F811
    """Review P10: a reporter's slug of exactly 160 characters fits the column and the Windows path:
    D:\\SamvadiaFTP\\Vartamaan_DND\\<160>\\<40-character file> is 230 characters, under FTP_PATH_MAX (240)."""
    from app.services import ftp
    assert len(LONGEST) == 160
    item_id = _closed_story(slug=LONGEST)
    assert _state(item_id)[:2] == ("ready", LONGEST)
    _approve(desk, item_id)
    state, slug, folder = _state(item_id)
    assert (state, slug, folder) == ("on_ftp", LONGEST, f"/Vartamaan_DND/{LONGEST}")
    assert ftp.disk_path_length(folder) == 230 and ftp.path_too_long(folder) is None
    assert (local_ftp / "Vartamaan_DND" / LONGEST).is_dir()


DEEP_ROOT = "D:\\Newsroom\\Shared\\SamvadiaFTP"  # 30 characters: the 160 slug's path is then 246


def test_a_slug_whose_save_path_is_too_long_waits_for_the_desk_before_approve(local_ftp, desk, monkeypatch):  # noqa: F811
    """Review P10: when the slug is built, files saved under it would pass FTP_PATH_MAX: the story waits for the desk
    (no slug, so Approve asks for one) while its slug can still change; a shorter slug typed by the desk goes on."""
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item
    monkeypatch.setattr(get_settings(), "ftp_disk_root", DEEP_ROOT)
    item_id = _closed_story(slug=LONGEST)
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        assert (item.intake_state, item.slug, item.ftp_folder) == ("needs_desk", None, None)
        assert "246 characters" in item.intake_note and "at most 240" in item.intake_note
        assert "Type a shorter slug" in item.intake_note and item.reporter_slug == LONGEST
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 409  # no slug yet

    item = desk.get(f"/desk/items/{item_id}").json()["item"]
    short = "031226_JPR_CHOMU_BUS_HADSA_AV_RAM"
    r = desk.patch(f"/desk/items/{item_id}", json={"version": item["version"], "slug": short})
    assert r.status_code == 200, r.text
    _run("default")  # finalize
    assert _state(item_id) == ("ready", short, None)
    _approve(desk, item_id)
    assert _state(item_id) == ("on_ftp", short, f"/Vartamaan_DND/{short}")


def test_a_save_path_too_long_at_upload_parks_the_story_instead_of_looping(local_ftp, desk, monkeypatch):  # noqa: F811
    """Review P10: the path is checked again where the folder is really picked (here the disk root changed after the
    slug was built): the upload parks the story with a note, once; no retry loop, nothing written."""
    from sqlalchemy import select

    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item, Job
    item_id = _closed_story(slug=LONGEST)
    assert _state(item_id)[0] == "ready"
    monkeypatch.setattr(get_settings(), "ftp_disk_root", DEEP_ROOT)
    _approve(desk, item_id)
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        assert (item.intake_state, item.slug, item.ftp_folder) == ("needs_desk", LONGEST, None)
        assert "246 characters" in item.intake_note and "admin saves these files by hand" in item.intake_note
        jobs = db.scalars(select(Job.status).where(Job.type == "ftp_upload")).all()
    assert jobs == ["done"]  # finished once, parked: not failed, not tried again
    assert not local_ftp.exists() or not any(local_ftp.rglob("*HOSPITAL*"))  # nothing written


def test_the_desk_cannot_type_a_slug_longer_than_the_column(local_ftp, desk):  # noqa: F811
    item_id = _closed_story()
    item = desk.get(f"/desk/items/{item_id}").json()["item"]
    long_slug = "031226_JPR_" + "A" * 150 + "_AV_RAM"  # 168
    r = desk.patch(f"/desk/items/{item_id}", json={"version": item["version"], "slug": long_slug})
    assert r.status_code == 422 and "at most 160" in r.text  # a clear refusal, not a database error
    fits = "031226_JPR_" + "A" * 142 + "_AV_RAM"  # 160: fits since 0021
    r = desk.patch(f"/desk/items/{item_id}", json={"version": item["version"], "slug": fits})
    assert r.status_code == 200 and r.json()["item"]["slug"] == fits
