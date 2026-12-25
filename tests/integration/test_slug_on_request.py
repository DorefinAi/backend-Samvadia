"""A slug only when the reporter sent one; else when the desk presses Generate in New story (owner, 22 Dec 2026)."""
import uuid

import pytest

from tests.integration.test_desk_clubbing import _run
from tests.integration.test_merge import desk, local_ftp  # noqa: F401
from tests.integration.test_slug_choices_api import STORY, _client, _story, model_on  # noqa: F401
from tests.integration.test_slug_subject_intake import _finalize
from tests.integration.test_slug_subject_intake import _story as _arrived


def _no_model(monkeypatch):
    from app.config import get_settings
    from app.services import slug_model
    monkeypatch.setattr(get_settings(), "slug_model_enabled", True)
    monkeypatch.setattr(slug_model, "ollama_call", lambda *a, **k: pytest.fail("the model was asked"))


def _set(item_id, **values):
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        for k, v in values.items():
            setattr(db.get(Item, item_id), k, v)


def _generate(client, **body):
    r = client.post("/desk/slug/generate", json={"text": STORY, **body})
    assert r.status_code == 200, r.text
    return r.json()


def _reporter_of(item_id):
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        return str(db.get(Item, uuid.UUID(item_id)).reporter_id)


@pytest.mark.parametrize("source", ["whatsapp", "outlook"])
def test_a_message_without_a_slug_gets_none_and_the_model_is_not_asked(stack, monkeypatch, source):
    _no_model(monkeypatch)
    assert _finalize(_arrived(source=source)) == (None, "needs_desk")


def test_the_reporters_own_slug_is_kept_as_typed(stack, monkeypatch):
    _no_model(monkeypatch)
    item_id = _arrived(source="whatsapp")
    _set(item_id, reporter_slug="22-12-26 Jpr Bus hadsa avb Sanjay")
    assert _finalize(item_id) == ("22_12_26_Jpr_Bus_hadsa_avb_Sanjay", "uploading")


def test_a_reporter_app_story_gets_its_slug_from_the_rules_alone(stack, monkeypatch):
    _no_model(monkeypatch)
    slug, _ = _finalize(_arrived())
    assert "CHORI" in slug


def test_generate_mixes_rules_and_model_and_each_press_gives_other_words(stack, make_user, model_on):  # noqa: F811
    client = _client(make_user)
    item = _story()
    ask = dict(reporter_id=_reporter_of(item), item_id=item, story_type="PKG", city_code="UDR")
    first = _generate(client, **ask)["choice"]
    assert first["model"] is True and "ZZ" in first["subject"]
    assert first["slug"].split("_")[1] == "UDR" and first["slug"].endswith("_PKG_SANJAY")
    second = _generate(client, **ask, tried=[first["slug"]])["choice"]
    assert second["subject"] != first["subject"]
    assert client.get(f"/desk/items/{item}").json()["item"]["slug"] is None  # nothing is saved by a press


def test_generate_works_without_the_model_and_says_so(stack, make_user, model_on, monkeypatch):  # noqa: F811
    from app.services import slug_model

    def down(*a, **k):
        raise OSError("down")
    monkeypatch.setattr(slug_model, "ollama_call", down)
    client = _client(make_user)
    got = _generate(client, reporter_id=_reporter_of(_story()), story_type="AV")["choice"]
    assert got["model"] is False and "CHORI" in got["slug"]


@pytest.mark.parametrize("body, says", [
    ({"story_type": "AV"}, "Add the reporter name from the dropdown"), ({"new_reporter": "NAYA"}, "Select the visual type")])
def test_generate_needs_a_reporter_and_a_visual_type(stack, make_user, body, says):
    r = _client(make_user).post("/desk/slug/generate", json={"text": STORY, **body})
    assert r.status_code == 422 and says in r.json()["detail"]


def test_a_generated_slug_is_dated_today_however_old_the_message(stack, make_user):
    from datetime import datetime, timedelta, timezone

    from app.services.slug import IST
    item = _story()
    _set(uuid.UUID(item), received_at=datetime.now(timezone.utc) - timedelta(days=2))
    got = _generate(_client(make_user), item_id=item, reporter_id=_reporter_of(item), words="BUS HADSA", story_type="AV")
    assert got["choice"]["slug"].startswith(datetime.now(IST).strftime("%d%m%y_"))


def test_generate_with_nothing_to_go_on_gives_none(stack, make_user):
    assert _generate(_client(make_user), text="  ", new_reporter="NAYA", story_type="AV")["choice"] is None


def test_a_changed_district_or_type_keeps_the_words_without_the_model(stack, make_user, monkeypatch):
    _no_model(monkeypatch)
    client = _client(make_user)
    item = _story()
    got = _generate(client, reporter_id=_reporter_of(item), item_id=item, words="BUS HADSA", city_code="KTA", story_type="PKG")
    assert got["choice"]["slug"].endswith("_KTA_BUS_HADSA_PKG_SANJAY")


def test_generate_needs_a_login_that_may_review(stack, make_user):
    from fastapi.testclient import TestClient

    from app.main import app
    assert TestClient(app).post("/desk/slug/generate", json={"text": "x"}).status_code in (401, 403)
    viewer = _client(make_user, username="only_looks", role="chief_editor")
    assert viewer.post("/desk/slug/generate", json={"text": "x"}).status_code == 403


def test_generate_says_busy_when_the_model_has_a_queue_and_lets_go_after(stack, make_user, model_on, monkeypatch):  # noqa: F811
    from app import intake
    monkeypatch.setattr(intake, "SLOT_WAIT_SECONDS", 0.05)
    client = _client(make_user)
    taken = [intake._MAGIC_SLOTS.acquire(blocking=False) for _ in range(2)]
    try:
        ask = dict(new_reporter="NAYA", story_type="AV")
        assert _generate(client, **ask) == {"choice": None, "busy": True}
    finally:
        [intake._MAGIC_SLOTS.release() for got in taken if got]
    assert _generate(client, **ask)["choice"]["model"] is True


def test_an_edit_of_an_older_built_slug_keeps_its_words(stack, make_user, monkeypatch):
    _no_model(monkeypatch)
    client = _client(make_user)
    item = _story()
    _set(uuid.UUID(item), slug="221226_JPR_BUS_HADSA_AV_SANJAY")
    version = client.get(f"/desk/items/{item}").json()["item"]["version"]
    r = client.patch(f"/desk/items/{item}", json={"version": version, "story_type": "PKG"})
    assert r.status_code == 200 and r.json()["item"]["slug"].endswith("_JPR_BUS_HADSA_PKG_SANJAY")


@pytest.mark.parametrize("typed, folder", [
    ("221226_Jpr_Bus_Hadsa_avb_Younus", "221226_Jpr_Bus_Hadsa_avb_Younus"), ("BUS HADSA jaipur", "BUS_HADSA_jaipur"),
    ("../../etc/passwd", "etc_passwd")])
def test_a_slug_in_any_form_goes_all_the_way_to_the_feed(desk, local_ftp, typed, folder):  # noqa: F811
    from app.db import session_scope
    from app.models import Item, Story
    from sqlalchemy import select
    item = _story(intake_state="needs_desk")
    version = desk.get(f"/desk/items/{item}").json()["item"]["version"]
    r = desk.patch(f"/desk/items/{item}", json={"version": version, "slug": typed})
    assert r.status_code == 200 and r.json()["item"]["slug"] == folder, r.text
    assert desk.post(f"/desk/items/{item}/approve", json={}).status_code == 200
    _run("default")
    _run()
    with session_scope() as db:
        story = db.scalar(select(Story).where(Story.item_id == uuid.UUID(item)))
        row = db.get(Item, uuid.UUID(item))
        assert (story.state, story.title, row.intake_state) == ("ready", folder, "on_ftp")


@pytest.mark.parametrize("typed", ["??", "A", "NUL", "X" * 161])
def test_only_a_slug_that_cannot_name_a_folder_is_refused(stack, make_user, typed):
    client = _client(make_user)
    item = _story()
    version = client.get(f"/desk/items/{item}").json()["item"]["version"]
    assert client.patch(f"/desk/items/{item}", json={"version": version, "slug": typed}).status_code == 422
