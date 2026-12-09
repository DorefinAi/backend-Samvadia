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
    assert client.post("/auth/login", json={"username": username, "password": PASSWORD}).status_code == 200
    return client


def _story(reporter_slug=None, slug_edited=False):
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
                    intake_state="ready", review_state="pending", received_at=at, last_message_at=at, kind="story",
                    sender_contact=phone, reporter_id=r.id, conversation_key=phone,
                    reporter_slug=reporter_slug, slug_edited=slug_edited)
        db.add(item)
        db.flush()
        return str(item.id)


@pytest.fixture
def model_on(monkeypatch):
    from app import intake
    from app.config import get_settings
    from app.services import slug_model

    monkeypatch.setattr(get_settings(), "slug_model_enabled", True)
    monkeypatch.setattr(slug_model, "ollama_call", lambda messages: "ZZ_QQ")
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

    def down(_):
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

    def down(_):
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

    def ask(messages):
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
