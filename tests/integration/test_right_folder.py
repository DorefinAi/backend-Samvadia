"""The right district folder (22 Dec 2026): a story without a district takes the one its sender's own slugs nearly always
name, and the desk may add a reporter, but only with a district."""
import pytest

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)
from tests.integration.test_district_suggest import PHONE, _message, _reporter, _row, slug_date_always_trusted  # noqa: F401


def _slugs(*tokens, phone=PHONE, reporter_id=None):
    for n, token in enumerate(tokens):
        _message(f"031226_{token}_FIRE{n}_AV_RAM", phone=phone, minutes_ago=100 - n, reporter_id=reporter_id)


@pytest.mark.parametrize("tokens, expected", [
    (("TNK", "TNK", "TNK"), "TNK"),
    (("TNK", "TNK"), None),  # too few to be sure
    (("TNK", "TNK", "TNK", "BUN"), None),  # not nearly always the same one
])
def test_a_story_takes_the_district_the_senders_slugs_name(tokens, expected):
    _slugs(*tokens)
    assert _row(_message("आज सुबह बारिश हुई", minutes_ago=1))[0] == expected


def test_it_counts_for_a_saved_reporter_without_a_district():
    reporter = _reporter()
    _slugs("TNK", "TNK", "TNK", reporter_id=reporter)
    assert _row(_message("आज सुबह बारिश हुई", reporter_id=reporter))[0] == "TNK"


def test_a_filled_in_district_is_no_evidence_and_another_sender_does_not_count():
    _slugs("TNK", "TNK", "TNK")
    assert _row(_message("आज सुबह बारिश हुई", phone="919800005555"))[0] is None


def test_the_storys_own_slug_wins_over_the_usual_district():
    _slugs("TNK", "TNK", "TNK")
    assert _row(_message("031226_BUN_HADSA_AV_RAM"))[0] == "BUN"


def test_the_desk_adds_a_reporter_with_a_district_only(desk):  # noqa: F811
    body = {"name": "Naya Reporter", "slug_code": "NAYA"}
    assert desk.post("/desk/reporters", json=body).status_code == 422
    r = desk.post("/desk/reporters", json={**body, "district_code": "TNK"})
    assert r.status_code == 200 and r.json()["reporter"]["district_code"] == "TNK"
    again = desk.post("/desk/reporters", json={"name": "naya reporter ", "slug_code": "NAYA2", "district_code": "TNK"})
    assert again.status_code == 409


@pytest.mark.parametrize("extra", [{"phones": ["9811111111"]}, {"phone": "9811111111"}, {"emails": ["a@b.in"]}, {"email": "a@b.in"}])
def test_the_desk_cannot_set_numbers_or_addresses(desk, extra):  # noqa: F811
    r = desk.post("/desk/reporters", json={"name": "Naya", "slug_code": "NAYA", "district_code": "TNK", **extra})
    assert r.status_code == 403


def test_the_desk_still_cannot_edit_a_reporter(desk):  # noqa: F811
    assert desk.patch(f"/desk/reporters/{_reporter()}", json={"name": "Other"}).status_code == 403


def test_a_reporter_being_added_is_already_in_the_slug(desk):  # noqa: F811
    r = desk.post("/desk/slug/generate", json={"words": "FIRE", "city_code": "KOT", "story_type": "AV", "new_reporter": "testnaya"})
    assert r.status_code == 200 and r.json()["choice"]["slug"].endswith("_KOT_FIRE_AV_TESTNAYA")
    assert desk.post("/desk/slug/generate", json={"words": "FIRE", "new_reporter": "../x"}).status_code == 422


def test_a_slug_with_an_unknown_city_is_no_evidence():
    reporter = _reporter()
    _slugs("XYZ", "XYZ", "XYZ", reporter_id=reporter)
    assert _row(_message("आज सुबह बारिश हुई", reporter_id=reporter))[0] is None


def test_a_code_in_use_or_used_before_is_never_shared_and_only_name_and_district_are_taken(desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Reporter
    old = _reporter()  # RAM
    with session_scope() as db:
        db.get(Reporter, old).active = False
    r = desk.post("/desk/reporters", json={"name": "Another", "slug_code": "RAM", "district_code": "TNK", "city_code": "ABCDE",
                                           "district": "Udaipur", "active": False}).json()["reporter"]
    assert (r["slug_code"], r["city_code"], r["district"], r["active"]) == ("RAM2", "TNK", None, True)


@pytest.mark.parametrize("name, status", [("   ", 422), ("Naya  Reporter", 409), ("Naya\u200b Reporter", 409), ("NAYA\u00a0reporter", 409)])
def test_blank_and_look_alike_names_are_refused(desk, name, status):  # noqa: F811
    assert desk.post("/desk/reporters", json={"name": "Naya Reporter", "slug_code": "NAYA", "district_code": "TNK"}).status_code == 200
    assert desk.post("/desk/reporters", json={"name": name, "slug_code": "NAYA", "district_code": "TNK"}).status_code == status


@pytest.mark.parametrize("slug, expected", [
    ("031226_bhawani mandi _ Delhi Mumbai 8 len per bus palti _av _paras jain _TNK 4", "TNK"),  # Delhi is a road's name
    ("031226_BUN_HADSA_TNK_AV_RAM", "BUN"),  # the place typed first is the story's, home named later or not
    ("031226_CM_KOTA_DAURA_AV_RAM", "KOT"),  # the reporter's own district is not in the slug
])
def test_a_road_or_name_in_the_slug_is_not_the_district_when_the_reporters_own_is_there_too(slug, expected):
    from app.db import session_scope
    from app.models import Reporter
    reporter = _reporter()
    with session_scope() as db:
        db.get(Reporter, reporter).district_code = "TNK"
    assert _row(_message(slug, reporter_id=reporter))[0] == expected
