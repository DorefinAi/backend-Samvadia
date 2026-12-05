"""Brain entry point (app/brain/service.py) against a mock llama-server: every call saved to ai_runs, failures never
block, one retry, candidates = the same district's recent events, the serving check. No model is loaded."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

NOW = datetime.now(timezone.utc)
BODY = "जयपुर। नगर निगम ने आज अतिक्रमण हटाया। महापौर सौम्या गुर्जर मौके पर रहीं।"
ANSWER = {"action": "APPROVE", "reject_reason": None, "beat": "Civic", "event": {"id": None, "new_name": "Encroachment drive"},
          "entities": ["सौम्या गुर्जर"], "urgency": "TODAY", "sensitivity": "NORMAL",
          "slug": "031226_JPR_ATIKRAMAN_AV_RAMESH", "headline": "जयपुर में अतिक्रमण हटाया"}


class MockLlama:
    """Stands in for llama-server's /v1/chat/completions."""

    def __init__(self, replies):
        self.replies, self.requests = list(replies), []

    def __call__(self, url, json=None, timeout=None):
        self.requests.append(json)
        reply = self.replies.pop(0) if self.replies else self.replies_last
        self.replies_last = reply
        if isinstance(reply, Exception):
            raise reply
        req = httpx.Request("POST", url)
        if isinstance(reply, int):
            return httpx.Response(reply, request=req)
        return httpx.Response(200, request=req, json={"choices": [{"message": {"content": reply}}]})


@pytest.fixture
def llama(monkeypatch):
    def install(*replies):
        mock = MockLlama(replies)
        monkeypatch.setattr("app.brain.llm_client.httpx.post", mock)
        monkeypatch.setattr("app.brain.llm_client.httpx.get", lambda url, timeout=None: httpx.Response(
            200, request=httpx.Request("GET", url), json=[{"id": 0, "path": "champion.gguf", "scale": 1.0}]))
        return mock
    return install


def _item(district="JPR", body=BODY):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        item = Item(org_id=get_settings().org_id, source="whatsapp", headline="अतिक्रमण", body=body, kind="story",
                    intake_state="ready", review_state="pending", received_at=NOW, last_message_at=NOW,
                    district_code=district, conversation_key=str(uuid.uuid4()))
        db.add(item)
        db.flush()
        return item.id


def _suggest(item_id, desk="assignment"):
    from app.brain import service
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        run = service.suggest(db, db.get(Item, item_id), desk=desk)
        return {"errors": run.errors, "parsed": run.parsed_output, "usable": service.usable(run),
                "messages": run.prompt_messages, "version": run.prompt_version, "model": run.model_version}


def _runs():
    from sqlalchemy import func, select

    from app.db import session_scope
    from app.models import AiRun
    with session_scope() as db:
        return db.scalar(select(func.count()).select_from(AiRun))


def test_a_good_answer_is_saved_and_usable(llama):
    mock = llama(json.dumps(ANSWER, ensure_ascii=False))
    out = _suggest(_item())
    assert out["errors"] == [] and out["usable"]["beat"] == "Civic" and _runs() == 1
    req = mock.requests[0]
    assert req["temperature"] == 0.1 and req["chat_template_kwargs"] == {"enable_thinking": False}
    assert req["response_format"]["schema"]["required"][0] == "action"
    assert out["model"].endswith("+base") and out["version"]


def test_a_bad_answer_is_saved_with_its_problems(llama):
    llama(json.dumps({**ANSWER, "entities": ["मुख्यमंत्री"]}, ensure_ascii=False))
    out = _suggest(_item())
    assert out["usable"] is None and any("not in the story" in e for e in out["errors"]) and _runs() == 1


def test_server_down_retries_once_saves_the_failure_and_never_raises(llama):
    mock = llama(httpx.ConnectError("refused"), httpx.ConnectError("refused"))
    out = _suggest(_item())
    assert len(mock.requests) == 2 and "ConnectError" in out["errors"][0] and _runs() == 1


def test_a_client_error_is_not_retried(llama):
    mock = llama(400)
    _suggest(_item())
    assert len(mock.requests) == 1


def test_other_desks_are_not_enabled(llama):
    from app.brain import NotEnabled
    llama(json.dumps(ANSWER))
    with pytest.raises(NotEnabled):
        _suggest(_item(), desk="editorial")


def test_candidates_are_the_same_districts_recent_events(llama):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import StoryEvent
    with session_scope() as db:
        org = get_settings().org_id
        db.add_all([StoryEvent(id=uuid.uuid4(), org_id=org, name="Jaipur encroachment drive", district_code="JPR",
                               last_seen=NOW - timedelta(hours=10)),
                    StoryEvent(id=uuid.uuid4(), org_id=org, name="Old Jaipur fair", district_code="JPR",
                               last_seen=NOW - timedelta(hours=100)),
                    StoryEvent(id=uuid.uuid4(), org_id=org, name="Ajmer strike", district_code="AJM",
                               last_seen=NOW - timedelta(hours=1))])
    llama(json.dumps(ANSWER, ensure_ascii=False))
    user = _suggest(_item())["messages"][1]["content"]
    assert "Jaipur encroachment drive" in user and "Old Jaipur fair" not in user and "Ajmer strike" not in user


def test_serving_uses_the_champion_only_on_the_current_prompt(tmp_path, monkeypatch, caplog):
    from app.brain import serving
    from app.brain.prompt import PROMPT_VERSION
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "brain_serving_dir", str(tmp_path))
    assert serving.active_model().adapter_version is None  # no champion.txt: base
    (tmp_path / "champion.txt").write_text("desk-v20261207")
    meta = tmp_path / "adapters" / "desk-v20261207"
    meta.mkdir(parents=True)
    (meta / "train_meta.json").write_text(json.dumps({"prompt_version": "desk-p0-old"}))
    m = serving.active_model()
    assert m.adapter_version is None and m.lora == []  # base: llm_client switches every loaded adapter off
    assert any("using the base model" in r.getMessage() for r in caplog.records)
    (meta / "train_meta.json").write_text(json.dumps({"prompt_version": PROMPT_VERSION}))
    m = serving.active_model()
    assert m.adapter_version == "desk-v20261207" and m.lora == [{"id": 0, "scale": 1.0}]


def test_layer3_is_empty_while_off():
    from app.brain import retrieval
    assert retrieval.past_examples(None, None) == []


def test_the_base_model_switches_off_every_loaded_adapter(monkeypatch):
    """Review fix 4: after a rollback the old champion may still be loaded; base requests send it at scale 0."""
    from app.brain import llm_client
    loaded = [{"id": 0, "scale": 1.0}, {"id": 1, "scale": 1.0}]
    monkeypatch.setattr("app.brain.llm_client.httpx.get", lambda url, timeout=None: httpx.Response(
        200, request=httpx.Request("GET", url), json=loaded))
    assert llm_client.full_lora([]) == [{"id": 0, "scale": 0.0}, {"id": 1, "scale": 0.0}]
    assert llm_client.full_lora([{"id": 0, "scale": 1.0}]) == [{"id": 0, "scale": 1.0}, {"id": 1, "scale": 0.0}]

    def down(url, timeout=None):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr("app.brain.llm_client.httpx.get", down)
    assert llm_client.full_lora([{"id": 0, "scale": 1.0}]) == [{"id": 0, "scale": 1.0}]
    assert llm_client.full_lora([]) == [{"id": 0, "scale": 0.0}]  # review R3: base never runs a start-up adapter


def test_serving_survives_a_bad_train_meta(tmp_path, monkeypatch):
    from app.brain import serving
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "brain_serving_dir", str(tmp_path))
    (tmp_path / "champion.txt").write_text("desk-vX")
    (tmp_path / "adapters" / "desk-vX").mkdir(parents=True)
    (tmp_path / "adapters" / "desk-vX" / "train_meta.json").write_text("[1, 2]")  # JSON, but not an object
    assert serving.active_model().adapter_version is None
