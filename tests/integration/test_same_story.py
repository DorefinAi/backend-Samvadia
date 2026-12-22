"""Same story? suggestions (app/services/same_story.py): what is offered, what is not, and that an offer can be combined."""
import uuid

import pytest

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)
from tests.integration.test_merge import _merge, _reporter, _story

pytestmark = pytest.mark.usefixtures("slug_date_always_trusted")
TEXT = "जयपुर में बस और ट्रक की टक्कर के बाद राहत कार्य जारी रहा और अधिकारियों ने मौके का जायजा लिया। " * 4


@pytest.fixture
def ram(desk):  # noqa: F811
    return _reporter()


def _files(ram, ago, **kw):
    return _story("", minutes_ago=ago, reporter_id=ram, slug=None, **{"headline": "photo", **kw})


def _text(ram, ago, body=TEXT, **kw):
    return _story(body, minutes_ago=ago, reporter_id=ram, **{"slug": None, "source": "outlook", "files": 0, **kw})


def _ask(desk, *ids):  # noqa: F811
    r = desk.get("/desk/same-story", params={"ids": ",".join(ids)})
    assert r.status_code == 200, r.text
    return r.json()["items"]


def _ids(answer):
    return [s["id"] for s in answer["stories"]]


def test_whatsapp_photos_and_the_mail_with_the_text(desk, ram):  # noqa: F811
    f, t = _files(ram, 30), _text(ram, 10)
    got = _ask(desk, f, t)
    assert got[f]["ask"] == got[t]["ask"] == "combine" and _ids(got[f]) == [t] and _ids(got[t]) == [f]
    s = got[f]["stories"][0]
    assert (s["rule"], s["only"], s["source"], s["minutes_apart"], s["has_text"]) == ("files", True, "outlook", 20, True)
    _merge(desk, f, t)  # what is offered can be combined
    assert _ask(desk, f)[f] == {"ask": None, "stories": []}


def test_several_stories_near_the_files_nearest_first(desk, ram):  # noqa: F811
    far, f, near = _text(ram, 100), _files(ram, 40), _text(ram, 30)
    got = _ask(desk, far, f, near)
    assert got[f]["ask"] == "pick" and _ids(got[f]) == [near, far]
    assert _ids(got[near]) == [f] and got[near]["ask"] == "pick" and got[far]["stories"] == []


def test_the_same_undated_or_dated_slug_on_one_day(desk, ram):  # noqa: F811
    a = _text(ram, 3, reporter_slug="BUS_HADSA_JAIPUR")
    b = _text(ram, 2, body="अलग बात " * 40, reporter_slug="Bus Hadsa Jaipur", source="whatsapp")
    c = _text(ram, 1, reporter_slug="BUS_HADSA_AJMER")
    got = _ask(desk, a, c)
    assert _ids(got[a]) == [b] and got[a]["stories"][0]["rule"] == "slug" and not got[a]["stories"][0]["same_text"]
    assert got[c]["stories"] == []


def test_the_same_slug_with_another_date_is_another_story(desk, ram):  # noqa: F811
    a = _text(ram, 3, reporter_slug="211226_BUS_HADSA_JAIPUR")
    _text(ram, 2, reporter_slug="221226_BUS_HADSA_JAIPUR")
    assert _ask(desk, a)[a]["stories"] == []


def test_the_same_text_twice_is_said(desk, ram):  # noqa: F811
    a = _text(ram, 3, reporter_slug="BUS_HADSA_JAIPUR")
    _text(ram, 2, reporter_slug="BUS_HADSA_JAIPUR", source="whatsapp")
    assert _ask(desk, a)[a]["stories"][0]["same_text"] is True


def test_not_offered(desk, ram):  # noqa: F811
    f = _files(ram, 60)
    other = _reporter("SITA", "919800002222")
    _text(other, 50)                                  # another reporter
    _text(None, 50)                                   # reporter not known
    _text(ram, 60 + 200)                              # more than three hours apart
    _text(ram, 50, review_state="held")               # parked
    _text(ram, 50, intake_state="collecting")         # still coming in
    _text(ram, 50, intake_state="on_ftp")             # already saved
    assert _ask(desk, f)[f] == {"ask": None, "stories": []}


def test_two_different_slugs_are_two_stories(desk, ram):  # noqa: F811
    f = _files(ram, 60, reporter_slug="MANDIR_CHORI_KOTA")
    _text(ram, 50, reporter_slug="BUS_HADSA_JAIPUR")
    assert _ask(desk, f)[f]["stories"] == []


def test_not_the_same_story_is_remembered_and_can_be_taken_back(desk, ram):  # noqa: F811
    f, t = _files(ram, 30), _text(ram, 10)
    r = desk.post(f"/desk/items/{f}/same-story/{t}", json={"different": True})
    assert r.status_code == 200 and r.json()["stories"] == []
    got = _ask(desk, f, t)
    assert got[f]["stories"] == got[t]["stories"] == []
    # the answer is about the pair: it can be taken back from the other story too
    assert _ids(desk.post(f"/desk/items/{t}/same-story/{f}", json={"different": False}).json()) == [f]
    assert _ask(desk, f)[f]["ask"] == "combine"


def test_a_newer_story_that_holds_others_is_not_offered(desk, ram):  # noqa: F811
    f = _files(ram, 60)
    x, y = _text(ram, 30, reporter_slug="BUS_HADSA_JAIPUR"), _text(ram, 20, body="और " * 100, reporter_slug="BUS_HADSA_JAIPUR")
    _merge(desk, x, y)
    assert _ask(desk, f)[f]["stories"] == []


def test_bad_questions(desk, ram):  # noqa: F811
    f = _files(ram, 30)
    assert desk.get("/desk/same-story", params={"ids": "x"}).status_code == 422
    assert desk.get("/desk/same-story", params={"ids": ",".join(str(uuid.uuid4()) for _ in range(101))}).status_code == 422
    assert desk.post(f"/desk/items/{f}/same-story/{f}", json={}).status_code == 422
    assert desk.post(f"/desk/items/{f}/same-story/{uuid.uuid4()}", json={}).status_code == 404
    gone = str(uuid.uuid4())
    assert _ask(desk, gone)[gone] == {"ask": None, "stories": []}


def test_an_unknown_number_is_compared_with_itself(desk, ram):  # noqa: F811
    f = _files(None, 12, sender="919811112222")
    t = _text(None, 10, sender="919811112222", source="whatsapp")
    _text(None, 11, sender="919833334444", source="whatsapp")   # another number
    _text(ram, 11, sender="919811112222", source="whatsapp")    # a known reporter: the merge would refuse it
    got = _ask(desk, f, t)
    assert _ids(got[f]) == [t] and _ids(got[t]) == [f] and got[f]["ask"] == "combine"
    _merge(desk, f, t)


def test_nobody_known_is_nobody(desk, ram):  # noqa: F811
    f, p = _files(None, 12, sender=""), _files(None, 12, sender="shared", source="portal")
    _text(None, 10, sender="")
    _text(None, 10, sender="shared", source="portal")
    got = _ask(desk, f, p)
    assert got[f]["stories"] == got[p]["stories"] == []


def test_a_newer_story_with_a_duplicate_marked_on_it_is_not_offered(desk, ram):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    f, t, copy = _files(ram, 60), _text(ram, 50), _text(ram, 5, body="और " * 5)
    with session_scope() as db:
        db.get(Item, uuid.UUID(copy)).duplicate_of = uuid.UUID(t)
    assert _ask(desk, f)[f]["stories"] == []
    _merge(desk, f, t, status=409)


def test_senders_without_a_number_are_not_one_sender(desk, ram):  # noqa: F811
    f = _files(None, 12, sender="unknown")
    _text(None, 10, sender="unknown", source="whatsapp")
    assert _ask(desk, f)[f]["stories"] == []


def test_without_the_inbox_page_nothing_is_shown(desk, ram, make_user):  # noqa: F811
    from tests.integration.test_merge import _client_as
    f, t = _files(ram, 30), _text(ram, 10)
    viewer = _client_as(make_user, "dash1", "assignment_desk", deny=("page.inbox",))
    assert viewer.get("/desk/same-story", params={"ids": f}).status_code == 403
    assert viewer.post(f"/desk/items/{f}/same-story/{t}", json={"different": False}).status_code == 403
