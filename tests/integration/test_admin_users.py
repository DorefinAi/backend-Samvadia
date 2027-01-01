"""Users page (/access): add, remove (switch off), restore and reset a password through /admin/users, with the role
rules: a super admin manages anyone, an admin only people below admin, nobody their own role or login, and the last
super admin always stays."""
import uuid

import pytest

from tests.integration.conftest import PASSWORD

NEW_PASSWORD = "another-pass-456"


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


def add(client, status=200, **body):
    body = {"name": "New Person", "username": "newperson", "password": PASSWORD, "role": "assignment_desk", **body}
    r = client.post("/admin/users", json=body)
    assert r.status_code == status, r.text
    return r.json()


def patch(client, user_id, status=200, **body):
    r = client.patch(f"/admin/users/{user_id}", json=body)
    assert r.status_code == status, r.text
    return r.json()


def test_super_admin_makes_another_super_admin_who_can_sign_in_and_manage(login):
    boss = login("boss", "super_admin")
    made = add(boss, name="  Second Boss ", username="Boss2", role="super_admin", email=" Boss2@Example.com ")["user"]
    assert made["username"] == "boss2" and made["name"] == "Second Boss" and made["email"] == "boss2@example.com"
    assert made["role"] == "super_admin" and made["active"] is True

    second = login("boss2")
    me = second.get("/me").json()
    assert me["user"]["role"] == "super_admin"
    add(second, username="deskone")  # the new super admin can manage users at once


def test_admin_adds_only_below_admin(login):
    admin = login("ritika", "admin")
    add(admin, username="desk1", role="assignment_desk")
    add(admin, username="editor1", role="chief_editor")
    for role in ("admin", "super_admin"):
        add(admin, 403, username=f"x{role}", role=role)


def test_desk_roles_cannot_add_users(login):
    for role in ("assignment_desk", "chief_editor"):
        client = login(f"user_{role}", role)
        add(client, 403, username=f"made_by_{role}")


def test_username_taken_and_removed_login_named(login, make_user):
    boss = login("boss", "super_admin")
    make_user("taken", "assignment_desk")
    assert "taken" in add(boss, 409, username="TAKEN")["detail"].lower()
    make_user("gone", "assignment_desk", active=False, name="Gone Person")
    assert "Restore it" in add(boss, 409, username="gone")["detail"]


def test_bad_input_refused(login):
    boss = login("boss", "super_admin")
    add(boss, 422, name="   ")
    add(boss, 422, email="not-an-email")
    add(boss, 422, password="short")
    add(boss, 422, username="has space")


def test_remove_signs_out_and_restore_lets_back_in(login, make_user):
    boss = login("boss", "super_admin")
    user_id = make_user("mohit", "assignment_desk")
    mohit = login("mohit")
    assert mohit.get("/me").status_code == 200

    assert patch(boss, user_id, active=False)["user"]["active"] is False
    assert mohit.get("/me").status_code == 401  # signed out everywhere at once
    login("mohit", status=401)

    assert patch(boss, user_id, active=True)["user"]["active"] is True
    login("mohit")


def test_reset_password(login, make_user):
    boss = login("boss", "super_admin")
    user_id = make_user("sunita", "assignment_desk")
    old = login("sunita")
    patch(boss, user_id, password=NEW_PASSWORD)
    assert old.get("/me").status_code == 401
    login("sunita", status=401)
    login("sunita", password=NEW_PASSWORD)


def test_password_change_is_in_the_audit_without_the_password(login, make_user):
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Audit
    boss = login("boss", "super_admin")
    for username, role in (("lead", "admin"), ("desk", "assignment_desk"), ("chief", "chief_editor")):
        user_id = make_user(username, role)
        patch(boss, user_id, password=NEW_PASSWORD)
        login(username, password=NEW_PASSWORD)
        with session_scope() as db:
            row = db.scalars(select(Audit).where(Audit.action == "user.edit", Audit.target_id == str(user_id))).one()
            assert row.after["password_changed"] is True
            assert NEW_PASSWORD not in str(row.before) + str(row.after) and "password_hash" not in row.after
    patch(boss, user_id, active=False)
    with session_scope() as db:
        rows = db.scalars(select(Audit).where(Audit.target_id == str(user_id))).all()
        assert sum("password_changed" in (r.after or {}) for r in rows) == 1  # only the password change says so


def test_admin_cannot_touch_admins_or_super_admins(login, make_user):
    admin = login("ritika", "admin")
    other_admin = make_user("admin2", "admin")
    boss = make_user("boss", "super_admin")
    desk = make_user("desk1", "assignment_desk")
    for target in (other_admin, boss):
        patch(admin, target, 403, active=False)
        patch(admin, target, 403, password=NEW_PASSWORD)
    patch(admin, desk, 403, role="admin")  # cannot lift anyone to their own level
    patch(admin, desk, active=False)


def test_nobody_changes_their_own_role_or_login(login, make_user):
    make_user("boss2", "super_admin")  # so "last super admin" is not why it is refused
    boss = login("boss", "super_admin")
    me = boss.get("/me").json()["user"]["id"]
    assert "own" in patch(boss, me, 403, active=False)["detail"]
    assert "own" in patch(boss, me, 403, role="admin")["detail"]
    patch(boss, me, password=NEW_PASSWORD, current_password=PASSWORD)  # one's own password may change
    assert boss.get("/me").status_code == 200  # and keeps the session it was done from


def test_admin_changes_own_password_but_nothing_else(login):
    admin = login("ritika", "admin")
    me = admin.get("/me").json()["user"]["id"]
    patch(admin, me, password=NEW_PASSWORD, current_password=PASSWORD)
    assert admin.get("/me").status_code == 200
    login("ritika", password=NEW_PASSWORD)
    patch(admin, me, 403, active=False)
    patch(admin, me, 403, role="super_admin")
    patch(admin, me, 403, role="assignment_desk")


def test_desk_cannot_use_the_users_api_on_itself(login):
    desk = login("mohit", "assignment_desk")
    patch(desk, desk.get("/me").json()["user"]["id"], 403, password=NEW_PASSWORD)


def test_name_username_and_email_can_be_edited(login, make_user):
    boss = login("boss", "super_admin")
    user_id = make_user("mohit", "assignment_desk")
    mohit = login("mohit")
    user = patch(boss, user_id, name=" Mohit Jain ", username="Mohit.J", email="M@X.in")["user"]
    assert (user["name"], user["username"], user["email"]) == ("Mohit Jain", "mohit.j", "m@x.in")
    assert mohit.get("/me").json()["user"]["username"] == "mohit.j"  # a new username signs nobody out
    login("mohit", status=401)
    login("mohit.j")
    assert patch(boss, user_id, name="M Jain")["user"]["email"] == "m@x.in"  # what is not sent stays
    assert patch(boss, user_id, email=None)["user"]["email"] is None


def test_edits_are_checked_and_a_refused_one_changes_nothing(login, make_user):
    boss = login("boss", "super_admin")
    user_id = make_user("mohit", "assignment_desk")
    make_user("taken", "assignment_desk")
    make_user("gone", "assignment_desk", active=False)
    assert "taken" in patch(boss, user_id, 409, name="New", username="TAKEN")["detail"]
    assert "Restore it" in patch(boss, user_id, 409, username="gone")["detail"]
    for bad in ({"name": "  "}, {"name": None}, {"username": "a b"}, {"username": "ab"}, {"email": "nope"}, {"email": "a@b.c" * 60}):
        patch(boss, user_id, 422, **bad)
    user = next(u for u in boss.get("/admin/users").json()["users"] if u["id"] == str(user_id))
    assert (user["name"], user["username"]) == ("Mohit", "mohit")
    patch(boss, user_id, username="MOHIT")  # their own


def test_who_may_edit_details(login, make_user):
    admin, desk = login("ritika", "admin"), login("mohit", "assignment_desk")
    boss = make_user("boss", "super_admin")
    patch(admin, boss, 403, username="mine")
    patch(admin, admin.get("/me").json()["user"]["id"], name="Ritika S", username="ritika.s")
    patch(desk, desk.get("/me").json()["user"]["id"], 403, name="Me")


def test_own_password_needs_the_current_one(login):
    boss = login("boss", "super_admin")
    me = boss.get("/me").json()["user"]["id"]
    assert "current password" in patch(boss, me, 422, password=NEW_PASSWORD)["detail"]
    assert "not right" in patch(boss, me, 422, password=NEW_PASSWORD, current_password="wrong-one-1")["detail"]
    login("boss")  # still the old one
    for _ in range(9):
        patch(boss, me, 422, password=NEW_PASSWORD, current_password="wrong-one-1")
    patch(boss, me, 429, password=NEW_PASSWORD, current_password=PASSWORD)  # no endless guessing
    patch(boss, me, name="Boss B")  # the rest needs no password


def _deny(username, permission):
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import User, UserPermissionOverride
    with session_scope() as db:
        user_id = db.scalar(select(User.id).where(User.username == username))
        db.merge(UserPermissionOverride(user_id=user_id, permission=permission, allowed=False))


def test_what_the_owner_took_does_not_come_back_through_a_new_login(login):
    admin, boss = login("ritika", "admin"), login("boss", "super_admin")
    _deny("ritika", "desk.review")
    _deny("boss", "feed.manage")
    assert "desk.review" in add(admin, 403, username="mydesk", role="assignment_desk")["detail"]
    add(admin, username="editor1", role="chief_editor")  # a role without it
    add(boss, 403, username="boss2", role="super_admin")
    add(boss, username="desk2", role="assignment_desk")


def test_somebody_removed_while_their_change_waited_does_not_get_it_through(login, make_user):
    """Their request passed the first check; the removal is committed before it gets the lock."""
    import threading
    import time

    from sqlalchemy import delete, select

    from app.db import SessionLocal
    from app.models import User, UserSession
    from app.security import lock_admin_changes
    out = login("out", "super_admin")
    target = make_user("mohit", "assignment_desk")
    got = []
    with SessionLocal() as db:
        lock_admin_changes(db)
        asks = [threading.Thread(target=lambda: got.append(out.patch(f"/admin/users/{target}", json={"password": NEW_PASSWORD}).status_code)),
                threading.Thread(target=lambda: got.append(out.post("/admin/users", json={
                    "name": "Mine", "username": "mine", "password": PASSWORD, "role": "super_admin"}).status_code))]
        for t in asks:
            t.start()
        time.sleep(0.6)
        assert got == []  # both wait
        user = db.scalar(select(User).where(User.username == "out"))
        user.active = False
        db.execute(delete(UserSession).where(UserSession.user_id == user.id))
        db.commit()
    for t in asks:
        t.join(10)
    assert got == [401, 401]
    login("mohit")
    login("mine", status=401)


def test_a_sign_in_during_a_password_change_does_not_outlive_it(login, make_user):
    import threading
    import time

    from sqlalchemy import func, select

    from app.db import SessionLocal, session_scope
    from app.models import User, UserSession
    from app.security import end_all_sessions, hash_password
    user_id = make_user("mohit", "assignment_desk")
    got = []
    with SessionLocal() as db:  # the change has written the new password and is about to commit
        db.get(User, user_id).password_hash = hash_password(NEW_PASSWORD)
        db.flush()
        t = threading.Thread(target=lambda: got.append(login("mohit", status=401)))
        t.start()
        time.sleep(0.5)
        end_all_sessions(db, user_id)
        db.commit()
    t.join(10)
    assert got  # refused with the old password
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(UserSession).where(UserSession.user_id == user_id)) == 0


def test_list_shows_removed_logins(login, make_user):
    boss = login("boss", "super_admin")
    make_user("gone", "assignment_desk", active=False)
    users = {u["username"]: u for u in boss.get("/admin/users").json()["users"]}
    assert users["gone"]["active"] is False and users["boss"]["active"] is True


def test_reporter_login_needs_a_reporter(login):
    boss = login("boss", "super_admin")
    assert "reporter" in add(boss, 422, username="rep1", role="reporter")["detail"]
    add(boss, 422, username="rep2", role="reporter", reporter_id=str(uuid.uuid4()))


def _age(username, **ago):
    """The person's login was made so long ago."""
    from datetime import timedelta

    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import User, UserSession
    with SessionLocal() as db:
        for s in db.scalars(select(UserSession).join(User, User.id == UserSession.user_id).where(User.username == username)):
            s.created_at -= timedelta(**ago)
        db.commit()


def test_a_desk_login_lasts_24_hours(login):
    desk = login("deskday", "assignment_desk")
    _age("deskday", hours=23, minutes=55)
    assert desk.get("/me").status_code == 200  # and using the desk does not make it longer
    _age("deskday", minutes=10)
    r = desk.get("/me")
    assert (r.status_code, r.json()["detail"]) == (401, "Your session has ended. Sign in again.")
    assert login("deskday").get("/me").status_code == 200


def test_the_cookie_ends_with_the_login(make_user):
    from fastapi.testclient import TestClient

    from app.main import app
    make_user("deskcookie", "assignment_desk")
    r = TestClient(app).post("/auth/login", json={"username": "deskcookie", "password": PASSWORD})
    assert "max-age=86400" in r.headers["set-cookie"].lower()


def test_a_reporter_stays_signed_in_for_a_week(make_user):
    from app.security import session_length
    assert session_length("reporter").days == 7 and session_length("super_admin").days == 1
