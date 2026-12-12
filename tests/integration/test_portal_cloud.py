"""Cloud reporter portal, office side (app/services/portal_cloud.py) against an in-memory fake of Supabase's REST and
Auth admin APIs: pull (never twice, refused logins, the switch), the house slug as the footage key, status back to
the reporter, the cloud being down, and the logins tool."""
import json
import uuid
from datetime import datetime, timezone

import httpx
import pytest

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)
from tests.integration.test_duplicates import _reporter


class FakeCloud:
    """Just enough of PostgREST (submissions, portal_reporters) and GoTrue admin (users)."""

    def __init__(self):
        self.subs: dict[str, dict] = {}
        self.profiles: dict[str, dict] = {}
        self.users: dict[str, dict] = {}
        self.down = False
        self.fail_patch = False
        self.status = None  # every call answers this HTTP status
        self.fail_profile = False
        self.locations: dict[str, dict] = {}

    def add(self, reporter_id, *, active=True, **text) -> str:
        sid = str(uuid.uuid4())
        self.subs[sid] = {"id": sid, "created_at": datetime.now(timezone.utc).isoformat(), "pulled_at": None,
                          "headline": "चौमूं में बस हादसा", "body": "चौमूं में आज सुबह बस और ट्रक की टक्कर हुई।",
                          "slug_subject": "bus hadsa", "story_type": "AV", "notes": None, "urgent": False,
                          "status": "sent",
                          "portal_reporters": {"office_reporter_id": str(reporter_id) if reporter_id else None,
                                               "active": active}, **text}
        return sid

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(503)
        if self.status:
            return httpx.Response(self.status)
        path, params = request.url.path, request.url.params
        body = json.loads(request.content) if request.content else None
        if path.endswith("/rest/v1/submissions"):
            if request.method == "GET":
                return httpx.Response(200, json=[s for s in self.subs.values() if s["pulled_at"] is None])
            if request.method == "PATCH":
                if self.fail_patch:
                    return httpx.Response(500)
                self.subs[params["id"].removeprefix("eq.")].update(body)
                return httpx.Response(204)
        if path.endswith("/rest/v1/portal_reporters"):
            if request.method == "GET":
                return httpx.Response(200, json=[p for p in self.profiles.values()
                                                 if p["username"] == params["username"].removeprefix("eq.")])
            if request.method == "POST":
                if self.fail_profile:
                    return httpx.Response(409)
                self.profiles[body["user_id"]] = {**self.profiles.get(body["user_id"], {}), **body}
                return httpx.Response(201)
            if request.method == "PATCH":
                for p in self.profiles.values():
                    if p["username"] == params["username"].removeprefix("eq."):
                        p.update(body)
                return httpx.Response(204)
        if path.endswith("/rest/v1/portal_locations"):
            if request.method == "POST":
                for row in body:
                    self.locations[row["code"]] = {**({} if row["code"] in self.locations else {"active": True}),
                                                   **self.locations.get(row["code"], {}), **row}
                return httpx.Response(201)
            if request.method == "GET":
                return httpx.Response(200, json=[{"code": c} for c, r in self.locations.items() if r.get("active")])
            if request.method == "PATCH":
                self.locations[params["code"].removeprefix("eq.")].update(body)
                return httpx.Response(204)
        if "/auth/v1/admin/users" in path:
            if request.method == "POST":
                uid = str(uuid.uuid4())
                self.users[uid] = body
                return httpx.Response(200, json={"id": uid})
            if request.method == "PUT":
                self.users[path.rsplit("/", 1)[1]].update(body)
                return httpx.Response(200, json={})
            if request.method == "DELETE":
                self.users.pop(path.rsplit("/", 1)[1])
                return httpx.Response(200, json={})
        return httpx.Response(404)


@pytest.fixture
def cloud(monkeypatch):
    from app.config import get_settings
    from app.services import portal_cloud
    fake = FakeCloud()
    s = get_settings()
    monkeypatch.setattr(s, "portal_pull_enabled", True)
    monkeypatch.setattr(s, "portal_supabase_url", "https://portal.test")
    monkeypatch.setattr(s, "portal_service_key", "service-key")
    real = httpx.Client

    def client(*args, **kw):
        return real(*args, **{**kw, "transport": httpx.MockTransport(fake.handler)})
    monkeypatch.setattr(portal_cloud.httpx, "Client", client)
    return fake


def _with_district(reporter_id, code="JPR"):
    from app.db import session_scope
    from app.models import Reporter
    with session_scope() as db:
        db.get(Reporter, reporter_id).district_code = code
    return reporter_id


def _pull():
    from app.db import session_scope
    from app.services import portal_cloud
    with session_scope() as db:
        return portal_cloud.pull(db)


def _items(sid):
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        return db.scalars(select(Item).where(Item.conversation_key == f"portal:{sid}")).all()


def _run(handler, item_id):
    from app.db import session_scope
    with session_scope() as db:
        handler(db, {"item_id": str(item_id)})


def test_a_submission_becomes_one_story_of_its_reporter(desk, cloud):  # noqa: F811
    rep = _reporter(f"P{uuid.uuid4().hex[:6].upper()}")
    sid = cloud.add(rep, urgent=True, notes="बाइट FTP पर")
    assert _pull() == 1
    [item] = _items(sid)
    assert item.source == "portal" and item.reporter_id == rep and item.story_type == "AV"
    assert item.slug_subject == "bus hadsa" and item.priority == "breaking" and item.body.endswith("बाइट FTP पर")
    sub = cloud.subs[sid]
    assert sub["pulled_at"] and sub["office_item_id"] == str(item.id) and sub["status"] == "received"
    assert _pull() == 0  # pulled: not fetched again


def test_marking_pulled_failed_never_makes_a_second_story(desk, cloud):  # noqa: F811
    from app.services.portal_cloud import CloudError
    sid = cloud.add(_reporter(f"P{uuid.uuid4().hex[:6].upper()}"))
    cloud.fail_patch = True
    with pytest.raises(CloudError):
        _pull()
    assert len(_items(sid)) == 1 and cloud.subs[sid]["pulled_at"] is None  # stored here, not marked there
    cloud.fail_patch = False
    assert _pull() == 1
    assert len(_items(sid)) == 1 and cloud.subs[sid]["pulled_at"]


def test_a_login_not_linked_to_an_active_reporter_is_refused(desk, cloud):  # noqa: F811
    a = cloud.add(None)
    b = cloud.add(_reporter(f"P{uuid.uuid4().hex[:6].upper()}"), active=False)
    assert _pull() == 2
    for sid in (a, b):
        assert _items(sid) == [] and cloud.subs[sid]["status"] == "refused" and cloud.subs[sid]["pulled_at"]


def test_the_house_slug_is_the_footage_key_and_the_status_goes_back(desk, cloud):  # noqa: F811
    from app.db import session_scope
    from app.intake import finalize
    from app.models import Item, Job
    from app.tasks import portal_status
    sid = cloud.add(_reporter(f"P{uuid.uuid4().hex[:6].upper()}"))
    _pull()
    [item] = _items(sid)
    with session_scope() as db:
        it = db.get(Item, item.id)
        finalize(db, it)
        assert it.slug and it.slug_key and "JPR" in it.slug  # house slug, and the key the footage search uses
        assert db.query(Job).filter_by(dedupe_key=f"portal_status:{item.id}", status="pending").count() == 1
        slug = it.slug
    _run(portal_status, item.id)
    assert cloud.subs[sid]["status"] == "with_desk" and cloud.subs[sid]["slug"] == slug
    r = desk.post(f"/desk/items/{item.id}/reject", json={"reason": "quality", "note": "बाइट भेजें"})
    assert r.status_code == 200, r.text
    _run(portal_status, item.id)
    assert cloud.subs[sid]["status"] == "rejected" and "बाइट भेजें" in cloud.subs[sid]["status_note"]


def test_the_cloud_being_down_retries_later(desk, cloud):  # noqa: F811
    from app.db import session_scope
    from app.jobs import RetryLater
    from app.tasks import portal_pull
    cloud.add(_reporter(f"P{uuid.uuid4().hex[:6].upper()}"))
    cloud.down = True
    with session_scope() as db, pytest.raises(RetryLater):
        portal_pull(db, {})


def test_switched_off_nothing_moves(desk, cloud, monkeypatch):  # noqa: F811
    from app.config import get_settings
    from app.db import session_scope
    from app.events import item_changed
    from app.models import Item, Job
    sid = cloud.add(_reporter(f"P{uuid.uuid4().hex[:6].upper()}"))
    _pull()
    [item] = _items(sid)
    monkeypatch.setattr(get_settings(), "portal_pull_enabled", False)
    cloud.add(_reporter(f"P{uuid.uuid4().hex[:6].upper()}"))
    assert _pull() == 0
    with session_scope() as db:
        db.query(Job).filter_by(dedupe_key=f"portal_status:{item.id}").delete()
        item_changed(db, db.get(Item, item.id))
        assert db.query(Job).filter_by(dedupe_key=f"portal_status:{item.id}").count() == 0


def test_the_logins_tool(desk, cloud, tmp_path):  # noqa: F811
    from app.db import session_scope
    from app.services import portal_cloud
    code = f"P{uuid.uuid4().hex[:6].upper()}"
    _with_district(_reporter(code))
    with session_scope() as db:
        password = portal_cloud.set_login(db, code)
        assert len(password) == 12
        [user] = cloud.users.values()
        assert user["email"] == f"{code.lower()}@reporters.vartamaanai.com" and user["email_confirm"] is True
        [profile] = cloud.profiles.values()
        assert profile["username"] == code and profile["active"] is True
        with pytest.raises(ValueError, match="already has"):
            portal_cloud.set_login(db, code)
        assert portal_cloud.set_login(db, code, reset=True) != password
        assert portal_cloud.set_login(db, code, disable=True) is None
        [profile] = cloud.profiles.values()
        [user] = cloud.users.values()
        assert profile["active"] is False and user["ban_duration"] == "876000h"
        with pytest.raises(ValueError, match="no active reporter"):
            portal_cloud.set_login(db, "NOBODY_X")
        with pytest.raises(ValueError, match="no portal login"):
            portal_cloud.set_login(db, "NOBODY_X", disable=True)


def test_the_logins_tool_never_writes_passwords_into_git(tmp_path, monkeypatch):
    from argparse import Namespace

    from app import cli
    (tmp_path / ".git").mkdir()
    with pytest.raises(SystemExit, match="inside a git repository"):
        cli.portal_login(Namespace(code=["X"], out=str(tmp_path / "logins.csv"), reset=False, disable=False))


def test_an_unreadable_submission_is_refused_and_the_rest_go_on(desk, cloud):  # noqa: F811
    """Review: one bad row (oldest first) must never hold up every later story."""
    rep = _reporter(f"P{uuid.uuid4().hex[:6].upper()}")
    bad = cloud.add(rep, created_at="not a date")
    good = cloud.add(rep)
    assert _pull() == 2
    assert cloud.subs[bad]["status"] == "refused" and cloud.subs[bad]["pulled_at"] and _items(bad) == []
    assert len(_items(good)) == 1 and cloud.subs[good]["status"] == "received"


def test_a_refused_call_fails_the_job_visibly(desk, cloud):  # noqa: F811
    """Review: a wrong key (401) is not retried forever in silence; a busy cloud (429) is."""
    from app.db import session_scope
    from app.jobs import GiveUp, RetryLater
    from app.tasks import portal_pull
    cloud.status = 401
    with session_scope() as db, pytest.raises(GiveUp):
        portal_pull(db, {})
    cloud.status = 429
    with session_scope() as db, pytest.raises(RetryLater):
        portal_pull(db, {})


def test_older_portal_api_stories_keep_their_footage_key(desk, cloud):  # noqa: F811
    """Review: the house-slug footage key is for cloud-portal stories only; phase 1 is unchanged."""
    from app.db import session_scope
    from app.intake import finalize, new_report
    from app.models import Reporter
    rep = _reporter(f"P{uuid.uuid4().hex[:6].upper()}")
    with session_scope() as db:
        item = new_report(db, db.get(Reporter, rep), headline="h", body="चौमूं में बस हादसा", notes=None,
                          subject="bus hadsa", story_type="AV", tags=[], received_at=datetime.now(timezone.utc))
        finalize(db, item)
        assert item.slug and item.slug_key is None and item.footage_status == "not_checked"


def test_a_backlog_gets_the_full_footage_wait_from_pickup(desk, cloud):  # noqa: F811
    """Review: stories sent while the office was off are not marked "no footage" the moment they arrive."""
    from datetime import timedelta

    from app.db import session_scope
    from app.intake import finalize
    from app.models import Item
    from app.services import footage
    rep = _with_district(_reporter(f"P{uuid.uuid4().hex[:6].upper()}"))
    sid = cloud.add(rep, created_at=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
    _pull()
    [item] = _items(sid)
    with session_scope() as db:
        it = db.get(Item, item.id)
        finalize(db, it)
        assert it.footage_status == "waiting"
        assert it.footage_wait_until >= datetime.now(timezone.utc) + footage.wait_hours() - timedelta(minutes=1)


def test_a_story_whose_slug_the_office_cannot_build_says_so(desk, cloud):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    from app.services import portal_cloud
    sid = cloud.add(_reporter(f"P{uuid.uuid4().hex[:6].upper()}"))
    _pull()
    [item] = _items(sid)
    with session_scope() as db:
        it = db.get(Item, item.id)
        it.intake_state = "needs_desk"
        fields = portal_cloud.status_fields(db, it)
    assert fields["status"] == "with_desk" and fields["status_note"] == "The desk is setting the slug."


def test_a_change_during_a_push_queues_one_more(desk, cloud):  # noqa: F811
    from app.db import session_scope
    from app.events import item_changed
    from app.models import Item, Job
    sid = cloud.add(_reporter(f"P{uuid.uuid4().hex[:6].upper()}"))
    _pull()
    [item] = _items(sid)
    key = f"portal_status:{item.id}"
    with session_scope() as db:
        db.query(Job).filter(Job.dedupe_key.like(f"{key}%")).delete(synchronize_session=False)
        item_changed(db, db.get(Item, item.id))
        db.query(Job).filter_by(dedupe_key=key).update({"status": "running"})
        item_changed(db, db.get(Item, item.id))  # the desk acts while that push runs
        assert db.query(Job).filter_by(dedupe_key=f"{key}:again", status="pending").count() == 1


def test_a_half_made_login_is_undone(desk, cloud):  # noqa: F811
    """Review: when the profile cannot be stored, the new Supabase user is deleted, so a second run works."""
    from app.db import session_scope
    from app.services import portal_cloud
    code = f"P{uuid.uuid4().hex[:6].upper()}"
    _with_district(_reporter(code))
    cloud.fail_profile = True
    with session_scope() as db, pytest.raises(portal_cloud.CloudRefused):
        portal_cloud.set_login(db, code)
    assert cloud.users == {}
    cloud.fail_profile = False
    with session_scope() as db:
        assert portal_cloud.set_login(db, code)


def test_no_login_for_a_reporter_without_a_district_folder(desk, cloud):  # noqa: F811
    from app.db import session_scope
    from app.services import portal_cloud
    code = f"P{uuid.uuid4().hex[:6].upper()}"
    _reporter(code)
    with session_scope() as db, pytest.raises(ValueError, match="district"):
        portal_cloud.set_login(db, code)
