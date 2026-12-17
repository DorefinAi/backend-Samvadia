"""Cloud portal v2 (one shared login): the office side of the submissions that carry a reporter_code
(app/services/portal_cloud.take_shared), against the fake Supabase of test_portal_cloud."""
import uuid
from datetime import datetime, timedelta, timezone

from tests.integration.test_duplicates import _reporter
from tests.integration.test_portal_cloud import _items, _pull, cloud, desk  # noqa: F401  (fixtures)


def _shared(cloud, **over):  # noqa: F811
    sid = str(uuid.uuid4())
    cloud.subs[sid] = {
        "id": sid, "created_at": datetime.now(timezone.utc).isoformat(), "pulled_at": None,
        "headline": "चौमूं में टैंकर पलटा", "body": "चौमूं में आज सुबह टैंकर पलट गया।", "slug_subject": "tanker overturn",
        "story_type": "121", "status": "sent", "reporter_code": "KAMALKANT", "location_code": "JPR", "location_place": None,
        "slug_date": datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d%m%y"), "portal_slug": None,
        "portal_reporters": {"office_reporter_id": None, "active": True}, **over}
    return sid


def test_a_shared_login_story_is_pulled_without_a_linked_reporter(desk, cloud):  # noqa: F811
    rep = _reporter("KAMALKANT")
    sid = _shared(cloud)
    assert _pull() == 1
    [item] = _items(sid)
    assert item.reporter_id == rep and item.story_type == "121" and item.district_code == "JPR"
    assert item.headline == "चौमूं में टैंकर पलटा" and item.body == "चौमूं में आज सुबह टैंकर पलट गया।"
    assert item.slug.endswith("_JPR_TANKER_OVERTURN_121_KAMALKANT")  # built here: the portal sent no slug
    assert cloud.subs[sid]["pulled_at"] and cloud.subs[sid]["status"] in ("received", "with_desk")


def test_the_portals_own_slug_is_used_when_it_agrees(desk, cloud):  # noqa: F811
    _reporter("KAMALKANT")
    day = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d%m%y")
    sid = _shared(cloud, portal_slug=f"{day}_JPR_TANKER_OVERTURN_121_KAMALKANT", location_place="  Chomu \x00 ")
    assert _pull() == 1
    [item] = _items(sid)
    assert item.slug == f"{day}_JPR_TANKER_OVERTURN_121_KAMALKANT" and item.sub_location == "Chomu"


def test_a_portal_slug_that_disagrees_with_the_submission_is_rebuilt(desk, cloud):  # noqa: F811
    _reporter("KAMALKANT")
    day = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d%m%y")
    for bad in ("not a slug", f"{day}_JPR_X_AV_KAMALKANT", f"{day}_UDR_X_121_KAMALKANT", f"{day}_JPR_X_121_SOMEONEELSE",
                "010101_JPR_X_121_KAMALKANT"):
        sid = _shared(cloud, portal_slug=bad)
        assert _pull() == 1
        [item] = _items(sid)
        assert item.slug == f"{day}_JPR_TANKER_OVERTURN_121_KAMALKANT", bad


def test_a_reporter_code_not_on_the_list_goes_to_the_desk_without_a_slug(desk, cloud):  # noqa: F811
    from app.db import session_scope
    from app.intake import finalize
    from app.models import Item
    sid = _shared(cloud, reporter_code="NOBODYX")
    assert _pull() == 1
    [item] = _items(sid)
    assert item.reporter_id is None and "not on the reporter list" in item.sender_name and item.slug is None
    assert item.district_code == "JPR"
    with session_scope() as db:
        finalize(db, db.get(Item, item.id))
        assert db.get(Item, item.id).intake_state == "needs_desk" and db.get(Item, item.id).slug is None
    assert cloud.subs[sid]["status"] != "refused"


def test_two_reporters_with_one_code_go_to_the_desk(desk, cloud):  # noqa: F811
    _reporter("TWINCODE")
    _reporter("TWINCODE")
    sid = _shared(cloud, reporter_code="TWINCODE")
    assert _pull() == 1
    [item] = _items(sid)
    assert item.reporter_id is None and item.slug is None and "More than one" in (item.intake_note or "")


def test_an_unknown_or_inactive_district_gets_no_slug(desk, cloud):  # noqa: F811
    from app.db import session_scope
    from app.models import Location
    _reporter("KAMALKANT")
    with session_scope() as db:
        db.merge(Location(code="OFFQQ", name="Switched off", active=False))
    for code in ("ZZZZZ", "OFFQQ"):
        sid = _shared(cloud, location_code=code)
        assert _pull() == 1
        [item] = _items(sid)
        assert item.district_code is None and item.slug is None, code


def test_a_blank_reporter_code_is_not_refused(desk, cloud):  # noqa: F811
    sid = _shared(cloud, reporter_code="")
    assert _pull() == 1
    [item] = _items(sid)
    assert item.reporter_id is None and cloud.subs[sid]["status"] != "refused" and cloud.subs[sid]["pulled_at"]


def test_a_matched_reporter_is_marked_as_typed_not_verified(desk, cloud):  # noqa: F811
    _reporter("KAMALKANT")
    sid = _shared(cloud)
    _pull()
    [item] = _items(sid)
    assert "code typed on the shared login" in item.sender_name and item.sender_contact is None


def test_a_wrong_typed_field_is_refused_not_retried_forever(desk, cloud):  # noqa: F811
    sid = _shared(cloud, location_place=["Chomu"])
    assert _pull() == 1
    assert _items(sid) == [] and cloud.subs[sid]["status"] == "refused" and cloud.subs[sid]["pulled_at"]
    sid = _shared(cloud, headline=None)
    assert _pull() == 1 and cloud.subs[sid]["status"] == "refused"


def test_a_hindi_subject_is_never_refused(desk, cloud):  # noqa: F811
    _reporter("KAMALKANT")
    sid = _shared(cloud, slug_subject="टैंकर पलटा")
    assert _pull() == 1
    [item] = _items(sid)
    assert item.slug and "_JPR_" in item.slug and "PALTA" in item.slug  # the Hindi subject is transliterated
    assert cloud.subs[sid]["status"] != "refused"


def test_a_story_without_a_subject_waits_for_the_desk(desk, cloud):  # noqa: F811
    sid = _shared(cloud, slug_subject=None, reporter_code="NOBODYY")
    assert _pull() == 1
    [item] = _items(sid)
    assert item.slug is None
    from app.db import session_scope
    from app.intake import finalize
    from app.models import Item
    from app.tasks import portal_status
    with session_scope() as db:
        finalize(db, db.get(Item, item.id))  # an unknown sender with no subject: no slug, the desk sets it
        assert db.get(Item, item.id).intake_state == "needs_desk"
    from tests.integration.test_portal_cloud import _run
    _run(portal_status, item.id)
    assert cloud.subs[sid]["status"] == "with_desk"


def test_the_old_per_reporter_path_is_unchanged(desk, cloud):  # noqa: F811
    rep = _reporter(f"P{uuid.uuid4().hex[:6].upper()}")
    sid = cloud.add(rep)
    assert _pull() == 1
    [item] = _items(sid)
    assert item.reporter_id == rep


def test_nothing_to_send_switches_nothing_off(desk, cloud, monkeypatch):  # noqa: F811
    import pytest
    from app.db import session_scope
    from app.services import portal_cloud
    cloud.locations["KEEP"] = {"code": "KEEP", "active": True}
    with session_scope() as db:
        class _None:
            def all(self):
                return []
        monkeypatch.setattr(db, "scalars", lambda *a, **k: _None())
        with pytest.raises(ValueError, match="nothing sent"):
            portal_cloud.sync_locations(db)
    assert cloud.locations["KEEP"]["active"] is True


def test_a_district_switched_off_in_the_portal_stays_off(desk, cloud):  # noqa: F811
    from app.db import session_scope
    from app.services import portal_cloud
    cloud.locations["JPR"] = {"code": "JPR", "active": False}
    with session_scope() as db:
        portal_cloud.sync_locations(db)
    assert cloud.locations["JPR"]["active"] is False


def test_the_locations_are_copied_and_bad_codes_reported(desk, cloud):  # noqa: F811
    from app.db import session_scope
    from app.models import Location
    from sqlalchemy import delete

    from app.services import portal_cloud
    try:
        with session_scope() as db:
            db.execute(delete(Location).where(Location.code.in_(("X1", "OFFZZ"))))  # left by an earlier run
            db.add(Location(code="X1", name="Bad code", active=True))
            db.add(Location(code="OFFZZ", name="Off", active=False))
            db.flush()
            sent, skipped, gone = portal_cloud.sync_locations(db)
            assert "JPR" in sent and "X1" in skipped and "OFFZZ" not in sent
    finally:  # districts are not emptied between tests (conftest keeps them): leave none behind
        with session_scope() as db:
            db.execute(delete(Location).where(Location.code.in_(("X1", "OFFZZ"))))
    assert "JPR" in cloud.locations and cloud.locations["JPR"]["active"] is True
    assert cloud.locations["JPR"]["name"] and "X1" not in cloud.locations


def test_a_district_the_office_dropped_is_switched_off_in_the_portal(desk, cloud):  # noqa: F811
    from app.db import session_scope
    from app.services import portal_cloud
    cloud.locations["OLDX"] = {"code": "OLDX", "active": True}
    with session_scope() as db:
        _, _, gone = portal_cloud.sync_locations(db)
    assert gone == ["OLDX"] and cloud.locations["OLDX"]["active"] is False


def test_the_shared_login_is_made_once_with_no_linked_reporter(desk, cloud):  # noqa: F811
    import pytest
    from app.services import portal_cloud
    password = portal_cloud.set_shared_login()
    assert len(password) == portal_cloud.PASSWORD_LENGTH
    [user] = cloud.users.values()
    assert user["email"] == "reporter@reporters.vartamaanai.com" and user["password"] == password
    [profile] = cloud.profiles.values()
    assert profile["username"] == "REPORTER" and profile["active"] is True
    with pytest.raises(ValueError, match="already has a login"):
        portal_cloud.set_shared_login()
    new = portal_cloud.set_shared_login(reset=True)
    assert new != password and list(cloud.users.values())[0]["password"] == new
