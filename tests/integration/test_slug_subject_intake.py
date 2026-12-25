"""The slug subject picker inside the real slug-building path: finalize -> slug_for on Postgres, with migrations. Only a
reporter-app story gets a built slug on arrival (owner, 22 Dec 2026). No FTP is touched: finalize only queues the upload."""
from datetime import datetime, timedelta, timezone

import pytest

NOW = datetime.now(timezone.utc)
STORY = """नमस्ते सर
रिपोर्टर- संजय प्रजापत
मोबाइल 9000007002
एंकर- जयपुर। सर्राफा बाजार में दिनदहाड़े चोरी, ग्राहक बनकर आया बदमाश ज्वेलरी लेकर फरार।
वीओ- दुकानदारों ने चोरी के विरोध में हंगामा किया और बाजार बंद रखा।"""


def _story(body=STORY, source="portal"):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item, Reporter

    with session_scope() as db:
        r = Reporter(org_id=get_settings().org_id, name="Sanjay Prajapat", phone="919800002222", city_code="JPR",
                     slug_code="SANJAY", active=True)
        db.add(r)
        db.flush()
        at = NOW - timedelta(minutes=10)
        item = Item(org_id=get_settings().org_id, source=source, headline=body.splitlines()[0], body=body,
                    intake_state="collecting", review_state="pending", received_at=at, last_message_at=at,
                    kind="story", sender_contact="919800002222", reporter_id=r.id, conversation_key="919800002222")
        db.add(item)
        db.flush()
        return item.id


def _finalize(item_id):
    from app.db import session_scope
    from app.intake import finalize
    from app.models import Item

    with session_scope() as db:
        finalize(db, db.get(Item, item_id))
    with session_scope() as db:
        item = db.get(Item, item_id)
        return item.slug, item.intake_state


def test_finalize_builds_the_slug_from_the_news_not_the_greeting(stack):
    slug, state = _finalize(_story())
    assert state == "uploading"
    date_part, city, *subject, kind, reporter = slug.split("_")
    assert (city, kind, reporter) == ("JPR", "AV", "SANJAY")
    assert "CHORI" in subject
    from app.services.districts import seed_districts
    from app.services.slug_subject import district_words
    assert not {"NAMASTE", "ENKAR", "SANJAY", "PRAJAPAT"} & set(subject)  # greeting, label, reporter
    assert not district_words(seed_districts()) & set(subject)  # the city is in the slug already


def test_a_story_with_no_usable_words_falls_back_to_the_old_rule(stack):
    # nothing but a greeting and paperwork: the picker finds no words, the headline (first line) is used as before
    slug, state = _finalize(_story("नमस्ते सर\nVisuals in whatsapp\nमोबाइल 9000007002"))
    assert state == "uploading" and "_JPR_NAMASTE_SAR_AV_SANJAY" in slug


def test_a_database_error_reading_districts_does_not_spoil_the_close(stack, monkeypatch, caplog):
    """The district read fails for real (a bad query inside the savepoint): the built-in list is used and the
    story's own transaction still commits its slug."""
    from sqlalchemy import text

    from app.services import districts as district_service

    def broken(db):
        db.execute(text("select * from no_such_table_for_this_test"))

    monkeypatch.setattr(district_service, "load", broken)
    slug, state = _finalize(_story())
    assert state == "uploading" and "CHORI" in slug.split("_")
    assert "districts unreadable" in caplog.text


def test_a_subject_the_desk_typed_still_wins(stack):
    from app.db import session_scope
    from app.models import Item

    item_id = _story()
    with session_scope() as db:
        db.get(Item, item_id).slug_subject = "BAZAR CHORI"
    slug, _ = _finalize(item_id)
    assert "_BAZAR_CHORI_AV_" in slug


@pytest.mark.parametrize(("source", "expected"), [("outlook", "2512BRN03_CHORI KI GHATNA TALI_AV_SANJAY"),
                                                  ("whatsapp", "2512BRN03_CHORI KI GHATNA TALI_AV_SANJAY")])
def test_a_message_may_have_its_slug_below_the_story(stack, source, expected):
    """Owner, 25 Dec 2026 for email; 26 Dec 2026: WhatsApp too, and anywhere in the text."""
    from app.db import session_scope
    from app.intake import annotate
    from app.models import Item

    body = "शाहाबाद के आम बाजार में बदमाशों का धावा\n\nव्यापारी दहशत में हैं।\n2512BRN03_CHORI KI GHATNA TALI_AV_SANJAY\nBRN 03"
    item_id = _story(body, source)
    with session_scope() as db:
        item = db.get(Item, item_id)
        item.received_at = datetime(2026, 12, 25, 7, 13, tzinfo=timezone.utc)
        annotate(db, item, subject="बिग न्यूज़ शाहबाद बारां", text=body)
        assert item.reporter_slug == expected
        if expected:
            assert (item.parsed["city_token"], item.parsed["type"], item.district_code) == ("BRN03", "AV", "BRN")
            assert item.footage_status == "waiting"  # the search starts by itself
