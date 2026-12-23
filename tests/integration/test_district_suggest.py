"""Part C2 + C3: a district suggestion for a story with none (shown, never set), the desk's district decision
(POST /desk/items/{id}/district) and the district at Approve (DISTRICT_AT_APPROVE). Real API, migrations and Postgres;
story uploads go to a local folder (local_ftp), no FTP is touched."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)
from tests.integration.test_upload_on_approve import _NewsroomFtp, _run, _state, local_ftp  # noqa: F401

NOW = datetime.now(timezone.utc)
PHONE = "919800003333"
SLUG = "031226_XYZ_CHOMU_TEST_AV_RAM"  # XYZ: a city token that is no district


@pytest.fixture(autouse=True)
def slug_date_always_trusted(monkeypatch):
    """These tests keep a fixed date (031226) in the slug while the story arrives "now": trust it whatever today is."""
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "slug_date_before_days", 100000)


@pytest.fixture
def suggest_on(monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "district_suggest_enabled", True)


@pytest.fixture
def at_approve(monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "district_at_approve", True)


def _message(text, *, phone=PHONE, minutes_ago=1, reporter_id=None):
    """A WhatsApp message through intake (add_message -> annotate). Returns the item id."""
    from app.db import session_scope
    from app.intake import add_message
    from app.models import Reporter

    with session_scope() as db:
        reporter = db.get(Reporter, reporter_id) if reporter_id else None
        item, _, _ = add_message(db, source="whatsapp", external_id=str(uuid.uuid4()), sender_contact=phone,
                                 sender_name="Someone", text=text, received_at=NOW - timedelta(minutes=minutes_ago),
                                 raw={}, conversation_key=phone, reporter=reporter)
        return item.id


def _earlier(district_code, *, phone=PHONE, reporter_id=None, days_ago=1, sources=None, suggestion=None):
    """A closed earlier story of the same sender, with the district it got (or none)."""
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item

    at = NOW - timedelta(days=days_ago)
    with session_scope() as db:
        db.add(Item(org_id=get_settings().org_id, source="whatsapp", sender_contact=phone, conversation_key=phone,
                    reporter_id=reporter_id, headline="पुरानी खबर", body="पुरानी खबर", intake_state="on_ftp",
                    review_state="approved", received_at=at, last_message_at=at, district_code=district_code,
                    tag_sources=sources or {}, district_suggestion=suggestion))


def _row(item_id):
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        item = db.get(Item, item_id)
        return item.district_code, item.district_suggestion, dict(item.tag_sources or {})


def _reporter(phone="919800004444"):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Reporter
    with session_scope() as db:
        r = Reporter(org_id=get_settings().org_id, name="Ram", phone=phone, slug_code="RAM", active=True)
        db.add(r)
        db.flush()
        return r.id


# --- the suggestion, worked out in intake --------------------------------------------------------------------------

def test_dateline_suggestion_is_stored_and_never_set(suggest_on):
    iid = _message("हिंडोली (बूंदी)। कस्बे में बारिश से सड़कें भरीं")
    code, suggestion, _ = _row(iid)
    assert code is None  # shown only, never applied
    assert suggestion == {"code": "BUN", "name": "Bundi", "name_hi": "बूंदी", "source": "dateline",
                          "reason": "dateline हिंडोली"}


@pytest.mark.parametrize("text, expected", [
    ("BUN लाखेरी में हादसा", ("BUN", "start_code")),
    ("आज बारिश हुई और टोंक जिले में पानी भरा", ("TNK", "text")),
    ("लाखेरी। कस्बे में आज बारिश हुई", None),  # an unknown town: no dateline suggestion
    ("आज बारिश हुई, टोंक और बूंदी में पानी भरा", None),  # several districts: none
    ("आज शाम उदयपुर रोड पर जाम लगा", None),  # a street name
    ("आज राजस्थान सरकार ने नई योजना बताई", None),  # a scope, never a district
])
def test_each_message_signal(suggest_on, text, expected):
    _, suggestion, _ = _row(_message(text))
    assert (suggestion and (suggestion["code"], suggestion["source"])) == (expected or None)


def test_the_slug_code_when_the_city_token_set_nothing(suggest_on):
    iid = _message("071226_CTG_BUS_AV_RAM\nआज कुछ हुआ")  # CTG: the brain's code for Chittorgarh, no location alias
    code, suggestion, _ = _row(iid)
    assert code is None and suggestion["code"] == "CHI" and suggestion["source"] == "slug"
    assert suggestion["reason"] == "slug code CTG"


def test_the_senders_usual_district(suggest_on):
    for code in ("BUN", "BUN", "TNK"):
        _earlier(code)
    _earlier(None)  # a story with no district does not count
    _, suggestion, _ = _row(_message("आज कुछ हुआ है यहाँ"))
    assert suggestion["code"] == "BUN" and suggestion["source"] == "sender_usual"
    assert suggestion["reason"] == "sender's usual district (2 of 3 stories)"


@pytest.mark.parametrize("earlier", [
    ["BUN"],  # one story is not a habit
    ["BUN", "BUN", "TNK", "TNK"],  # half is not more than half
])
def test_the_senders_usual_district_needs_two_and_a_majority(suggest_on, earlier):
    for code in earlier:
        _earlier(code)
    assert _row(_message("आज कुछ हुआ है यहाँ"))[1] is None


def test_suggestions_never_count_as_the_senders_district(suggest_on):
    sug = {"code": "BUN", "name": "Bundi", "name_hi": "बूंदी", "source": "text", "reason": "x"}
    for _ in range(3):
        _earlier(None, suggestion=sug)
    _earlier("TNK", sources={"district": "ai"})  # nor would a model's district
    _earlier("TNK", sources={"district": "ai"})
    assert _row(_message("आज कुछ हुआ है यहाँ"))[1] is None


def test_the_senders_usual_district_by_reporter(suggest_on):
    rid = _reporter()  # a reporter with no district of their own
    _earlier("KOT", phone="other1", reporter_id=rid)
    _earlier("KOT", phone="other2", reporter_id=rid)
    _, suggestion, _ = _row(_message("आज कुछ हुआ है यहाँ", phone="919800004444", reporter_id=rid))
    assert suggestion["code"] == "KOT" and suggestion["reason"] == "sender's usual district (2 of 2 stories)"


def test_a_human_decision_is_never_overwritten(suggest_on, desk):  # noqa: F811
    iid = _message("आज बारिश हुई और टोंक जिले में पानी भरा")
    assert desk.post(f"/desk/items/{iid}/district", json={"code": None}).status_code == 200
    _message("हिंडोली (बूंदी)। और खबर")  # a later message in the same story, with a dateline
    from app.db import session_scope
    from app.intake import assign_district
    from app.models import Item
    with session_scope() as db:  # a slug city token later on: the rules still keep out
        item = db.get(Item, iid)
        item.parsed = {"city_token": "JPR"}
        assign_district(db, item)
    code, suggestion, sources = _row(iid)
    assert code is None and suggestion is None and sources["district"] == "human"


def test_the_suggestion_is_cleared_once_a_district_is_set(suggest_on, desk):  # noqa: F811
    iid = _message("आज बारिश हुई और टोंक जिले में पानी भरा")
    assert _row(iid)[1]["code"] == "TNK"
    item = desk.get(f"/desk/items/{iid}").json()["item"]
    assert item["district_suggestion"]["code"] == "TNK" and item["district_decided"] is False
    version = item["version"]
    r = desk.patch(f"/desk/items/{iid}", json={"version": version, "district_code": "BUN"})  # Edit tags
    assert r.status_code == 200, r.text
    assert r.json()["item"]["district_suggestion"] is None and _row(iid)[1] is None


def test_the_suggestion_is_cleared_when_the_reporter_sets_the_district(suggest_on, desk):  # noqa: F811
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Reporter
    iid = _message("आज बारिश हुई और टोंक जिले में पानी भरा")
    with session_scope() as db:
        r = Reporter(org_id=get_settings().org_id, name="Sita", slug_code="SITA", district_code="AJM", city_code="AJM",
                     active=True)
        db.add(r)
        db.flush()
        rid = str(r.id)
    version = desk.get(f"/desk/items/{iid}").json()["item"]["version"]
    assert desk.patch(f"/desk/items/{iid}", json={"version": version, "reporter_id": rid}).status_code == 200
    assert _row(iid)[:2] == ("AJM", None)


# --- the desk's district decision -----------------------------------------------------------------------------------

def test_set_a_district(suggest_on, desk):  # noqa: F811
    iid = _message("आज बारिश हुई और टोंक जिले में पानी भरा")
    r = desk.post(f"/desk/items/{iid}/district", json={"code": "bun"})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["district"]["code"] == "BUN" and item["district_decided"] is True
    assert item["district_suggestion"] is None and item["brain_tags"]["district"]["source"] == "human"
    assert item["slug"] is None  # the slug is not touched
    assert _row(iid) == ("BUN", None, {"district": "human", "district_none": False})
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Audit
    with session_scope() as db:
        assert db.scalars(select(Audit.action).where(Audit.target_id == str(iid))).all() == ["item.district"]


def test_no_district_is_a_decision_too(suggest_on, desk):  # noqa: F811
    iid = _message("आज बारिश हुई और टोंक जिले में पानी भरा")
    item = desk.post(f"/desk/items/{iid}/district", json={"code": None}).json()["item"]
    assert item["district"] is None and item["district_decided"] is True and item["district_suggestion"] is None
    assert _row(iid) == (None, None, {"district": "human", "district_none": True})


@pytest.fixture
def inactive_tonk():
    from app.db import session_scope
    from app.models import Location
    with session_scope() as db:
        db.get(Location, "TNK").active = False
    yield
    with session_scope() as db:  # locations are kept between tests: put it back
        db.get(Location, "TNK").active = True


@pytest.mark.parametrize("body", [{"code": "NOPE"}, {"code": "STATE"}, {}, {"code": "TOOLONGCODE"}])
def test_set_district_refuses_unknown_codes(desk, body):  # noqa: F811
    iid = _message("आज कुछ हुआ है यहाँ")
    assert desk.post(f"/desk/items/{iid}/district", json=body).status_code == 422
    assert _row(iid)[2] == {}


def test_set_district_refuses_an_inactive_code(desk, inactive_tonk):  # noqa: F811
    iid = _message("आज कुछ हुआ है यहाँ")
    assert desk.post(f"/desk/items/{iid}/district", json={"code": "TNK"}).status_code == 422


def test_set_district_only_while_undecided(desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    iid = _message("आज कुछ हुआ है यहाँ")
    with session_scope() as db:
        db.get(Item, iid).review_state = "rejected"
    r = desk.post(f"/desk/items/{iid}/district", json={"code": "BUN"})
    assert r.status_code == 409 and _row(iid)[0] is None
    assert desk.post(f"/desk/items/{uuid.uuid4()}/district", json={"code": "BUN"}).status_code == 404


def test_set_district_needs_review_rights(make_user):
    from fastapi.testclient import TestClient

    from app.main import app
    from tests.integration.conftest import PASSWORD
    iid = _message("आज कुछ हुआ है यहाँ")
    make_user("viewer1", "reporter")
    client = TestClient(app)
    r = client.post("/auth/login", json={"username": "viewer1", "password": PASSWORD})
    if r.status_code == 200:
        client.headers["X-CSRF"] = r.json()["csrf_token"]
    assert client.post(f"/desk/items/{iid}/district", json={"code": "BUN"}).status_code in (401, 403)


# --- the district at Approve ----------------------------------------------------------------------------------------

def _closed(monkeypatch, body="तीन घायल"):
    """A closed WhatsApp story with no district, waiting for Approve (FTP_UPLOAD_ON=approve); the newsroom FTP has
    Jaipur's December day folders."""
    from app.config import get_settings
    from app.db import session_scope
    from app.intake import finalize
    from app.models import Item
    from app.services import footage, ftp

    monkeypatch.setattr(get_settings(), "ftp_host", "newsroom")
    monkeypatch.setattr(ftp, "connect", lambda: _NewsroomFtp())
    monkeypatch.setattr(footage, "compute", lambda lister, item: None)
    with session_scope() as db:
        item = Item(org_id=get_settings().org_id, source="whatsapp", headline="चौमूं बस हादसा", body=body,
                    reporter_slug=SLUG, intake_state="collecting", review_state="pending", kind="story",
                    conversation_key=str(uuid.uuid4()), received_at=NOW - timedelta(minutes=10),
                    last_message_at=NOW - timedelta(minutes=10), parsed={"date": "2026-12-03"},
                    district_suggestion={"code": "JPR", "name": "Jaipur", "name_hi": "जयपुर", "source": "text",
                                         "reason": "named in the text: जयपुर"})
        db.add(item)
        db.flush()
        finalize(db, item)
        return str(item.id)


def test_approve_without_a_district_is_refused_with_the_suggestion(local_ftp, desk, at_approve, suggest_on,  # noqa: F811
                                                                   monkeypatch):
    iid = _closed(monkeypatch)
    r = desk.post(f"/desk/items/{iid}/approve", json={})
    assert r.status_code == 409
    assert r.json()["detail"] == {
        "code": "district_needed", "message": "Pick the story's district, or choose No district (Vartamaan_DND).",
        "suggestion": {"code": "JPR", "name": "Jaipur", "name_hi": "जयपुर", "source": "text",
                       "reason": "named in the text: जयपुर"}}
    assert desk.get(f"/desk/items/{iid}").json()["item"]["review_state"] == "pending"


def test_the_refusal_has_no_suggestion_when_suggestions_are_off(local_ftp, desk, at_approve, monkeypatch):  # noqa: F811
    iid = _closed(monkeypatch)
    r = desk.post(f"/desk/items/{iid}/approve", json={})
    assert r.status_code == 409 and r.json()["detail"]["suggestion"] is None


def test_approve_with_a_district_saves_in_the_districts_folder(local_ftp, desk, at_approve, monkeypatch):  # noqa: F811
    iid = _closed(monkeypatch)
    r = desk.post(f"/desk/items/{iid}/approve", json={"district_code": "JPR"})
    assert r.status_code == 200, r.text
    assert r.json()["item"]["district"]["code"] == "JPR" and r.json()["item"]["district_decided"] is True
    _run()
    state, slug, folder = _state(iid)
    assert state == "on_ftp" and folder == f"/Jaipur/DEC/031226/{slug}"
    assert (local_ftp / "Jaipur" / "DEC" / "031226" / slug).is_dir()
    assert not (local_ftp / "Vartamaan_DND").exists()
    from sqlalchemy import text

    from app.db import session_scope
    with session_scope() as db:  # the label: the district the desk picked; the snapshot: the story before it
        final, before = db.execute(text("SELECT final_tags->>'district', snapshot->'district' FROM decisions "
                                        "WHERE item_id = :i"), {"i": iid}).one()
    assert final == "JPR" and before is None


def test_approve_with_no_district_saves_in_vartamaan_dnd(local_ftp, desk, at_approve, monkeypatch):  # noqa: F811
    iid = _closed(monkeypatch)
    r = desk.post(f"/desk/items/{iid}/approve", json={"no_district": True})
    assert r.status_code == 200, r.text
    _run()
    state, slug, folder = _state(iid)
    assert state == "on_ftp" and folder == f"/Vartamaan_DND/{slug}"
    assert (local_ftp / "Vartamaan_DND" / slug).is_dir()
    assert _row(uuid.UUID(iid))[2]["district"] == "human"


def test_a_no_district_decision_made_earlier_approves(local_ftp, desk, at_approve, monkeypatch):  # noqa: F811
    iid = _closed(monkeypatch)
    assert desk.post(f"/desk/items/{iid}/district", json={"code": None}).status_code == 200
    assert desk.post(f"/desk/items/{iid}/approve", json={}).status_code == 200


def test_a_story_with_a_district_approves_as_before(local_ftp, desk, at_approve, monkeypatch):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    iid = _closed(monkeypatch)
    with session_scope() as db:
        db.get(Item, uuid.UUID(iid)).district_code = "JPR"
    assert desk.post(f"/desk/items/{iid}/approve", json={}).status_code == 200


@pytest.mark.parametrize("body", [{"district_code": "NOPE"}, {"district_code": "JPR", "no_district": True}])
def test_approve_refuses_a_bad_district_choice(local_ftp, desk, at_approve, monkeypatch, body):  # noqa: F811
    iid = _closed(monkeypatch)
    assert desk.post(f"/desk/items/{iid}/approve", json=body).status_code == 422
    assert desk.get(f"/desk/items/{iid}").json()["item"]["review_state"] == "pending"


# --- both switches off: as before -----------------------------------------------------------------------------------

def test_switches_off_change_nothing(local_ftp, desk, monkeypatch):  # noqa: F811
    iid = _message("आज बारिश हुई और टोंक जिले में पानी भरा")
    assert _row(iid) == (None, None, {})  # nothing worked out
    meta = desk.get("/desk/meta").json()
    assert meta["district"] == {"suggest": False, "at_approve": False, "no_district": True}
    closed = _closed(monkeypatch)  # a stored suggestion is not shown
    item = desk.get(f"/desk/items/{closed}").json()["item"]
    assert item["district_suggestion"] is None and item["district_decided"] is False
    r = desk.post(f"/desk/items/{closed}/approve", json={"no_district": True})  # ignored with the switch off
    assert r.status_code == 200, r.text
    assert _row(uuid.UUID(closed))[2] == {}
    _run()
    assert _state(closed)[2].startswith("/Vartamaan_DND/")


def test_meta_shows_the_switches(desk, suggest_on, at_approve):  # noqa: F811
    assert desk.get("/desk/meta").json()["district"] == {"suggest": True, "at_approve": True, "no_district": True}


def test_the_desk_list_carries_the_suggestion(suggest_on, desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    iid = _message("आज बारिश हुई और टोंक जिले में पानी भरा")
    with session_scope() as db:
        db.get(Item, iid).intake_state = "ready"  # the list leaves out stories still collecting
    items = desk.get("/desk/items").json()["items"]
    row = next(i for i in items if i["id"] == str(iid))
    assert row["district_suggestion"]["code"] == "TNK" and row["district_decided"] is False


# --- review fixes (7 Dec 2026) -------------------------------------------------------------------------------------

def test_tags_right_on_a_story_with_no_district_is_not_a_no_district_decision(local_ftp, desk, at_approve,  # noqa: F811
                                                                               suggest_on, monkeypatch):
    iid = _closed(monkeypatch)
    version = desk.get(f"/desk/items/{iid}").json()["item"]["version"]
    from app.brain.tags import TAGS
    r = desk.patch(f"/desk/items/{iid}", json={"version": version, "confirm_tags": list(TAGS)})
    assert r.status_code == 200, r.text
    assert r.json()["item"]["district_decided"] is False
    assert r.json()["item"]["district_suggestion"]["code"] == "JPR"  # still offered
    r = desk.post(f"/desk/items/{iid}/approve", json={"tags_confirmed": True})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "district_needed"
    from app.db import session_scope
    from app.intake import assign_district
    from app.models import Item
    with session_scope() as db:  # the rules may still set the district later
        item = db.get(Item, uuid.UUID(iid))
        item.parsed = {**(item.parsed or {}), "city_token": "TNK"}
        assign_district(db, item)
    code, _, sources = _row(uuid.UUID(iid))
    assert code == "TNK" and "district" not in sources  # the rules' district, not a desk pick


def test_no_district_on_a_story_with_a_rule_district(suggest_on, desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    iid = _message("आज कुछ हुआ है यहाँ")
    with session_scope() as db:
        db.get(Item, iid).district_code = "BUN"  # set by the rules
    item = desk.post(f"/desk/items/{iid}/district", json={"code": None}).json()["item"]
    assert item["district"] is None and item["district_decided"] is True
    assert _row(iid) == (None, None, {"district": "human", "district_none": True})


def test_the_same_district_decision_again_changes_nothing(desk):  # noqa: F811
    iid = _message("आज कुछ हुआ है यहाँ")
    v1 = desk.post(f"/desk/items/{iid}/district", json={"code": "BUN"}).json()["item"]["version"]
    v2 = desk.post(f"/desk/items/{iid}/district", json={"code": "BUN"}).json()["item"]["version"]
    assert v1 == v2
    from sqlalchemy import func, select

    from app.db import session_scope
    from app.models import Audit
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Audit).where(Audit.target_id == str(iid))) == 1


def test_approve_with_the_current_human_district_writes_no_audit(local_ftp, desk, at_approve, monkeypatch):  # noqa: F811
    iid = _closed(monkeypatch)
    assert desk.post(f"/desk/items/{iid}/district", json={"code": "JPR"}).status_code == 200
    assert desk.post(f"/desk/items/{iid}/approve", json={"district_code": "JPR"}).status_code == 200
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Audit
    with session_scope() as db:
        assert db.scalars(select(Audit.action).where(Audit.target_id == iid,
                                                     Audit.action == "item.district")).all() == ["item.district"]


def test_no_district_for_a_story_with_a_district_is_refused(local_ftp, desk, at_approve, monkeypatch):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    iid = _closed(monkeypatch)
    with session_scope() as db:
        db.get(Item, uuid.UUID(iid)).district_code = "JPR"
    r = desk.post(f"/desk/items/{iid}/approve", json={"no_district": True})
    assert r.status_code == 422 and "no_district" in r.json()["detail"]
    assert _row(uuid.UUID(iid))[0] == "JPR"


def test_district_code_and_no_district_together_are_refused(local_ftp, desk, at_approve, monkeypatch):  # noqa: F811
    iid = _closed(monkeypatch)
    r = desk.post(f"/desk/items/{iid}/approve", json={"district_code": "JPR", "no_district": True})
    assert r.status_code == 422 and r.json()["detail"] == "Send district_code or no_district, not both."


def test_a_referral_is_not_the_place_and_the_senders_district_wins(suggest_on):
    assert _row(_message("लाखेरी में हादसा, घायल को जयपुर रेफर किया"))[1] is None
    _earlier("BUN", phone="919800005555")
    _earlier("BUN", phone="919800005555")
    _, suggestion, _ = _row(_message("लाखेरी में हादसा, घायल को जयपुर रेफर किया", phone="919800005555"))
    assert suggestion["code"] == "BUN" and suggestion["source"] == "sender_usual"


def test_the_senders_district_beats_a_stray_mention(suggest_on):
    _earlier("BUN")
    _earlier("BUN")
    _, suggestion, _ = _row(_message("आज बारिश हुई और टोंक से आए लोग फंसे"))
    assert suggestion["code"] == "BUN" and suggestion["source"] == "sender_usual"


def test_quota_is_not_kota(suggest_on):
    assert _row(_message("पंचायत को आरक्षण कोटा नहीं मिला"))[1] is None


def test_an_email_subject_is_not_the_first_line(suggest_on):
    from app.db import session_scope
    from app.intake import add_message
    with session_scope() as db:
        item, _, _ = add_message(db, source="outlook", external_id=str(uuid.uuid4()), sender_contact="a@example.com",
                                 sender_name="A", text="टोंक, 7 दिसंबर। जिले में बारिश", received_at=NOW,
                                 raw={"subject": "जयपुर बारिश"}, conversation_key="conv-email-1", reporter=None,
                                 subject="जयपुर बारिश")
        iid = item.id
    _, suggestion, _ = _row(iid)
    assert (suggestion["code"], suggestion["source"]) == ("TNK", "dateline")


# --- second review (8 Dec 2026) ------------------------------------------------------------------------------------

def test_the_desks_own_picks_do_not_make_a_senders_usual_district(suggest_on):
    _earlier("BUN", sources={"district": "human"})  # a "Use" the desk clicked: not the sender's own record
    _earlier("BUN", sources={"district": "human"})
    assert _row(_message("आज कुछ हुआ है यहाँ"))[1] is None
    _earlier("TNK")  # typed slug / reporter record (tag source rule): these count
    _earlier("TNK")
    _, suggestion, _ = _row(_message("आज कुछ हुआ है यहाँ", phone="919800003333", minutes_ago=0))
    assert suggestion["code"] == "TNK" and suggestion["reason"] == "sender's usual district (2 of 2 stories)"


def test_a_slug_line_then_a_dateline(suggest_on):
    _, suggestion, _ = _row(_message("071226_XYZ_BARISH_AV_RAM\nटोंक। जिले में बारिश हुई"))
    assert (suggestion["code"], suggestion["source"]) == ("TNK", "dateline")


def test_editing_the_text_redoes_the_suggestion(suggest_on, desk):  # noqa: F811
    iid = _message("आज कुछ हुआ है यहाँ")
    assert _row(iid)[1] is None
    version = desk.get(f"/desk/items/{iid}").json()["item"]["version"]
    r = desk.patch(f"/desk/items/{iid}", json={"version": version, "body": "टोंक। जिले में बारिश हुई"})
    assert r.status_code == 200, r.text
    assert r.json()["item"]["district_suggestion"]["code"] == "TNK"
    # once the desk decided, an edit leaves it alone
    item = desk.post(f"/desk/items/{iid}/district", json={"code": None}).json()["item"]
    r = desk.patch(f"/desk/items/{iid}", json={"version": item["version"], "body": "बूंदी। जिले में बारिश"})
    assert r.status_code == 200 and _row(iid)[1] is None and r.json()["item"]["district_suggestion"] is None


def test_set_district_checks_the_version(desk):  # noqa: F811
    iid = _message("आज कुछ हुआ है यहाँ")
    version = desk.get(f"/desk/items/{iid}").json()["item"]["version"]
    r = desk.post(f"/desk/items/{iid}/district", json={"code": "BUN", "version": version - 1})
    assert r.status_code == 409 and r.json()["detail"] == "Someone else changed this story. Reload it and try again."
    assert _row(iid)[0] is None
    r = desk.post(f"/desk/items/{iid}/district", json={"code": "BUN", "version": version})
    assert r.status_code == 200 and r.json()["item"]["version"] == version + 1
    assert desk.post(f"/desk/items/{iid}/district", json={"code": "TNK"}).status_code == 200  # version optional
