"""Duplicate check (app/services/duplicates.py): the same reporter's stories, matched word by word (85% possible,
95% likely), the window, when it runs, and what the desk API shows. Real migrations and Postgres. Nothing here rejects anything: the desk decides."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)

NOW = datetime.now(timezone.utc)
BUS_A = ("जयपुर के चौमूं में रोडवेज बस और ट्रक की भीषण टक्कर, हादसे में तीन लोगों की मौत, आठ घायल। पुलिस मौके पर "
         "पहुंची और घायलों को अस्पताल भेजा।")
BUS_B = ("चौमू में रोडवेज बस-ट्रक की भिड़ंत में 3 की मौत 8 घायल, पुलिस ने घायलो को अस्पताल पहुंचाया, जयपुर हाईवे पर "
         "जाम लगा।")
NIGAM = "अजमेर में नगर निगम की बैठक में सफाई व्यवस्था पर चर्चा, पार्षदों ने उठाए सवाल, महापौर ने दिए निर्देश।"


def _item(body, *, sender="919800001111", reporter=None, headline=None, slug_key=None, hours_ago=1.0, kind="story",
          state="uploading"):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item

    at = NOW - timedelta(hours=hours_ago)
    with session_scope() as db:
        item = Item(org_id=get_settings().org_id, source="whatsapp", headline=headline or body[:60], body=body,
                    intake_state=state, review_state="pending", received_at=at, last_message_at=at, kind=kind,
                    district_code="JPR", slug_key=slug_key, reporter_slug=slug_key, sender_contact=sender,
                    reporter_id=reporter, conversation_key=sender)
        db.add(item)
        db.flush()
        return item.id


def _reporter(name, phone=None):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Reporter

    with session_scope() as db:
        r = Reporter(org_id=get_settings().org_id, name=name, phone=phone, city_code="JPR", slug_code=name.upper(),
                     active=True)
        db.add(r)
        db.flush()
        return r.id


def _check(item_id):
    from app.db import session_scope
    from app.models import Item
    from app.services import duplicates

    with session_scope() as db:
        return [(str(m.other_id), m.level, m.score, m.reasons) for m in duplicates.check(db, db.get(Item, item_id))]


SLIPS = BUS_A.replace("भीषण", "भिषण").replace("पहुंची", "पहुची")
ONE_MORE_LINE = BUS_A + " मृतकों की पहचान की जा रही है।"
TWO_MORE_LINES = ONE_MORE_LINE + " परिजनों को सूचना दी गई, शवों को मोर्चरी में रखवाया गया।"


@pytest.mark.parametrize("text, level", [
    (BUS_A, "likely"),              # sent again: 100%
    (SLIPS, "likely"),              # a word or two spelt differently: 95% and up
    (ONE_MORE_LINE, "possible"),    # a line added: 85-95%
    (TWO_MORE_LINES, None),         # more added: under 85%, its own story
    (BUS_B, None),                  # the same event in other words: not a copy
    (NIGAM, None),                  # another story
])
def test_the_same_reporters_story_by_share_of_words(text, level):
    a = _item(BUS_A, hours_ago=2)
    found = _check(_item(text))
    if level is None:
        assert found == []
    else:
        (other, got, value, reasons), = found
        assert (other, got) == (str(a), level)
        assert reasons[0] == "same reporter" and reasons[1].endswith("% of words match")
        assert value >= (0.95 if level == "likely" else 0.85)


def test_another_reporters_copy_is_not_a_duplicate():
    _item(BUS_A, sender="919800002222", hours_ago=2)
    _item(BUS_A, sender="919800002222", reporter=_reporter("Shyam"), hours_ago=1)
    assert _check(_item(BUS_A, sender="919800001111")) == []


def test_same_reporter_by_reporter_row_across_numbers_but_not_two_reporters_on_one_number():
    ram = _reporter("Ram")
    a = _item(BUS_A, sender="919800001111", reporter=ram, hours_ago=2)
    b = _item(BUS_A, sender="ram@example.com", reporter=ram)  # his email, same reporter
    assert [x[:2] for x in _check(b)] == [(str(a), "likely")]
    c = _item(BUS_A, sender="919800001111", reporter=_reporter("Sita"))  # shares Ram's phone, another reporter
    assert _check(c) == []


def test_same_slug_is_worth_a_look_and_likely_only_with_the_same_text():
    """Review 2 Dec 2026: a reporter reuses a slug for a follow-up or for more files; that is "possible", not a copy."""
    a = _item("फोटो", slug_key="021226jprbushadsaavram", hours_ago=3)
    b = _item("वीडियो भेजा", slug_key="021226jprbushadsaavram")
    assert _check(b) == [(str(a), "possible", 0.85, ["same reporter", "same slug"])]  # no text to compare
    follow = _item(NIGAM, slug_key="021226jprbushadsaavram")  # same slug, other text: a follow-up
    assert [(o, lv) for o, lv, _, _ in _check(follow) if o == str(a)] == [(str(a), "possible")]
    c = _item(BUS_A, slug_key="021226jprchomuavram", hours_ago=2)
    copy = _item(BUS_A, slug_key="021226jprchomuavram")
    (other, level, value, reasons), = _check(copy)
    assert (other, level, value) == (str(c), "likely", 1.0) and reasons[:2] == ["same reporter", "same slug"]


def test_short_messages_count_only_as_near_copies():
    short_a = "चौमूं में बस ट्रक टक्कर तीन घायल पुलिस मौके पर पहुंची अस्पताल भेजा"
    short_b = "चौमूं में बस ट्रक टक्कर तीन घायल पुलिस मौके पर पहुंची जांच शुरू"
    a = _item(short_a, hours_ago=2)
    assert _check(_item(short_b)) == []  # mostly the same words, but too short to call it a copy
    assert [x[:2] for x in _check(_item(short_a))] == [(str(a), "likely")]  # the same message sent again


def test_too_short_and_other_kinds_and_outside_the_window_are_not_compared():
    _item("फोटो देखें", hours_ago=1)
    _item(BUS_A, kind="not_a_story")
    _item(BUS_A, hours_ago=60)
    assert _check(_item("फोटो देखें")) == []
    assert _check(_item(BUS_A)) == []


def test_a_recheck_replaces_the_rows_and_a_pair_is_kept_once():
    from sqlalchemy import func, select

    from app.db import session_scope
    from app.models import DuplicateMatch

    a, b = _item(BUS_A, hours_ago=2), _item(BUS_A)
    _check(a)
    _check(b)
    _check(a)
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(DuplicateMatch)) == 1


@pytest.mark.parametrize("closing", ["finalize", "edit"])
def test_it_runs_when_a_story_closes_and_after_an_edit(desk, closing):  # noqa: F811
    from sqlalchemy import select

    from app.db import session_scope
    from app.intake import finalize
    from app.jobs import run_one
    from app.models import Item, Job

    original = _item(BUS_A, hours_ago=2)
    if closing == "finalize":
        new = _item(BUS_A, state="collecting")
        with session_scope() as db:
            item = db.get(Item, new)
            item.slug = "021226_JPR_BUS_AV_RAM"
            finalize(db, item)
    else:
        new = _item(NIGAM)
        version = desk.get(f"/desk/items/{new}").json()["item"]["version"]
        r = desk.patch(f"/desk/items/{new}", json={"version": version, "headline": BUS_A[:60], "body": BUS_A})
        assert r.status_code == 200, r.text
    with session_scope() as db:
        job = db.scalars(select(Job).where(Job.type == "duplicate_check")).one()
        assert job.payload == {"item_id": str(new)}
        job.run_after = NOW - timedelta(seconds=1)
    while run_one(["checks"]):
        pass

    item = desk.get(f"/desk/items/{new}").json()["item"]
    assert [(d["item_id"], d["level"]) for d in item["duplicates"]] == [(str(original), "likely")]
    assert item["duplicates"][0]["headline"] and item["duplicates"][0]["review_state"] == "pending"
    # the earlier story shows it too, from the other side of the pair
    listed = {i["id"]: i for i in desk.get("/desk/items", params={"intake_state": "uploading"}).json()["items"]}
    assert listed[str(original)]["duplicates"][0]["item_id"] == str(new)


def test_hidden_joiners_from_a_phone_do_not_hide_a_resend():
    from app.services.duplicates import word_match

    joined = BUS_A.replace("ट्रक", "ट्" + chr(0x200D) + "रक").replace("अस्पताल", "अस्" + chr(0x200C) + "पताल")
    assert word_match(BUS_A, joined) == 1.0


def test_a_check_runs_again_when_the_story_changed_meanwhile(monkeypatch):
    from app.db import session_scope
    from app.models import Item
    from app.services import duplicates

    original = _item(BUS_A, hours_ago=2)
    story = _item(NIGAM)
    real = duplicates.check
    calls = []

    def check_then_edit(db, item):
        out = real(db, item)
        calls.append(item.body[:10])
        if len(calls) == 1:  # the desk saves the real text while the first check runs
            with session_scope() as other:
                edited = other.get(Item, story)
                edited.headline, edited.body = BUS_A[:60], BUS_A
        return out
    monkeypatch.setattr(duplicates, "check", check_then_edit)
    with session_scope() as db:
        duplicates.run(db, str(story))
    assert len(calls) == 2
    with session_scope() as db:
        found = duplicates.matches_for(db, [story])[story]
    assert [(m["item_id"], m["level"]) for m in found] == [(str(original), "likely")]


def test_the_check_has_its_own_queue():
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Item, Job
    from app.services import duplicates

    story = _item(BUS_A)
    with session_scope() as db:
        duplicates.queue(db, db.get(Item, story))
    with session_scope() as db:
        assert db.scalars(select(Job.queue).where(Job.type == "duplicate_check")).all() == ["checks"]
