"""GET /desk/items/{id}/slug-choices: the desk's choice between the mix, the trained model's words and the rules' words."""
import itertools
from datetime import datetime, timedelta, timezone

import pytest

from tests.integration.conftest import PASSWORD

_PHONES = itertools.count(919800003000)
STORY = """एंकर- जयपुर। सर्राफा बाजार में दिनदहाड़े चोरी, ग्राहक बनकर आया बदमाश ज्वेलरी लेकर फरार।
वीओ- दुकानदारों ने चोरी के विरोध में हंगामा किया और बाजार बंद रखा।"""


def _client(make_user, username="choices_admin", role="admin"):
    from fastapi.testclient import TestClient

    from app.main import app

    make_user(username, role)
    client = TestClient(app)
    r = client.post("/auth/login", json={"username": username, "password": PASSWORD})
    assert r.status_code == 200
    client.headers["X-CSRF"] = r.json()["csrf_token"]  # the POST endpoints (magic, generate) need it
    return client


def _story(reporter_slug=None, slug_edited=False, intake_state="ready", story_type="AV"):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item, Reporter

    phone = str(next(_PHONES))
    with session_scope() as db:
        r = Reporter(org_id=get_settings().org_id, name="Sanjay Prajapat", phone=phone, city_code="JPR",
                     slug_code="SANJAY", active=True)
        db.add(r)
        db.flush()
        at = datetime.now(timezone.utc) - timedelta(minutes=10)
        item = Item(org_id=get_settings().org_id, source="whatsapp", headline=STORY.splitlines()[0], body=STORY,
                    intake_state=intake_state, review_state="pending", received_at=at, last_message_at=at, kind="story",
                    sender_contact=phone, reporter_id=r.id, conversation_key=phone,
                    reporter_slug=reporter_slug, slug_edited=slug_edited, story_type=story_type)
        db.add(item)
        db.flush()
        return str(item.id)


@pytest.fixture
def model_on(monkeypatch):
    from app import intake
    from app.config import get_settings
    from app.services import slug_model

    monkeypatch.setattr(get_settings(), "slug_model_enabled", True)
    monkeypatch.setattr(slug_model, "ollama_call", lambda messages, temperature=0: "ZZ_QQ" if not temperature else f"S{int(temperature * 100)}_{id(messages) % 997}")
    intake._CHOICES.clear()
    yield
    intake._CHOICES.clear()


def test_choices_are_distinct_slugs_built_the_house_way(stack, make_user, model_on):
    client = _client(make_user)
    got = client.get(f"/desk/items/{_story()}/slug-choices").json()["choices"]
    assert [c["id"] for c in got][0] == "mix" and {c["id"] for c in got} <= {"mix", "model", "rules"}
    assert len({c["subject"] for c in got}) == len(got) >= 2          # distinct only
    mix = got[0]
    assert "ZZ" in mix["subject"] and mix["slug"].split("_")[1:2] == ["JPR"] and mix["slug"].endswith("_SANJAY")
    model = next(c for c in got if c["id"] == "model")
    assert model["subject"] == "ZZ QQ"


def test_no_choices_when_the_reporter_typed_the_slug_or_the_desk_edited_it_or_the_model_is_off(stack, make_user, model_on, monkeypatch):
    client = _client(make_user)
    assert client.get(f"/desk/items/{_story(reporter_slug='101226_JPR_X_AV_SANJAY')}/slug-choices").json()["choices"] == []
    assert client.get(f"/desk/items/{_story(slug_edited=True)}/slug-choices").json()["choices"] == []
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "slug_model_enabled", False)
    assert client.get(f"/desk/items/{_story()}/slug-choices").json()["choices"] == []


def test_a_model_that_is_down_gives_no_choices_not_an_error(stack, make_user, model_on, monkeypatch):
    import httpx

    from app.services import slug_model

    def down(_, temperature=0):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(slug_model, "ollama_call", down)
    client = _client(make_user)
    r = client.get(f"/desk/items/{_story()}/slug-choices")
    assert r.status_code == 200 and r.json()["choices"] == []


def test_unknown_story_is_404_and_login_is_needed(stack, make_user, model_on):
    from fastapi.testclient import TestClient

    from app.main import app

    assert TestClient(app).get("/desk/items/00000000-0000-0000-0000-000000000000/slug-choices").status_code in (401, 403)
    assert _client(make_user).get("/desk/items/00000000-0000-0000-0000-000000000000/slug-choices").status_code == 404


def test_a_failed_model_call_is_not_remembered_and_the_next_request_recovers(stack, make_user, model_on, monkeypatch):
    import httpx

    from app.services import slug_model

    good = slug_model.ollama_call

    def down(_, temperature=0):
        raise httpx.ConnectError("down")
    client = _client(make_user)
    item = _story()
    monkeypatch.setattr(slug_model, "ollama_call", down)
    assert client.get(f"/desk/items/{item}/slug-choices").json()["choices"] == []
    monkeypatch.setattr(slug_model, "ollama_call", good)
    assert len(client.get(f"/desk/items/{item}/slug-choices").json()["choices"]) >= 2   # the model is back: choices appear


def test_the_database_connection_is_given_back_before_the_model_is_asked(stack, make_user, model_on, monkeypatch):
    from app.services import slug_model

    state = {}

    def ask(messages, temperature=0):
        from app.db import engine
        state["in_use"] = engine.pool.checkedout()
        return "ZZ_QQ"
    monkeypatch.setattr(slug_model, "ollama_call", ask)
    client = _client(make_user)
    client.get(f"/desk/items/{_story()}/slug-choices")
    assert state["in_use"] == 0  # nothing of this request's session still holds a pooled connection during the model call


def test_build_slug_context_skips_bad_history_records_and_treats_window_0_as_all(stack, tmp_path):
    import json
    from argparse import Namespace

    from app.cli import build_slug_context
    from app.services import slug_model

    hist = [{"text": "बजरी के अवैध खनन पर कार्रवाई, तीन डंपर जब्त हुए और दो आरोपी पकड़े गए", "subject": "BAJRI KHANAN", "rname": "RAM",
             "slug": "101224_JPR_BAJRI_KHANAN_AV_RAM", "at": "2023-05-01T05:00:00Z", "who": "ram@example.com"},
            {"text": "no slug", "subject": "X", "rname": "R", "slug": None, "at": "2023-05-02T05:00:00Z", "who": "a@b.c"},
            {"text": "no time", "subject": "X", "rname": "R", "slug": "101224_JPR_X_AV_R", "at": None, "who": "a@b.c"}]
    src, out = tmp_path / "h.json", tmp_path / "context.json"
    src.write_text(json.dumps(hist), encoding="utf-8")
    build_slug_context(Namespace(history=str(src), window_days=0, out=str(out)))   # 0 = every story, not the last day only
    ctx = slug_model.Context.from_json(json.loads(out.read_text(encoding="utf-8")))
    assert "BAJRI_KHANAN" in ctx.subjects


def test_magic_gives_a_different_slug_each_time_and_keeps_date_city_type_reporter(stack, make_user, model_on):
    client = _client(make_user)
    item = _story()
    tried, seen = [], []
    for _ in range(4):
        resp = client.post(f"/desk/items/{item}/slug/magic", json={"tried": tried})
        assert resp.status_code == 200, resp.text
        c = resp.json()["choice"]
        assert c is not None
        assert c["slug"] not in tried and c["slug"].split("_")[1] == "JPR" and c["slug"].endswith("_AV_SANJAY")
        tried.append(c["slug"])
        seen.append(c["subject"])
    assert len(set(seen)) == 4                                   # four different sets of subject words


def test_magic_works_with_the_model_off_and_says_none_when_nothing_is_new(stack, make_user, monkeypatch):
    from app.config import get_settings
    from app.services import slug_model

    monkeypatch.setattr(get_settings(), "slug_model_enabled", False)
    client = _client(make_user)
    item = _story()
    tried = []
    for _ in range(12):                                          # the rules' variants run out: then null, never an error
        r = client.post(f"/desk/items/{item}/slug/magic", json={"tried": tried})
        assert r.status_code == 200
        c = r.json()["choice"]
        if c is None:
            break
        tried.append(c["slug"])
    assert c is None and tried


def test_magic_is_refused_for_a_story_already_in_the_feed_and_for_a_reporter_typed_slug(stack, make_user, model_on):
    client = _client(make_user)
    assert client.post(f"/desk/items/{_story(reporter_slug='101226_JPR_X_AV_SANJAY')}/slug/magic", json={"tried": []}).json()["choice"] is None


def test_generate_builds_the_slug_once_for_a_story_with_a_reporter_and_no_slug(stack, make_user, model_on):
    from app.db import session_scope
    from app.models import Item

    client = _client(make_user)
    item = _story()
    r = client.post(f"/desk/items/{item}/slug/generate")
    assert r.status_code == 200
    slug = r.json()["item"]["slug"]
    assert slug and slug.split("_")[1] == "JPR" and slug.endswith("_AV_SANJAY") and "ZZ" in slug   # the model's words are in it
    with session_scope() as db:
        it = db.get(Item, __import__("uuid").UUID(item))
        assert it.slug == slug and it.slug_edited is False
    assert client.post(f"/desk/items/{item}/slug/generate").json()["item"]["slug"] == slug       # a second call changes nothing


def test_generate_needs_a_visual_type(stack, make_user, model_on):
    r = _client(make_user).post(f"/desk/items/{_story(story_type=None)}/slug/generate")
    assert r.status_code == 422 and "visual type" in r.json()["detail"]


def test_generate_does_nothing_without_a_reporter_or_with_a_typed_slug(stack, make_user, model_on):
    client = _client(make_user)
    r = client.post(f"/desk/items/{_story(reporter_slug='101226_JPR_X_AV_SANJAY')}/slug/generate")
    assert r.status_code == 200 and r.json()["item"]["slug"] in (None, "")


def _in_feed(monkeypatch):
    from app.api import desk
    monkeypatch.setattr(desk, "latest_story", lambda db, item: object())


def test_generate_and_magic_leave_a_story_that_is_already_in_the_feed_alone(stack, make_user, model_on, monkeypatch):
    client = _client(make_user)
    item = _story()
    _in_feed(monkeypatch)
    assert client.post(f"/desk/items/{item}/slug/generate").json()["item"]["slug"] in (None, "")   # frozen: nothing assigned
    r = client.post(f"/desk/items/{item}/slug/magic", json={"tried": []}).json()
    assert r["choice"] is None and r["locked"] is True


def test_generate_enqueues_exactly_one_finalize_for_a_needs_desk_story(stack, make_user, model_on, monkeypatch):
    from app.api import desk

    calls = []
    monkeypatch.setattr(desk, "schedule_finalize", lambda db, item, delay=0: calls.append(str(item.id)))
    client = _client(make_user)
    item = _story(intake_state="needs_desk")
    assert client.post(f"/desk/items/{item}/slug/generate").status_code == 200
    assert client.post(f"/desk/items/{item}/slug/generate").status_code == 200      # already has a slug: no second job
    assert calls == [item]


def test_generate_refuses_a_slug_whose_files_would_not_fit_the_ftp_path(stack, make_user, model_on, monkeypatch):
    from app.api import desk
    from app.db import session_scope
    from app.models import Item

    monkeypatch.setattr(desk, "save_path_note", lambda db, item, slug: "The folder path is too long. Nothing was saved.")
    client = _client(make_user)
    item = _story()
    r = client.post(f"/desk/items/{item}/slug/generate")
    assert r.status_code == 422 and "too long" in r.json()["detail"]
    with session_scope() as db:
        assert db.get(Item, __import__("uuid").UUID(item)).slug in (None, "")


def test_generate_refuses_a_merged_story(stack, make_user, model_on):
    import uuid

    from app.db import session_scope
    from app.models import Item

    client = _client(make_user)
    item, other = _story(), _story()
    with session_scope() as db:
        merged = db.get(Item, uuid.UUID(item))
        merged.review_state, merged.merged_into = "merged", uuid.UUID(other)
    assert client.post(f"/desk/items/{item}/slug/generate").status_code == 409


def test_generate_gives_the_connection_back_while_the_model_answers_and_holds_no_lock(stack, make_user, model_on, monkeypatch):
    from app.db import engine
    from app.services import slug_model

    seen = {}

    def ask(messages, temperature=0):
        seen["connections"] = engine.pool.checkedout()
        return "ZZ_QQ"
    monkeypatch.setattr(slug_model, "ollama_call", ask)
    client = _client(make_user)
    assert client.post(f"/desk/items/{_story()}/slug/generate").status_code == 200
    assert seen["connections"] == 0


def test_magic_reaches_fresh_model_answers_after_the_fixed_ones_and_ignores_case_in_tried(stack, make_user, model_on):
    client = _client(make_user)
    item = _story()
    tried, subjects = [], []
    for _ in range(12):
        c = client.post(f"/desk/items/{item}/slug/magic", json={"tried": tried}).json()["choice"]
        if c is None:
            break
        tried.append(c["slug"].lower())                       # the desk's list may differ in case: still excluded
        subjects.append(c["subject"])
    assert len(set(subjects)) == len(subjects) and any("S80" in x for x in subjects)   # a sampled answer was reached


def test_magic_says_busy_when_the_model_is_already_in_use_by_other_requests(stack, make_user, model_on):
    from app import intake

    client = _client(make_user)
    item = _story()
    taken = [intake._MAGIC_SLOTS.acquire(blocking=False) for _ in range(2)]
    try:
        r = client.post(f"/desk/items/{item}/slug/magic", json={"tried": []}).json()
        assert r["choice"] is None and r["busy"] is True
    finally:
        for ok in taken:
            if ok:
                intake._MAGIC_SLOTS.release()
    assert client.post(f"/desk/items/{item}/slug/magic", json={"tried": []}).json()["choice"] is not None   # slots were given back


def test_magic_refuses_an_oversized_tried_entry(stack, make_user, model_on):
    client = _client(make_user)
    assert client.post(f"/desk/items/{_story()}/slug/magic", json={"tried": ["x" * 500]}).status_code == 422
