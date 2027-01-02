"""Profile, leaderboard, log and the FTP folders page: who did what, who may see it, and nothing counted twice."""
import uuid
from datetime import timedelta

import pytest

from tests.integration.conftest import PASSWORD


@pytest.fixture
def login(make_user):
    from fastapi.testclient import TestClient

    from app.main import app

    def sign_in(username, role=None, password=PASSWORD, status=200):
        if role:
            make_user(username, role)
        client = TestClient(app)
        r = client.post("/auth/login", json={"username": username, "password": password})
        assert r.status_code == status, r.text
        if status == 200:
            client.headers["X-CSRF"] = r.json()["csrf_token"]
        return client
    return sign_in


def ask(client, path, status=200, **params):
    r = client.get(path, params=params)
    assert r.status_code == status, r.text
    return r.json()


def story(slug, by=(), state="approved", days_ago=0, kind=None, **more):
    """One story and its decisions: by = (user id, action, minutes after it came) in order."""
    from app.config import get_settings
    from app.db import session_scope
    from app.jobs import now
    from app.models import Decision, Item, Story
    came = now() - timedelta(days=days_ago, minutes=90)
    org = get_settings().org_id
    with session_scope() as db:
        item = Item(org_id=org, source="whatsapp", slug=slug, headline=f"Headline {slug}", review_state=state,
                    received_at=came, last_message_at=came, **more)
        db.add(item)
        db.flush()
        for user_id, action, minutes in by:
            db.add(Decision(org_id=org, item_id=item.id, action=action, user_id=user_id, snapshot={},
                            reject_reason="other" if action == "reject" else None, created_at=came + timedelta(minutes=minutes)))
        for version, k in enumerate(kind or ["original"], start=1):
            if by:
                db.add(Story(org_id=org, item_id=item.id, version=version, kind=k, slug=slug, title=slug, description="x",
                             district="Jaipur", guid=f"g-{uuid.uuid4()}", read_seconds=1, state="ready", created_by=by[0][0]))
        return str(item.id)


@pytest.fixture
def reasons():
    """The reject reason the stories here use."""
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import RejectReason
    with session_scope() as db:
        if db.scalar(select(RejectReason).where(RejectReason.code == "other")) is None:
            db.add(RejectReason(code="other", label="Other"))


def test_a_story_counts_once_for_who_approved_it_last(login, make_user, reasons, monkeypatch):
    from app.api import people as api
    # a fixed start, or this would fail in the first hours of a month
    monkeypatch.setattr(api, "period_start", lambda p: None if p == "all" else api.today() - timedelta(days=3))
    asha, mohit = make_user("asha", "assignment_desk"), make_user("mohit", "assignment_desk")
    make_user("gone", "assignment_desk", active=False)
    story("A1", [(asha, "approve", 10)])
    story("A2", [(asha, "approve", 20)])
    story("M1", [(asha, "approve", 5), (mohit, "approve", 30)])  # approved again by Mohit
    story("K1", [(mohit, "approve", 5)], kind=["original", "kill"])  # withdrawn
    story("R1", [(mohit, "approve", 5), (mohit, "reject", 9)], state="rejected")
    story("OLD", [(mohit, "approve", 5)], days_ago=60)
    client = login("asha")
    for period, want in (("month", {"Asha": 2, "Mohit": 1}), ("all", {"Asha": 2, "Mohit": 2})):
        people = ask(client, "/desk/leaderboard", period=period)["people"]
        assert {p["name"]: p["approved"] for p in people} == want
    assert [p["place"] for p in people] == [1, 1]  # equal: the same place
    me = ask(client, "/desk/profile", period="all")
    assert me["approved"] == 2 and me["minutes_to_approve"] == 15 and (me["place"], me["of"]) == (1, 2)
    assert {r["slug"] for r in me["recent"]} == {"A1", "A2"} and sum(d["approved"] for d in me["days"]) == 2 and len(me["days"]) == 30


def test_who_sees_which_profile(login, make_user):
    desk = make_user("mohit", "assignment_desk")
    make_user("rep", "reporter")
    chief, admin = login("chief", "chief_editor"), login("ritika", "admin")
    assert ask(chief, "/desk/profile")["user"]["username"] == "chief"
    ask(chief, "/desk/profile", 403, user_id=str(desk))
    assert ask(admin, "/desk/profile", user_id=str(desk))["user"]["name"] == "Mohit"
    ask(admin, "/desk/profile", 404, user_id=str(uuid.uuid4()))
    names = [p["name"] for p in ask(chief, "/desk/leaderboard")["people"]]
    assert "Mohit" in names and "Chief" not in names and "Rep" not in names  # a chief editor cannot approve
    ask(login("rep"), "/desk/leaderboard", 403)


def test_the_log_is_for_admins_and_says_what_was_done_without_secrets(login, make_user, reasons):
    boss, desk = login("boss", "super_admin"), login("mohit", "assignment_desk")
    user_id = ask(desk, "/me")["user"]["id"]
    item = story("J1", [(uuid.UUID(user_id), "approve", 10)])
    boss.patch(f"/admin/users/{user_id}", json={"name": "Mohit Jain", "password": "another-pass-456", "email": "mohit@example.com"})
    login("my-secret-pass", status=401)
    for client in (desk, login("chief", "chief_editor")):
        r = client.get("/admin/log")
        assert r.status_code in (401, 403)
    entries = ask(boss, "/admin/log")["entries"]
    approve = next(e for e in entries if e["action"] == "decision.approve")
    assert (approve["who"], approve["what"], approve["item_id"]) == ("Mohit Jain", "J1", item)
    edit = next(e for e in entries if e["action"] == "user.edit")
    assert edit["detail"] == "name: Mohit to Mohit Jain, email changed, new password" and edit["what"] == "Mohit Jain"
    assert any(e["action"] == "signin.unknown_user" and e["who"] == "Unknown username" for e in entries)
    text = str(entries)
    assert "my-secret-pass" not in text and "another-pass-456" not in text and "example.com" not in text
    assert {e["kind"] for e in ask(boss, "/admin/log", kind="users")["entries"]} == {"users"}
    assert {e["kind"] for e in ask(boss, "/admin/log", kind="signins")["entries"]} == {"signins"}
    assert {e["user_id"] for e in ask(boss, "/admin/log", user_id=user_id)["entries"]} == {user_id}
    assert ask(boss, "/admin/log", to="2020-01-01")["entries"] == []


def test_giving_a_sender_a_reporter_is_not_an_edit_of_every_story(login):
    from app.db import session_scope
    from app.models import Audit
    boss = login("boss", "super_admin")
    me = uuid.UUID(ask(boss, "/me")["user"]["id"])
    edited = story("E1", [(me, "approve", 30)])
    with session_scope() as db:
        db.add(Audit(actor_id=me, action="item.edit", target_type="item", target_id=edited, after={"slug": "E1"}))
        for _ in range(5):
            db.add(Audit(actor_id=me, action="item.edit", target_type="item", target_id=story(f"W{_}"), after={"by_sender": True}))
    assert ask(boss, "/desk/profile", period="all")["edited"] == 1
    assert [e["what"] for e in ask(boss, "/admin/log", kind="stories")["entries"] if e["action"] == "item.edit"] == ["E1"]


def test_the_log_pages_without_losing_or_repeating_a_row(login, make_user, monkeypatch):
    from app.api import people
    from app.db import session_scope
    from app.jobs import now
    from app.models import Audit
    monkeypatch.setattr(people, "LOG_PAGE", 4)
    boss = login("boss", "super_admin")
    me = uuid.UUID(ask(boss, "/me")["user"]["id"])
    at = now() - timedelta(hours=1)
    for n in range(3):
        story(f"S{n}", [(me, "approve", 30)])
    with session_scope() as db:
        for n in range(7):  # one moment: as when one action writes several rows
            db.add(Audit(actor_id=me, action="reporter.edit", target_type="reporter", target_id=str(uuid.uuid4()), created_at=at))
        db.add(Audit(actor_id=None, action="item.kind", target_type="item", target_id=str(uuid.uuid4())))  # Samvadia itself
    everything, cursor, pages = [], None, 0
    while pages < 10:
        got = ask(boss, "/admin/log", **({"before": cursor} if cursor else {}))
        everything += got["entries"]
        cursor, pages = got["next"], pages + 1
        if not cursor:
            break
    ids = [e["id"] for e in everything]
    assert len(ids) == len(set(ids)) == 3 + 7 + 1  # with the sign-in, without Samvadia's own
    assert [e["at"] for e in everything] == sorted((e["at"] for e in everything), reverse=True)
    for bad in ("nonsense", f"{at.isoformat()}|2|{10**30}"):
        ask(boss, "/admin/log", 422, before=bad)
    ask(boss, "/admin/log", 422, to="9999-12-31")


def test_no_story_names_for_who_may_not_see_the_stories(login, make_user):
    from app.db import session_scope
    from app.models import UserPermissionOverride
    desk, boss = login("mohit", "assignment_desk"), login("boss", "super_admin")
    me = uuid.UUID(ask(desk, "/me")["user"]["id"])
    story("J1", [(me, "approve", 30)])
    assert ask(desk, "/desk/profile", period="all")["recent"]
    with session_scope() as db:
        for key in ("page.dashboard", "page.inbox"):
            db.add(UserPermissionOverride(user_id=me, permission=key, allowed=False))
        db.add(UserPermissionOverride(user_id=uuid.UUID(ask(boss, "/me")["user"]["id"]), permission="desk.view", allowed=False))
    got = ask(desk, "/desk/profile", period="all")
    assert got["approved"] == 1 and got["recent"] == []
    ask(boss, "/admin/log", 403)


def test_ftp_folders_of_every_day_and_whether_they_are_there(login, make_user, monkeypatch, tmp_path):
    from app.config import get_settings
    s = get_settings()
    monkeypatch.setattr(s, "newsroom_drive_dir", str(tmp_path))
    monkeypatch.setattr(s, "save_on_newsroom_drive", True)
    monkeypatch.setattr(s, "save_test_folder", "TESTS")
    who = make_user("mohit", "assignment_desk")
    by = [(who, "approve", 5)]
    story("TODAY_1", by, ftp_folder="/JAIPUR/A/TODAY_1")
    story("OLD_100%", by, days_ago=9, ftp_folder="/TONK/B/OLD_1")
    story("GONE", by, days_ago=9, ftp_folder="/TONK/B/GONE")
    story("BAD", by, days_ago=12, ftp_folder="/../outside")
    story("NOFOLDER", by)
    story("WAITING", [], state="pending", ftp_folder="/JAIPUR/A/WAITING")
    (tmp_path / "TESTS" / "JAIPUR" / "A" / "TODAY_1").mkdir(parents=True)  # saved in test mode
    (tmp_path / "TONK" / "B" / "OLD_1").mkdir(parents=True)  # saved at its real place
    (tmp_path.parent / "outside").mkdir(exist_ok=True)
    admin = login("ritika", "admin")
    got = ask(admin, "/desk/ftp/folders")
    assert got["total"] == 4 and got["folder_count"] == 4 and [d["count"] for d in got["days"]] == [1, 2, 1]
    assert {f["slug"]: f["on_drive"] for f in got["folders"]} == {"TODAY_1": True, "OLD_100%": True, "GONE": False, "BAD": False}
    assert [f["slug"] for f in ask(admin, "/desk/ftp/folders", q="100%")["folders"]] == ["OLD_100%"]
    assert {f["slug"] for f in ask(admin, "/desk/ftp/folders", day=got["days"][1]["date"])["folders"]} == {"OLD_100%", "GONE"}
    monkeypatch.setattr(s, "newsroom_drive_dir", str(tmp_path / "not-connected"))
    assert {f["on_drive"] for f in ask(admin, "/desk/ftp/folders")["folders"]} == {None}
    ask(login("mohit"), "/desk/ftp/folders", 403)
