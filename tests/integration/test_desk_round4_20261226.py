"""Owner, 26 Dec 2026: Jaipur Rural's tehsil folders can be picked; a refused Send changes nothing; No Visuals; a video
used on a story already sent reaches Octopus as an update."""
import uuid

import pytest

from tests.integration.test_camera_ingest import DAY, drive as camera_drive  # noqa: F401
from tests.integration.test_desk_decisions import desk  # noqa: F401
from tests.integration.test_districts_only import _set, only  # noqa: F401
from tests.integration.test_save_on_newsroom_drive import drive  # noqa: F401
from tests.integration.test_upload_on_approve import _closed_story, _run

pytestmark = pytest.mark.usefixtures("slug_date_always_trusted")

PLAIN = "031226_JRL_BUS_HADSA_AV_RAM"  # names no tehsil


@pytest.fixture
def rural(drive, only, monkeypatch):  # noqa: F811
    from app.api import desk as desk_api
    from app.db import session_scope
    from app.models import Location
    from app.services import footage
    monkeypatch.setattr(footage, "compute", lambda lister, item: None)
    for t in ("CHOMU(JAIPUR)", "JOBNER (JAIPUR)", "shahpura jaipur"):
        (drive / "JAIPUR RULAR" / "December" / t).mkdir(parents=True)
    desk_api._TEHSILS.clear()
    footage.clear_cache()  # the drive's listings are kept a while
    with session_scope() as db:
        was = db.get(Location, "JRL").ftp_folder
        db.get(Location, "JRL").ftp_folder = "JAIPUR RULAR"
    yield drive
    desk_api._TEHSILS.clear()
    with session_scope() as db:
        db.get(Location, "JRL").ftp_folder = was


def _rural_story(slug=PLAIN):
    iid = _closed_story(slug)
    _set(iid, district_code="JRL", parsed={"date": "2026-12-03"})
    return iid


def test_jaipur_rural_lists_its_tehsil_folders(rural, desk):  # noqa: F811
    r = desk.get("/desk/districts/JRL/places").json()
    assert r["tehsil"] is True
    assert {"folder": "CHOMU(JAIPUR)", "name": "Chomu"} in r["places"]
    assert {"folder": "shahpura jaipur", "name": "Shahpura Jaipur"} in r["places"]
    assert desk.get("/desk/districts/JPR/places").json() == {"places": [], "tehsil": False}


def test_a_picked_tehsil_lets_a_jaipur_rural_story_through(rural, desk):  # noqa: F811
    iid = _rural_story()
    check = desk.post("/desk/send-check", json={"slug": PLAIN, "item_ids": [iid], "district_code": "JRL", "files": True}).json()
    assert "Pick the tehsil in Place" in check["problem"]
    ok = desk.post("/desk/send-check", json={"slug": PLAIN, "item_ids": [iid], "district_code": "JRL", "files": True,
                                             "place": "chomu(jaipur)"}).json()
    assert ok == {"problem": None}
    r = desk.post(f"/desk/items/{iid}/approve", json={"place": "CHOMU(JAIPUR)"})
    assert r.status_code == 200, r.text
    _run()
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        assert db.get(Item, uuid.UUID(iid)).ftp_folder.startswith("/JAIPUR RULAR/December/CHOMU(JAIPUR)/")


def test_a_place_that_is_no_tehsil_is_refused(rural, desk):  # noqa: F811
    iid = _rural_story()
    check = desk.post("/desk/send-check", json={"slug": PLAIN, "item_ids": [iid], "district_code": "JRL", "files": True,
                                                "place": "SANGANER"}).json()
    assert "SANGANER is not a place in Jaipur Rural" in check["problem"]


def test_footage_alone_on_the_drive_needs_no_folder(rural, desk):  # noqa: F811
    r = desk.post("/desk/send-check", json={"slug": PLAIN, "district_code": "JRL", "footage_path": "/JAIPUR RULAR/x"}).json()
    assert r == {"problem": None}


def test_a_slug_sent_today_is_refused_before_anything_is_made(rural, desk, make_user):  # noqa: F811
    from sqlalchemy import func, select

    from app.db import session_scope
    from app.models import Item
    first = _rural_story()
    assert desk.post(f"/desk/items/{first}/approve", json={"place": "CHOMU(JAIPUR)"}).status_code == 200
    r = desk.post("/desk/send-check", json={"slug": PLAIN.lower(), "district_code": "JRL"}).json()
    assert r["problem"].startswith("Another story was sent today with this slug")
    assert desk.post("/desk/send-check", json={"slug": PLAIN, "item_ids": [first]}).json() == {"problem": None}  # itself
    with session_scope() as db:
        before = db.scalar(select(func.count()).select_from(Item))
        reporter = db.scalar(select(Item.reporter_id).where(Item.reporter_id.is_not(None)).limit(1))
    if reporter is None:
        from tests.integration.test_camera_ingest import _reporter
        reporter = _reporter()
    made = desk.post("/desk/items", json={"client_id": str(uuid.uuid4()), "reporter_id": str(reporter), "headline": "Doosri",
                                          "body": "Doosri khabar", "slug": PLAIN})
    assert made.status_code == 409 and "Another story was sent today" in made.json()["detail"]
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Item)) == before  # nothing was made


def test_no_visuals_leaves_the_type_out_of_the_slug(desk):  # noqa: F811
    from tests.integration.test_camera_ingest import _reporter
    rid = _reporter("Nirmal Tiwari")
    r = desk.post("/desk/slug/generate", json={"reporter_id": str(rid), "city_code": "JPR", "story_type": "NONE",
                                                "words": "BUS HADSA"})
    assert r.status_code == 200, r.text
    slug = r.json()["choice"]["slug"]
    assert slug.endswith("_JPR_BUS_HADSA_NIRMAL") and "_AV_" not in slug


def test_a_video_used_after_send_reaches_octopus_as_an_update(desk, camera_drive):  # noqa: F811
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Item, Story, User
    from app.stories import create_story
    camera_drive("LATE.MXF")
    iid = _closed_story("221226_JPR_LATE_AV_RAM")
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(iid))
        item.review_state = "approved"
        create_story(db, item, db.scalar(select(User).limit(1)), "original")
    assert desk.post(f"/desk/items/{iid}/camera", json={"path": f"{DAY}/LATE.MXF"}).status_code == 200
    with session_scope() as db:
        stories = db.scalars(select(Story).where(Story.item_id == uuid.UUID(iid)).order_by(Story.version)).all()
        assert [s.kind for s in stories] == ["original", "update"]
        assert stories[1].title == "UPDATE 221226_JPR_LATE_AV_RAM" and "LATE.MXF" in stories[1].description
    # the same video again changes nothing, so nothing more is sent
    desk.post(f"/desk/items/{iid}/camera", json={"path": f"{DAY}/LATE.MXF"})
    with session_scope() as db:
        assert len(db.scalars(select(Story).where(Story.item_id == uuid.UUID(iid))).all()) == 2


def test_a_video_on_a_story_not_sent_yet_sends_nothing(desk, camera_drive):  # noqa: F811
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Story
    camera_drive("EARLY.MXF")
    iid = _closed_story("221226_JPR_EARLY_AV_RAM")
    assert desk.post(f"/desk/items/{iid}/camera", json={"path": f"{DAY}/EARLY.MXF"}).status_code == 200
    with session_scope() as db:
        assert db.scalars(select(Story).where(Story.item_id == uuid.UUID(iid))).all() == []


def test_a_slug_ends_with_the_reporters_name(desk):  # noqa: F811
    """Owner, 26 Dec 2026: the first name; the full name when two share it; the desk is never asked to type it."""
    from tests.integration.test_camera_ingest import _reporter

    def ending(**who):
        r = desk.post("/desk/slug/generate", json={"city_code": "JPR", "story_type": "AV", "words": "BUS HADSA", **who})
        assert r.status_code == 200 and set(r.json()["choice"]) == {"slug", "subject", "model"}, r.text
        return r.json()["choice"]["slug"].split("_JPR_BUS_HADSA_AV_")[1]
    alone = _reporter("Kamal Kant Vyas")
    assert ending(reporter_id=str(alone)) == "KAMAL"
    assert ending(new_reporter="KAMALMIDDA", new_reporter_name="Kamal Midda") == "KAMAL_MIDDA"  # being added now
    assert ending(new_reporter="NAYA") == "NAYA"  # a desk opened before this version sends no name
    one, two = _reporter("Subhash Jain"), _reporter("Subhash Trivedi Trivedi")
    assert [ending(reporter_id=str(i)) for i in (one, two)] == ["SUBHASH_JAIN", "SUBHASH_TRIVEDI"]
    from app.db import session_scope
    from app.models import Reporter
    with session_scope() as db:
        db.get(Reporter, one).active = False
    assert ending(reporter_id=str(two)) == "SUBHASH"  # nobody else left with that name


def test_several_types_on_one_story(desk):  # noqa: F811
    """Owner, 28 Dec 2026: types are picked like tags; the slug has them all and follows a change."""
    from tests.integration.test_camera_ingest import _reporter
    who = str(_reporter("Kamal Kant Vyas"))

    def made(kind):
        return desk.post("/desk/slug/generate", json={"reporter_id": who, "city_code": "JPR", "story_type": kind, "words": "BUS HADSA"})
    assert made("AV_AVB").json()["choice"]["slug"].endswith("_JPR_BUS_HADSA_AV_AVB_KAMAL")
    assert made("AV_AV").status_code == 422
    iid = desk.post("/desk/items", json={"client_id": str(uuid.uuid4()), "reporter_id": who, "headline": "Bus", "body": "Bus hadsa."}).json()
    iid = iid.get("item", iid)
    for kind in ("AV_AVB", "VO_GFX", "PKG"):  # the words stay, the types follow
        r = desk.patch(f"/desk/items/{iid['id']}", json={"version": iid["version"], "story_type": kind, "slug_subject": "BUS HADSA"})
        assert r.status_code == 200, r.text
        iid = r.json().get("item", r.json())
        assert iid["story_type"] == kind and iid["slug"].endswith(f"_BUS_HADSA_{kind}_KAMAL"), iid["slug"]
