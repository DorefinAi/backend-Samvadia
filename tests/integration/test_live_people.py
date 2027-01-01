"""Live people: POST /live/here and the presence / activity events on GET /events?app=desk (app/live.py)."""
import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager

import pytest

from tests.integration.conftest import PASSWORD

ITEM = str(uuid.uuid4())
SCREEN = {"w": 1440, "h": 900, "regions": [{"name": "chat-list", "x": 0, "y": 0.1, "w": 0.25, "h": 0.9}]}
PATH = [{"t": 0, "x": 0.1, "y": 0.2}, {"t": 400, "x": 0.5, "y": 0.6}]


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    from app import live
    from app.api import events
    monkeypatch.setattr(live, "board", live.Board())
    monkeypatch.setattr(events, "hub", events.Hub())  # its last id is from another test's events table
    monkeypatch.setattr(live, "TICK_SECONDS", 0.02)
    monkeypatch.setattr(events, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(events, "RECHECK_SECONDS", 0.1)


@pytest.fixture
def login(make_user):
    from fastapi.testclient import TestClient

    from app.main import app

    def sign_in(username, role=None):
        if role:
            make_user(username, role)
        client = TestClient(app)
        r = client.post("/auth/login", json={"username": username, "password": PASSWORD})
        assert r.status_code == 200, r.text
        client.headers["X-CSRF"] = r.json()["csrf_token"]
        return client
    return sign_in


def beat(client, tab, status=200, **body):
    r = client.post("/live/here", json={"client_id": tab, **body})
    assert r.status_code == status, r.text
    return r.json()


def allow(username, permission, allowed):
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import User, UserPermissionOverride
    with session_scope() as db:
        user_id = db.scalar(select(User.id).where(User.username == username))
        db.merge(UserPermissionOverride(user_id=user_id, permission=permission, allowed=allowed))


def story_event(app="desk", kind="item.changed", **payload):
    from app.db import session_scope
    from app.models import Event
    with session_scope() as db:
        row = Event(app=app, type=kind, payload=payload)
        db.add(row)
        db.flush()
        return row.id


class Stream:
    """One open GET /events, read as a browser reads it. It is also the request the endpoint gets."""
    method = "GET"

    def __init__(self, client, app, last_event_id):
        self.cookies, self.app = dict(client.cookies), app
        self.headers = {"Last-Event-ID": str(last_event_id)} if last_event_id is not None else {}
        self.got: list[tuple[str, dict, str | None]] = []  # event, data, id
        self.ended = False

    async def is_disconnected(self):
        return False

    async def read(self):
        from app.api import events
        response = await events.stream(self, app=self.app, recent=0)
        try:
            async for part in response.body_iterator:
                lines = dict(line.split(": ", 1) for line in part.strip().split("\n") if not line.startswith(":"))
                if "event" in lines:
                    self.got.append((lines["event"], json.loads(lines["data"]), lines.get("id")))
        finally:
            self.ended = True
            await response.body_iterator.aclose()

    def of(self, event):
        return [data for name, data, _ in self.got if name == event]

    async def until(self, check, seconds=8):
        """Wait until check() is true, and give what it returned."""
        for _ in range(int(seconds / 0.02)):
            if found := check():
                return found
            await asyncio.sleep(0.02)
        raise AssertionError(f"not seen; got {self.got}")

    def names(self):
        """Who the last presence says is on the desk."""
        return [p["name"] for p in self.of("presence")[-1]["people"]] if self.of("presence") else None


@asynccontextmanager
async def listening(client, app="desk", last_event_id=None):
    s = Stream(client, app, last_event_id)
    task = asyncio.create_task(s.read())
    try:
        await s.until(lambda: s.of("presence") or app == "reporter" or s.ended or task.done())
        if task.done():
            task.result()
        yield s
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def send(client, tab, **body):
    return await asyncio.to_thread(lambda: beat(client, tab, **body))


def test_everyone_on_the_desk_sees_who_is_there_and_reporters_do_not(login, make_user):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Reporter
    asha, chief = login("asha", "assignment_desk"), login("chief", "chief_editor")
    user_id = make_user("rep1", "reporter")
    with session_scope() as db:
        db.add(row := Reporter(org_id=get_settings().org_id, name="Rep One", slug_code="REPONE", user_id=user_id))
        db.flush()
        reporter_id = str(row.id)
    reporter = login("rep1")

    async def run():
        async with listening(chief) as desk, listening(asha) as own, listening(reporter, app="reporter") as portal:
            assert desk.of("presence") == [{"people": []}]  # on connect
            await send(asha, "asha-tab-1", page="/inbox", item_id=ITEM, chat_key="chat 1", mode="work", action="add_story",
                       screen=SCREEN, cursor=PATH)
            for s in (desk, own):
                await s.until(lambda s=s: s.names() == ["Asha"])
            person = desk.of("presence")[-1]["people"][0]
            assert person.pop("user_id") and person == {
                "client_id": "asha-tab-1", "name": "Asha", "role": "assignment_desk", "page": "/inbox", "item_id": ITEM, "chat_key": "chat 1",
                "mode": "work", "hidden": False}
            seen = len(desk.of("presence"))
            await send(asha, "asha-tab-1", page="/inbox", item_id=ITEM, chat_key="chat 1", mode="work", action="search")
            await asyncio.sleep(0.2)
            assert len(desk.of("presence")) == seen  # nothing the others see has changed
            assert not desk.of("activity") and not own.of("activity")
            await asyncio.to_thread(lambda: story_event("reporter", "mine", reporter_id=reporter_id))
            await portal.until(lambda: portal.of("mine"))
            assert [name for name, _, _ in portal.got] == ["mine"]  # their own story, and nothing of the desk
            async with listening(chief) as late:
                assert late.names() == ["Asha"]  # who was there already, on connect
    asyncio.run(run())


def test_activity_goes_only_to_those_who_look_and_the_last_action_only_to_admins(login):
    asha, boss, other = login("asha", "assignment_desk"), login("boss", "admin"), login("other", "admin")

    async def run():
        async with listening(boss) as admin, listening(other) as idle, listening(asha) as desk:
            await send(asha, "asha-tab-1", page="/inbox", action="open_chat")
            await admin.until(lambda: admin.names() == ["Asha"])
            assert not admin.of("activity")  # not watching yet
            assert (await send(boss, "boss-tab-1", page="/live", watch=True))["watched"] is False  # nobody else looks
            full = (await admin.until(lambda: admin.of("activity")))[0]["people"]
            person = {p["client_id"]: p for p in full}["asha-tab-1"]
            assert set(person) == {"client_id", "user_id", "name", "role", "page", "item_id", "mode", "hidden", "since",
                                   "action", "action_at", "screen", "cursor", "anchor"}
            assert person["page"] == "/inbox" and person["action"] == "open_chat" and person["action_at"]
            assert person["screen"] is None and person["cursor"] is None

            assert (await send(asha, "asha-tab-1", page="/inbox", screen=SCREEN, cursor=PATH))["watched"] is True
            await admin.until(lambda: len(admin.of("activity")) == 2)
            assert admin.of("activity")[1] == {"client_id": "asha-tab-1", "screen": SCREEN, "cursor": {"x": 0.5, "y": 0.6},
                                               "cursor_path": PATH}
            await send(asha, "asha-tab-1", page="/feed", action="search")
            await admin.until(lambda: len(admin.of("activity")) == 3)
            change = admin.of("activity")[2]
            assert change.pop("action_at") and change == {"client_id": "asha-tab-1", "page": "/feed", "action": "search"}
            await send(asha, "asha-tab-1", leave=True)
            await admin.until(lambda: admin.of("activity")[-1] == {"client_id": "asha-tab-1", "gone": True})
            assert not idle.of("activity") and not desk.of("activity")
            assert all(i is None for s in (admin, idle, desk) for _, _, i in s.got)
    asyncio.run(run())


ANCHOR = {"id": "story:" + ITEM, "x": 0.25, "y": 0.5}


def test_everyone_sees_the_others_cursors_but_not_what_they_did_last(login):
    """Owner, 2 Jan 2027: as in a shared document, the desk sees the admin and the admin sees the desk."""
    asha, chief, boss = login("asha", "assignment_desk"), login("chief", "chief_editor"), login("boss", "super_admin")

    async def run():
        async with listening(asha) as desk, listening(chief) as editor:
            assert (await send(asha, "asha-tab-1", page="/inbox", watch=True))["watched"] is False  # alone
            assert (await send(chief, "chief-tab-1", page="/inbox", watch=True))["watched"] is True
            assert (await send(boss, "boss-tab-1", page="/inbox", watch=True, action="send", screen=SCREEN, cursor=PATH,
                               anchor=ANCHOR))["watched"] is True
            for s in (desk, editor):
                seen = lambda s=s: [p for a in s.of("activity") for p in a.get("people", [a]) if p["client_id"] == "boss-tab-1"]  # noqa: E731
                await s.until(lambda: any(p.get("anchor") == ANCHOR for p in seen()))
                row = {k: v for p in seen() for k, v in p.items()}
                assert row["name"] == "Boss" and row["page"] == "/inbox" and row["cursor"] == {"x": 0.5, "y": 0.6}
                assert not {"action", "action_at", "since"} & set(row)
            await send(boss, "boss-tab-1", page="/inbox", watch=True, cursor=PATH)  # off every row
            await desk.until(lambda: desk.of("activity")[-1].get("anchor", 0) is None)
    asyncio.run(run())


def test_a_cursor_is_asked_for_only_while_somebody_has_the_same_page_open(login):
    from app import live
    asha, chief, boss = login("asha", "assignment_desk"), login("chief", "chief_editor"), login("boss", "admin")
    drawn = lambda: live.board.tabs["asha-tab-1"].row["cursor"]  # noqa: E731
    beat(chief, "chief-tab-1", page="/dashboard", watch=True)
    assert beat(asha, "asha-tab-1", page="/inbox", watch=True, cursor=PATH)["watched"] is False and drawn() is None
    beat(chief, "chief-tab-1", page="/inbox", watch=True)
    assert beat(asha, "asha-tab-1", page="/inbox", watch=True, cursor=PATH)["watched"] is True and drawn()
    beat(chief, "chief-tab-1", page="/dashboard", watch=True)
    assert drawn() is None
    beat(boss, "boss-tab-1", page="/live", watch=True)  # the Live page shows every page
    assert beat(asha, "asha-tab-1", page="/inbox", watch=True, cursor=PATH)["watched"] is True and drawn()


def test_two_paths_in_one_tick_stay_two():
    from app import live
    b = live.Board()
    state = {"page": None, "item_id": None, "chat_key": None, "mode": "view", "hidden": False, "action": None, "screen": None}
    boss, asha = ({"user_id": n, "name": n, "role": "admin"} for n in ("boss", "asha"))
    b.here("boss-tab-1", uuid.uuid4(), boss, watch=True, cursor=[], **state)
    b.here("asha-tab-1", uuid.uuid4(), asha, watch=False, cursor=[], **state)
    b.tick()
    listener = live.Listener(b, asyncio.Queue(), "boss", True)
    assert len(listener.frames()) == 2 and listener.frames() == []
    for _ in range(2):
        b.here("asha-tab-1", uuid.uuid4(), asha, watch=False, cursor=PATH, **state)
    b.tick()
    sent = [json.loads(f.split("data: ")[1]) for f in listener.frames()]
    assert sent == [{"client_id": "asha-tab-1", "cursor": {"x": 0.5, "y": 0.6}, "cursor_path": PATH},
                    {"client_id": "asha-tab-1", "cursor_path": PATH}]
    b.changed = True
    b.tick()
    assert listener.frames() == []  # a path is sent once


def test_screen_and_cursor_are_not_kept_when_nobody_watches(login):
    from app import live
    asha, boss = login("asha", "assignment_desk"), login("boss", "super_admin")
    tab = lambda: live.board.tabs["asha-tab-1"]  # noqa: E731
    assert beat(asha, "asha-tab-1", screen=SCREEN, cursor=PATH) == {"watched": False, "beat": 15}
    assert tab().row["screen"] is None and tab().row["cursor"] is None and tab().paths == []
    assert beat(boss, "boss-tab-1", watch=True, screen=SCREEN, cursor=PATH)["watched"] is False
    assert live.board.tabs["boss-tab-1"].row["cursor"] is None  # only the boss looks, and nobody is shown their own
    assert beat(asha, "asha-tab-1", screen=SCREEN, cursor=PATH, anchor=ANCHOR)["watched"] is True
    assert tab().row["anchor"] == ANCHOR and tab().row["screen"] == SCREEN and tab().row["cursor"] == {"x": 0.5, "y": 0.6} and tab().paths == [PATH]
    assert beat(boss, "boss-tab-1", watch=False)["watched"] is False
    assert not any(tab().row[k] for k in live.DRAWN) and tab().paths == []


def test_leaving_signing_out_and_silence_remove_a_tab(login, monkeypatch):
    from app import live
    asha, mina, boss = login("asha", "assignment_desk"), login("mina", "assignment_desk"), login("boss", "admin")
    beat(asha, "asha-tab-1")
    beat(asha, "asha-tab-2")
    beat(mina, "asha-tab-1", leave=True)  # not hers
    beat(mina, "asha-tab-1", status=409)
    assert set(live.board.tabs) == {"asha-tab-1", "asha-tab-2"}
    beat(asha, "asha-tab-1", leave=True)
    assert set(live.board.tabs) == {"asha-tab-2"}
    assert asha.post("/auth/logout").status_code == 200
    assert live.board.tabs == {}
    beat(asha, "asha-tab-2", status=401)

    async def run():
        async with listening(boss) as desk:
            await send(mina, "mina-tab-1")
            await desk.until(lambda: desk.names() == ["Mina"])
            monkeypatch.setattr(live, "GONE_SECONDS", 0.05)
            await desk.until(lambda: desk.names() == [])  # with no other beat coming in
    asyncio.run(run())


def test_losing_page_live_hides_the_last_action_on_an_open_stream(login):
    asha, boss = login("asha", "assignment_desk"), login("boss", "admin")

    async def run():
        async with listening(boss) as admin:
            await send(asha, "asha-tab-1", page="/inbox", action="open_chat")
            await send(boss, "boss-tab-1", watch=True)
            await admin.until(lambda: admin.of("activity"))
            assert admin.of("activity")[0]["people"][0]["action"] == "open_chat"
            await asyncio.to_thread(allow, "boss", "page.live", False)
            await asyncio.sleep(0.4)  # the stream's own re-check, without a new beat from the admin
            seen = len(admin.of("activity"))
            await send(asha, "asha-tab-1", page="/feed", action="search")
            await admin.until(lambda: any(a.get("page") == "/feed" or "people" in a for a in admin.of("activity")[seen - 1:]))
            await asyncio.sleep(0.2)
            assert not admin.ended and "search" not in json.dumps(admin.of("activity")[1:])
            await asyncio.to_thread(allow, "boss", "page.live", True)
            await asyncio.sleep(0.4)
            await send(boss, "boss-tab-1", watch=True)
            await admin.until(lambda: "search" in json.dumps(admin.of("activity")))  # the whole state again
            await send(boss, "boss-tab-1", watch=False)
            await asyncio.sleep(0.2)
            seen = len(admin.of("activity"))
            await send(asha, "asha-tab-1", page="/inbox")
            await asyncio.sleep(0.2)
            assert len(admin.of("activity")) == seen
    asyncio.run(run())


def test_who_may_beat(login, anon):
    asha, reporter = login("asha", "assignment_desk"), login("rep1", "reporter")
    beat(anon, "anon-tab-1", status=401)
    beat(reporter, "rep-tab-1", status=403)
    csrf = asha.headers.pop("X-CSRF")
    beat(asha, "asha-tab-1", status=403)
    asha.headers["X-CSRF"] = "wrong"
    beat(asha, "asha-tab-1", status=403)
    asha.headers["X-CSRF"] = csrf
    beat(asha, "asha-tab-1")


def test_page_live_alone_opens_no_story_data(login):
    from fastapi import HTTPException

    from app.api import events
    from app.security import ANY_DESK_PAGE
    assert "page.live" not in ANY_DESK_PAGE and len(ANY_DESK_PAGE) == 6
    asha, boss = login("asha", "assignment_desk"), login("boss", "admin")
    assert "/live" in boss.get("/me").json()["pages"] and "/live" not in asha.get("/me").json()["pages"]
    for page in ("page.dashboard", "page.inbox", "page.reporters"):
        allow("asha", page, False)
    allow("asha", "page.live", True)
    assert asha.get("/me").json()["pages"] == ["/live"]
    for path in ("/desk/items", "/desk/districts", "/desk/fetch-runs"):
        assert asha.get(path).status_code == 403, path
    beat(asha, "asha-tab-1", status=403)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(events.stream(Stream(asha, "desk", None), app="desk", recent=0))
    assert refused.value.status_code == 403


@pytest.mark.parametrize("bad", [
    {"client_id": "short"}, {"client_id": "x" * 65}, {"client_id": "has space 1"}, {"slug": "typed text"},
    {"chat_key": "x" * 201}, {"item_id": "7"}, {"mode": "edit"}, {"action": "typed"}, {"cursor": PATH * 21},
    {"cursor": [{"t": 5001, "x": 0, "y": 0}]}, {"cursor": [{"t": 0, "x": 1.1, "y": 0}]},
    {"anchor": {"id": "typed text", "x": 0, "y": 0}}, {"anchor": {**ANCHOR, "x": 1.1}}, {"anchor": {**ANCHOR, "text": "a"}},
    {"cursor": [{"t": 0, "x": 0, "y": 0, "text": "a"}]}, {"screen": {**SCREEN, "regions": SCREEN["regions"] * 9}},
    {"screen": {**SCREEN, "title": "a"}}, {"screen": {**SCREEN, "regions": [{**SCREEN["regions"][0], "name": "Hello 1"}]}},
])
def test_what_is_refused(login, bad):
    from app import live
    asha = login("asha", "assignment_desk")
    assert asha.post("/live/here", json={"client_id": "asha-tab-1", **bad}).status_code == 422
    assert live.board.tabs == {}


def test_an_unknown_page_is_left_out(login):
    from app import live
    beat(login("asha", "assignment_desk"), "asha-tab-1", page="/some/where?q=typed")
    assert live.board.tabs["asha-tab-1"].row["page"] is None


def test_limits(login, monkeypatch):
    from app import live
    asha, mina = login("asha", "assignment_desk"), login("mina", "assignment_desk")
    clock = [1000.0]
    monkeypatch.setattr(live.time, "monotonic", lambda: clock[0])
    for _ in range(10):
        beat(asha, "asha-tab-00")
    beat(asha, "asha-tab-00", status=429)
    beat(mina, "mina-tab-00")  # per session
    clock[0] += 1.01
    for n in range(1, 20):
        clock[0] += 0.2
        beat(asha, f"asha-tab-{n:02}")
    beat(asha, "asha-tab-20", status=429)
    beat(asha, "asha-tab-19")  # one she has goes on
    monkeypatch.setattr(live, "TABS_MAX", 21)
    beat(mina, "mina-tab-01", status=429)
    beat(mina, "mina-tab-00")


def test_switched_off(login, anon, monkeypatch):
    from app.config import get_settings
    asha, boss = login("asha", "assignment_desk"), login("boss", "admin")
    monkeypatch.setattr(get_settings(), "live_people", False)
    beat(asha, "asha-tab-1", status=404)
    beat(anon, "anon-tab-1", status=404)
    assert "/live" not in boss.get("/me").json()["pages"]

    async def run():
        s = Stream(boss, "desk", 0)
        task = asyncio.create_task(s.read())
        await asyncio.sleep(0.2)
        await asyncio.to_thread(story_event)
        await s.until(lambda: s.of("item.changed"))
        assert [name for name, _, _ in s.got] == ["item.changed"]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())


def test_the_replay_after_a_break_is_as_before(login):
    asha, boss = login("asha", "assignment_desk"), login("boss", "admin")
    first, second = story_event(n=1), story_event(n=2)

    async def run():
        async with listening(boss, last_event_id=first) as s:
            await send(asha, "asha-tab-1")
            await s.until(lambda: s.names() == ["Asha"])
            third = await asyncio.to_thread(lambda: story_event(n=3))
            await s.until(lambda: len(s.of("item.changed")) == 2)
            assert [(data["n"], i) for name, data, i in s.got if name == "item.changed"] == [(2, str(second)), (3, str(third))]
            assert all(i is None for name, _, i in s.got if name == "presence")
    asyncio.run(run())
    from sqlalchemy import func, select

    from app.db import session_scope
    from app.models import Event
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Event)) == 3  # presence is never written there


def test_a_failure_in_live_people_leaves_the_stories_alone(login, monkeypatch, caplog):
    from app import live
    asha, boss = login("asha", "assignment_desk"), login("boss", "admin")

    async def run():
        async with listening(boss) as s:
            def broken(self):
                raise RuntimeError("boom")
            monkeypatch.setattr(live.Listener, "frames", broken)
            await send(asha, "asha-tab-1")
            await s.until(lambda: not live.board.listeners)
            await asyncio.to_thread(story_event)
            await s.until(lambda: s.of("item.changed"))
            assert not s.ended
    with caplog.at_level(logging.ERROR):
        asyncio.run(run())
    assert sum("left out of one stream" in r.message for r in caplog.records) == 1  # once, not at every turn


def test_wake_ups_take_no_room_from_the_stories():
    from app import live
    from app.api import events

    async def run():
        hub = events.Hub()
        hub.last_id = 0
        queue = hub.subscribe()
        hub.task.cancel()
        listener = live.Listener(live.Board(), queue, "u", True)
        for _ in range(50):
            listener.wake()
        assert queue.qsize() == 1
        for n in range(1000):
            assert not queue.full()
            queue.put_nowait({"id": n})
            listener.wake()
        assert queue.qsize() == 1001
    asyncio.run(run())


@pytest.mark.parametrize("raw", ['"cursor": [{"t": 0, "x": NaN, "y": 0}]', '"chat_key": "\\ud800"'])
def test_what_json_cannot_carry_on_is_never_stored(login, raw):
    from app import live
    asha = login("asha", "assignment_desk")
    asha._transport.raise_server_exceptions = False
    r = asha.post("/live/here", content='{"client_id": "asha-tab-1", %s}' % raw, headers={"Content-Type": "application/json"})
    assert r.status_code in (422, 500)  # 500: FastAPI's 422 repeats the value and cannot write it, on every endpoint
    assert live.board.tabs == {}


def test_the_owner_console_can_switch_page_live(owner, login):
    asha = login("asha", "assignment_desk")
    body = owner.get("/owner/people").json()
    row = next(p for p in body["catalogue"] if p["key"] == "page.live")
    assert row["label"] == "Live" and row["group"] == "pages" and "reporter" not in row["appliesTo"]
    user_id = next(u["id"] for u in body["users"] if u["username"] == "asha")
    r = owner.put(f"/owner/people/{user_id}/overrides", json={"overrides": [{"permission": "page.live", "allowed": True}]})
    assert r.status_code == 200, r.text
    assert "/live" in asha.get("/me").json()["pages"]
    beat(asha, "asha-tab-1", watch=True)
