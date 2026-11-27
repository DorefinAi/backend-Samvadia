"""GET /desk/items/{id}/footage/search through the real API: who may search. No FTP is reached."""
from datetime import datetime, timezone

import pytest

from tests.integration.conftest import PASSWORD


def _client(make_user, username, role):
    from fastapi.testclient import TestClient

    from app.main import app

    make_user(username, role)
    client = TestClient(app)
    assert client.post("/auth/login", json={"username": username, "password": PASSWORD}).status_code == 200
    return client


def _story():
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item

    now = datetime.now(timezone.utc)
    with session_scope() as db:
        item = Item(org_id=get_settings().org_id, source="outlook", headline="h", body="b", intake_state="on_ftp",
                    review_state="pending", received_at=now, last_message_at=now)
        db.add(item)
        db.flush()
        return str(item.id)


@pytest.fixture
def no_ftp(monkeypatch):
    from app.api import desk

    logins = []
    monkeypatch.setattr(desk, "_connect", lambda: logins.append(1) or pytest.fail("the FTP was reached"))
    return logins


def test_a_reader_without_review_rights_is_refused(make_user, no_ftp):
    client = _client(make_user, "chief1", "chief_editor")  # can read the desk, cannot review
    r = client.get(f"/desk/items/{_story()}/footage/search", params={"q": "patwari"})
    assert r.status_code == 403
    assert no_ftp == []


def test_the_desk_gets_a_422_for_a_story_with_no_district(make_user, no_ftp):
    client = _client(make_user, "desk1", "assignment_desk")
    r = client.get(f"/desk/items/{_story()}/footage/search")
    assert r.status_code == 422 and "no district" in r.json()["detail"]
    assert no_ftp == []


def test_bad_parameters_are_refused(make_user, no_ftp):
    client = _client(make_user, "desk1", "assignment_desk")
    iid = _story()
    assert client.get(f"/desk/items/{iid}/footage/search", params={"days": 8}).status_code == 422
    assert client.get(f"/desk/items/{iid}/footage/search", params={"q": "x" * 201}).status_code == 422
    assert no_ftp == []
