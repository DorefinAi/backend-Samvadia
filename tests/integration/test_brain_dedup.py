"""Stage B duplicate suggestions (app/brain/dedup.py) with fixed test vectors (bge-m3 is never loaded): the four cases,
never across districts, exact-only for an unknown or LOW district, one suggestion per pair with the 2 Dec rule, the
desk's confirm / dismiss stored."""
import math
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)

NOW = datetime.now(timezone.utc)
TEXT = "जयपुर के चौमूं में रोडवेज बस और ट्रक की भीषण टक्कर, हादसे में तीन लोगों की मौत, आठ घायल।"


def vec(angle: float) -> list[float]:
    """A unit vector in the first two of 1,024 dimensions: cosine(vec(a), vec(b)) = cos(a - b)."""
    v = [0.0] * 1024
    v[0], v[1] = math.cos(angle), math.sin(angle)
    return v


SIM_92 = math.acos(0.92)  # 0.92 alike: above the 0.86 threshold
SIM_70 = math.acos(0.70)


def _item(*, district="JPR", conf="HIGH", emb=None, event=None, fmt=None, slug=None, body=None, mins=10,
          sender=None):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        it = Item(org_id=get_settings().org_id, source="whatsapp", headline="h", body=body or f"text {uuid.uuid4()}",
                  kind="story", intake_state="ready", review_state="pending", received_at=NOW - timedelta(minutes=mins),
                  last_message_at=NOW - timedelta(minutes=mins), district_code=district, district_confidence=conf,
                  embedding=emb, event_id=event, story_type=fmt, slug_key=slug, reporter_slug=slug,
                  sender_contact=sender or str(uuid.uuid4()), conversation_key=str(uuid.uuid4()))
        db.add(it)
        db.flush()
        return it.id


def _event(district="JPR"):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import StoryEvent
    with session_scope() as db:
        e = StoryEvent(id=uuid.uuid4(), org_id=get_settings().org_id, name="Chomu bus accident", district_code=district)
        db.add(e)
        return e.id


def _suggest(item_id):
    from app.brain import dedup
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        return {str(m.other_id): (m.kind, round(m.score, 2)) for m in dedup.suggest(db, db.get(Item, item_id))}


def test_exact_copy_by_slug_or_text_any_district():
    a = _item(slug="031226jprbushadsaavram", district="JPR")
    b = _item(body=TEXT, district="AJM")
    c = _item(slug="031226jprbushadsaavram", district="AJM", conf="LOW")
    d = _item(body="  " + TEXT.upper() + " ", district="TNK", conf="NONE")  # same text after normalising
    assert _suggest(c) == {str(a): ("duplicate", 1.0)}
    assert _suggest(d) == {str(b): ("duplicate", 1.0)}


def test_similar_in_the_same_district_only():
    near = _item(emb=vec(SIM_92))
    other_district = _item(emb=vec(0.0), district="AJM")  # identical meaning, other district: never
    far = _item(emb=vec(SIM_70))
    out = _suggest(_item(emb=vec(0.0)))
    assert out == {str(near): ("possible", 0.92)} and str(other_district) not in out and str(far) not in out


def test_update_and_companion_of_the_same_event():
    ev = _event()
    older = _item(emb=vec(SIM_92), event=ev, fmt="AV", mins=60)
    byte = _item(emb=vec(SIM_70), event=ev, fmt="BYTE", mins=30)  # not alike in meaning, still a companion
    out = _suggest(_item(emb=vec(0.0), event=ev, fmt="AV", mins=5))
    assert out[str(older)] == ("update", 0.92) and out[str(byte)][0] == "companion"


def test_unknown_or_low_district_runs_only_the_exact_check():
    _item(emb=vec(0.0), district="JPR")
    assert _suggest(_item(emb=vec(0.0), district="JPR", conf="LOW")) == {}
    assert _suggest(_item(emb=vec(0.0), district=None, conf=None)) == {}


def test_outside_the_window_is_not_compared():
    _item(emb=vec(0.0), mins=60 * 7)
    assert _suggest(_item(emb=vec(0.0))) == {}


def test_one_suggestion_per_pair_with_the_stronger_kind_and_the_outcome_is_stored(desk):  # noqa: F811
    from app.config import get_settings
    from app.db import session_scope
    from app.models import DuplicateMatch, Item
    from app.services import duplicates

    me = "919800001111"
    a = _item(emb=vec(0.0), body=TEXT + " पुलिस मौके पर पहुंची।", sender=me, mins=30)
    b = _item(emb=vec(0.0), body=TEXT + " पुलिस मौके पर पहुंची और घायलों को अस्पताल भेजा।", sender=me)
    with session_scope() as db:  # the 2 Dec rule: same reporter, word match -> "possible"
        duplicates.check(db, db.get(Item, b))
    with session_scope() as db:
        rule1 = db.query(DuplicateMatch).filter_by(found_by="reporter").one()
        assert rule1.kind in ("possible", "duplicate")
    _suggest(b)  # stage B: same district, identical meaning -> "possible" 1.0; exact? no (texts differ)
    item = desk.get(f"/desk/items/{b}").json()["item"]
    assert len(item["duplicates"]) == 1 and item["duplicates"][0]["item_id"] == str(a)
    r = desk.post(f"/desk/items/{b}/duplicates/{a}", json={"outcome": "dismissed"})
    assert r.status_code == 200 and r.json()["duplicates"][0]["outcome"] == "dismissed"
    with session_scope() as db:
        assert {m.outcome for m in db.query(DuplicateMatch).all()} == {"dismissed"}  # both rules' rows
    assert desk.post(f"/desk/items/{b}/duplicates/{a}", json={"outcome": "maybe"}).status_code == 422
    assert desk.post(f"/desk/items/{b}/duplicates/{uuid.uuid4()}", json={"outcome": "confirmed"}).status_code == 404


def test_switched_off_by_default(monkeypatch):
    from app.config import get_settings
    s = get_settings()
    assert s.brain_dedup_enabled is False and s.brain_embeddings_enabled is False
    from app.brain import NotEnabled, embedder
    with pytest.raises(NotEnabled):
        embedder.embed("x")


def test_the_desks_answer_survives_a_re_check(desk):  # noqa: F811
    """Review fix 3: every text edit re-runs both checks; the desk's dismiss stays on the pair."""
    from app.db import session_scope
    from app.models import DuplicateMatch, Item
    from app.services import duplicates
    me = "919800002222"
    a = _item(emb=vec(0.0), body=TEXT + " पुलिस मौके पर पहुंची।", sender=me, mins=30)
    b = _item(emb=vec(0.0), body=TEXT + " पुलिस मौके पर पहुंची और घायलों को अस्पताल भेजा।", sender=me)
    with session_scope() as db:
        duplicates.check(db, db.get(Item, b))
    _suggest(b)
    assert desk.post(f"/desk/items/{b}/duplicates/{a}", json={"outcome": "dismissed"}).status_code == 200
    with session_scope() as db:  # both checks run again, as after an edit
        duplicates.check(db, db.get(Item, b))
    _suggest(b)
    with session_scope() as db:
        rows = db.query(DuplicateMatch).filter(DuplicateMatch.item_id == b).all()
        assert rows and {m.outcome for m in rows} == {"dismissed"}
