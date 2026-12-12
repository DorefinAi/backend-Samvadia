"""Cloud portal v2 (one shared login): the office side of the submissions that carry a reporter_code
(app/services/portal_cloud.take_shared), against the fake Supabase of test_portal_cloud."""
import uuid
from datetime import datetime, timezone

from tests.integration.test_duplicates import _reporter
from tests.integration.test_portal_cloud import _items, _pull, cloud, desk  # noqa: F401  (fixtures)


def _shared(cloud, **over):  # noqa: F811
    sid = str(uuid.uuid4())
    cloud.subs[sid] = {
        "id": sid, "created_at": datetime.now(timezone.utc).isoformat(), "pulled_at": None,
        "headline": "चौमूं में टैंकर पलटा", "body": "चौमूं में आज सुबह टैंकर पलट गया।", "slug_subject": "tanker overturn",
        "story_type": "121", "status": "sent", "reporter_code": "KAMALKANT", "location_code": "JPR", "location_place": None,
        "slug_date": datetime.now(timezone.utc).astimezone().strftime("%d%m%y"), "portal_slug": None,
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


def test_the_portals_own_slug_is_used_when_it_is_valid(desk, cloud):  # noqa: F811
    sid = _shared(cloud, portal_slug="121226_JPR_TANKER_OVERTURN_121_KAMALKANT", location_place="Chomu")
    assert _pull() == 1
    [item] = _items(sid)
    assert item.slug == "121226_JPR_TANKER_OVERTURN_121_KAMALKANT" and item.sub_location == "Chomu"


def test_a_bad_portal_slug_is_rebuilt_not_trusted(desk, cloud):  # noqa: F811
    sid = _shared(cloud, portal_slug="not a slug")
    assert _pull() == 1
    [item] = _items(sid)
    assert item.slug.endswith("_JPR_TANKER_OVERTURN_121_KAMALKANT")


def test_a_reporter_code_not_on_the_list_still_goes_through_and_is_flagged(desk, cloud):  # noqa: F811
    sid = _shared(cloud, reporter_code="NOBODYX")
    assert _pull() == 1
    [item] = _items(sid)
    assert item.reporter_id is None and "not on the reporter list" in item.sender_name
    assert item.slug.endswith("_121_NOBODYX")  # the code as typed
    assert cloud.subs[sid]["status"] != "refused"


def test_a_hindi_subject_is_never_refused(desk, cloud):  # noqa: F811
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
