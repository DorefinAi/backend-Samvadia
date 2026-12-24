"""New story before it is sent: a picked folder's files and previews, the camera drive's list, and how often a waiting story's
footage is looked for (owner, 24 Dec 2026)."""
from datetime import datetime, timedelta, timezone

import pytest

from tests.integration.test_camera_ingest import _story, drive  # noqa: F401
from tests.integration.test_desk_decisions import desk  # noqa: F401
from tests.integration.test_footage_search_api import _client

FOLDER = "/Jaipur/241226/241226_JPR_RALLY_AV_RAM"


class Ftp:
    def __init__(self):
        self.scans = 0

    def scan(self, path):
        from app.services.ftp import Entry
        self.scans += 1
        at = datetime(2026, 12, 24, 6, 0, tzinfo=timezone.utc)
        return {FOLDER: [Entry("a.mp4", False, 10, at), Entry("a.mp4.ewc2", False, 3, at), Entry("Thumbs.db", False, 3, at),
                         Entry("BYTES", True)],
                FOLDER + "/BYTES": [Entry("b.jpg", False, 5, at), Entry("b.mp4.EWC2", False, 5, at)],
                "/Jaipur/241226": [Entry("241226_JPR_RALLY_AV_RAM", True)]}.get(path, [])

    def close(self):
        pass


@pytest.fixture
def share(monkeypatch):
    from app.api import desk as api
    from app.services import footage
    remote = Ftp()
    footage._cache.clear()
    monkeypatch.setattr(api, "_connect", lambda: remote)
    yield remote
    footage._cache.clear()


def _pick(client, path=FOLDER):
    return client.post("/desk/footage/files", json={"path": path})


def test_a_picked_folder_shows_its_files_and_queues_previews_once(desk, share):  # noqa: F811
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import FootagePreview, Item, Job
    r = _pick(desk)
    assert r.status_code == 200, r.text
    got = r.json()["footage"]
    assert [f["name"] for f in got["files"]] == ["BYTES/b.jpg", "a.mp4"]  # not the editing software's files
    assert {f["preview_state"] for f in got["files"]} == {"pending"} and got["previews"]["total"] == 2
    scans = share.scans
    assert _pick(desk).status_code == 200 and share.scans == scans  # asked again: from the cached listing
    with session_scope() as db:
        jobs = db.scalars(select(Job).where(Job.type == "footage_previews")).all()
        assert len(jobs) == 1 and jobs[0].payload["path"] == FOLDER and jobs[0].queue == "previews"
        assert db.scalar(select(Item.id)) is None  # nothing saved on any story
        for row in db.scalars(select(FootagePreview)):
            row.state, row.thumb_key = "done", None


def test_the_job_of_a_picked_folder_makes_or_fails_its_files(desk, share, monkeypatch):  # noqa: F811
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import FootagePreview, Job
    from app.services import footage_previews
    from app.tasks import footage_previews_failed, make_footage_previews
    _pick(desk)
    made = []

    def make(row, f, remote, workdir):
        made.append(f.path)
        row.state = "done"
    monkeypatch.setattr(footage_previews, "_make_one", make)
    with SessionLocal() as db:
        payload = db.scalar(select(Job.payload).where(Job.type == "footage_previews"))
        make_footage_previews(db, payload)
        assert sorted(made) == [FOLDER + "/BYTES/b.jpg", FOLDER + "/a.mp4"]
        for row in db.scalars(select(FootagePreview)):
            row.state = "pending"
        db.commit()
        footage_previews_failed(db, payload, "x")
        db.commit()
        assert set(db.scalars(select(FootagePreview.state))) == {"failed"}


def test_asked_again_while_the_job_runs_and_too_many_folders_queue_nothing_more(desk, share, monkeypatch):  # noqa: F811
    from sqlalchemy import func, select

    from app.db import session_scope
    from app.models import FootagePreview, Job
    from app.services import footage_previews

    def jobs():
        with session_scope() as db:
            return db.scalar(select(func.count()).select_from(Job))
    _pick(desk)
    with session_scope() as db:  # one of the two files is made: the next look must not add a job
        db.scalars(select(FootagePreview)).first().state = "done"
    _pick(desk)
    assert jobs() == 1
    with session_scope() as db:
        db.scalars(select(FootagePreview).where(FootagePreview.state == "pending")).one().state = "failed"
        db.scalar(select(Job)).status = "done"
    _pick(desk)
    assert jobs() == 1
    assert desk.post("/desk/footage/files", json={"path": FOLDER, "refresh": True}).status_code == 200
    assert jobs() == 2  # picked again: the failed one is tried again
    monkeypatch.setattr(footage_previews, "PICKED_AT_ONCE", 1)
    with session_scope() as db:
        db.get(FootagePreview, next(k for k, n in db.execute(select(FootagePreview.key, FootagePreview.path)) if n.endswith("a.mp4"))).state = "pending"
    r = _pick(desk, FOLDER + "/a.mp4")
    assert jobs() == 2
    # pending all the same, so the form asks again; with room, that queues it
    row = r.json()["footage"]["files"]
    assert [f["preview_state"] for f in row] == ["pending"]
    monkeypatch.setattr(footage_previews, "PICKED_AT_ONCE", 2)
    _pick(desk, FOLDER + "/a.mp4")
    assert jobs() == 3


def test_a_folder_that_cannot_be_read_waits_its_turn(clean, monkeypatch):
    from app import tasks
    from app.db import SessionLocal, session_scope
    from app.models import Item
    iid = _story("x", at=datetime.now(timezone.utc), footage_status="waiting", kind="story")
    with session_scope() as db:
        db.get(Item, iid).footage_wait_until = datetime.now(timezone.utc) + timedelta(hours=4)
    monkeypatch.setattr(tasks.ftp, "connect", lambda *a: Ftp())
    monkeypatch.setattr(tasks.footage, "compute", lambda *a: 1 / 0)
    with SessionLocal() as db:
        tasks.footage_scan(db, {})
        assert db.get(Item, iid).footage_checked_at is not None
        assert tasks.footage.due_ids(db, datetime.now(timezone.utc)) == []


@pytest.mark.parametrize("path", ["/", "/Jaipur", "/Secret/x", "/Jaipur/../Secret/x", "/Jaipur/241226/not-there"])
def test_only_a_real_folder_inside_a_district(desk, share, path):  # noqa: F811
    assert _pick(desk, path).status_code == 422


def test_only_the_desk_may_look(make_user, share):
    reader = _client(make_user, "chief1", "chief_editor")
    assert _pick(reader).status_code == 403
    assert reader.get("/desk/camera/videos").status_code == 403
    assert reader.get("/media/footage/" + "a" * 20 + "/thumb").status_code == 403


def test_a_still_is_served_by_its_key(desk, share, monkeypatch, tmp_path):  # noqa: F811
    from app.api import media
    from app.db import session_scope
    from app.models import FootagePreview
    f = next(f for f in _pick(desk).json()["footage"]["files"] if f["name"] == "a.mp4")
    base = f"/media/footage/{f['key']}"
    assert desk.get(base + "/thumb").status_code == 404 and desk.get("/media/footage/nonsense/thumb").status_code == 404
    with session_scope() as db:
        row = db.get(FootagePreview, f["key"])
        row.state, row.thumb_key, row.preview_key = "done", "t.jpg", "p.mp4"
        row.preview_expires_at = datetime.now(timezone.utc) + timedelta(days=1)
    from fastapi.responses import Response
    monkeypatch.setattr(media, "_serve", lambda key, *a: Response(key))
    f = next(f for f in _pick(desk).json()["footage"]["files"] if f["name"] == "a.mp4")
    assert (f["thumb_url"], f["preview_url"]) == (base + "/thumb", base + "/preview")
    assert desk.get(f["thumb_url"]).text == "t.jpg" and desk.get(f["preview_url"]).text == "p.mp4"


def test_the_camera_list_needs_no_story(desk, drive):  # noqa: F811
    drive("RALLY_RAM.MXF")
    drive("OTHER.MXF")
    got = desk.get("/desk/camera/videos", params={"day": "2026-12-22"}).json()
    assert got["total"] == 2 and got["day"] == "2026-12-22" and {v["match"] for v in got["results"]} == {None}
    iid = _story("x", slug="221226_JPR_X_AV_RAM")
    path = next(v["path"] for v in got["results"] if v["name"] == "RALLY_RAM.MXF")
    assert desk.post(f"/desk/items/{iid}/camera", json={"path": path}).status_code == 200
    got = desk.get("/desk/camera/videos", params={"day": "2026-12-22", "q": "rally"}).json()["results"]
    assert [v["used_by"] for v in got] == [["221226_JPR_X_AV_RAM"]]
    assert desk.get("/desk/camera/videos", params={"day": "2026-12-22", "unused": "true"}).json()["total"] == 1


def test_looked_for_every_3_minutes_then_every_15(clean):
    from app.db import SessionLocal, session_scope
    from app.models import Item
    from app.services import footage
    at = datetime.now(timezone.utc)

    def ago(m):
        return at - timedelta(minutes=m)

    def story(name, received, checked, until=None, newest=None):
        iid = _story(name, at=received, key=name, footage_status="waiting", kind="story")
        with session_scope() as db:
            item = db.get(Item, iid)
            item.footage_checked_at, item.last_message_at = checked, newest or received
            item.footage_wait_until = until or received + footage.wait_hours()
        return iid
    due = {story("new, 3 min", ago(8), ago(3)), story("old, 15 min", ago(60), ago(15)), story("never", ago(1), None),
           story("newer message", ago(60), ago(3), newest=ago(5)),
           story("looked for again", ago(600), ago(3), until=ago(5) + footage.wait_hours())}
    story("new, 1 min", ago(8), ago(1))
    story("old, 5 min", ago(60), ago(5))
    with SessionLocal() as db:
        assert {str(i) for i in footage.due_ids(db, at)} == due
