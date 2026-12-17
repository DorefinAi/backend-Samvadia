"""Thumbnails and 480p previews of a story's FTP footage: queued where footage is written, made by the
footage_previews job through a fake read-only FTP, served by GET /items/{id}/footage/{key}/thumb|preview, purged when
they expire. Real API, migrations and Postgres; STORAGE_BACKEND=local in a temp folder; the FTP is a fake that fails
the test on any write."""
import ftplib
import posixpath
import shutil
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from tests.integration.conftest import PASSWORD

NOW = datetime.now(timezone.utc)
FOLDER = "/Jaipur/301126/301126_JPR_RALLY_AV_RAM"
MODIFIED = datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc)
HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


# --- a read-only fake FTP -------------------------------------------------------------------------------------

class FakeFtp:
    """Folders and files from a dict; scan and retrieve only. Any write fails the test."""

    def __init__(self, files: dict[str, Path], sizes: dict[str, int] | None = None):
        self.files, self.sizes, self.calls = files, sizes or {}, []
        self.fail: dict[str, BaseException] = {}  # path -> what RETR raises

    def scan(self, path):
        from app.services.ftp import Entry, clean_path

        self.calls.append(("scan", path))
        path = clean_path(path) or "/"
        out = {}
        for full, local in self.files.items():
            parent, name = posixpath.split(full)
            if parent == path:
                out[name] = Entry(name, False, self.sizes.get(full, local.stat().st_size), MODIFIED)
            elif parent.startswith(path.rstrip("/") + "/"):
                sub = parent[len(path.rstrip("/")) + 1:].split("/")[0]
                out.setdefault(sub, Entry(sub, True))
        return list(out.values())

    def retrieve(self, path, local_path, max_bytes=None, timeout=None):
        from app.services import ftp

        self.calls.append(("retrieve", path))
        if path in self.fail:
            raise self.fail[path]
        with open(self.files[path], "rb") as src, open(local_path, "wb") as f:
            write = ftp._limited_writer(f, max_bytes, timeout)
            while chunk := src.read(65536):
                write(chunk)
            return f.tell()

    def _write(self, *args, **kwargs):
        self.calls.append(("WRITE", args))
        pytest.fail(f"the newsroom FTP was written to: {args}")

    makedirs = put = rename = delete = _write

    def close(self):
        self.calls.append(("close",))


@pytest.fixture
def local_storage(tmp_path, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "storage_backend", "local")
    monkeypatch.setattr(get_settings(), "local_storage_dir", str(tmp_path / "storage"))
    # these tests keep previews in Storage, so the fake FTP stays read-only; test_footage_previews_ftp.py covers
    # FOOTAGE_PREVIEW_STORE=ftp (the default)
    monkeypatch.setattr(get_settings(), "footage_preview_store", "storage")
    return tmp_path / "storage"


@pytest.fixture
def media_files(tmp_path):
    """Two photos, a document, and (with ffmpeg) a 2 s 640x360 video with sound."""
    out = {}
    for name, size in (("photo1.jpg", (2400, 1200)), ("photo2.jpg", (800, 1200))):
        Image.new("RGB", size, (30, 60, 200)).save(tmp_path / name, "JPEG")
        out[name] = tmp_path / name
    (tmp_path / "script.docx").write_bytes(b"PK not really a docx")
    out["script.docx"] = tmp_path / "script.docx"
    if HAS_FFMPEG:
        clip = tmp_path / "rally.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                        "-f", "lavfi", "-i", "testsrc=size=640x360:rate=25:duration=2",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(clip)],
                       check=True, timeout=60)
        out["rally.mp4"] = clip
    return out


@pytest.fixture
def fake_ftp(monkeypatch, media_files):
    from app.api import desk
    from app.services import ftp

    remote = FakeFtp({posixpath.join(FOLDER, n): p for n, p in media_files.items()})
    monkeypatch.setattr(ftp, "connect", lambda: remote)
    monkeypatch.setattr(desk, "_connect", lambda: remote)
    return remote


def _login(make_user, username, role):
    from fastapi.testclient import TestClient

    from app.main import app

    make_user(username, role)
    client = TestClient(app)
    r = client.post("/auth/login", json={"username": username, "password": PASSWORD})
    assert r.status_code == 200, r.text
    client.headers["X-CSRF"] = r.json()["csrf_token"]
    return client


@pytest.fixture
def desk(make_user):
    return _login(make_user, "desk1", "assignment_desk")


def _file_entries(remote: FakeFtp, folder=FOLDER) -> list[dict]:
    from app.services import footage

    return footage.files_at(footage.Lister(remote, ttl=0), folder).files


def _story(remote: FakeFtp | None = None, status="manual", folder=FOLDER, files=None) -> str:
    """A story with its footage already set (no job queued yet)."""
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item

    files = files if files is not None else _file_entries(remote, folder)
    with session_scope() as db:
        item = Item(org_id=get_settings().org_id, source="outlook", headline="h", body="b", intake_state="on_ftp",
                    review_state="pending", received_at=NOW, last_message_at=NOW, kind="story",
                    district_code="JPR", footage_status=status, footage_path=folder, footage_files=files,
                    footage_bytes=sum(f["size"] or 0 for f in files), footage_checked_at=NOW)
        db.add(item)
        db.flush()
        return str(item.id)


def _queue(item_id, refresh=False) -> int:
    from app.db import session_scope
    from app.models import Item
    from app.services import footage_previews

    with session_scope() as db:
        return footage_previews.queue(db, db.get(Item, uuid.UUID(item_id)), refresh=refresh)


def _jobs(item_id=None) -> list:
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Job

    with session_scope() as db:
        rows = db.scalars(select(Job).where(Job.type == "footage_previews").order_by(Job.id)).all()
        return [(j.queue, j.status, j.payload["item_id"]) for j in rows
                if item_id is None or j.payload["item_id"] == item_id]


def _run_jobs():
    """Run every pending footage_previews job, as the worker would (previews queue only)."""
    from app.jobs import run_one

    while run_one(["previews"]):
        pass


def _rows() -> dict:
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import FootagePreview

    with session_scope() as db:
        rows = db.scalars(select(FootagePreview)).all()
        for r in rows:
            db.expunge(r)
        return {posixpath.basename(r.path): r for r in rows}


def _events(type_="footage.preview") -> list[dict]:
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Event

    with session_scope() as db:
        return [e.payload for e in db.scalars(select(Event).where(Event.type == type_).order_by(Event.id))]


def _set(key, **values):
    from app.db import session_scope
    from app.models import FootagePreview

    with session_scope() as db:
        row = db.get(FootagePreview, key)
        for k, v in values.items():
            setattr(row, k, v)


# --- the job ---------------------------------------------------------------------------------------------------

@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_job_makes_thumbs_and_previews_through_a_read_only_ftp(local_storage, fake_ftp, desk, monkeypatch, tmp_path):
    from app.services import footage_previews

    work = tmp_path / "job-temp"
    monkeypatch.setattr(footage_previews.tempfile, "mkdtemp", lambda prefix="": (work.mkdir() or str(work)))
    item_id = _story(fake_ftp)
    assert _queue(item_id) == 3  # two photos and the video; the document gets nothing
    assert _jobs() == [("previews", "pending", item_id)]
    _run_jobs()
    assert _jobs() == [("previews", "done", item_id)]

    rows = _rows()
    assert set(rows) == {"photo1.jpg", "photo2.jpg", "rally.mp4"}
    assert all(r.state == "done" and r.error is None for r in rows.values())
    photo, clip = rows["photo1.jpg"], rows["rally.mp4"]
    assert (photo.width, photo.height, photo.kind) == (2400, 1200, "image")
    assert photo.thumb_key == f"previews/footage/{photo.key}/thumb.jpg"
    assert photo.preview_key == f"previews/footage/{photo.key}/preview.jpg"
    assert (clip.width, clip.height, clip.kind) == (640, 360, "video") and 1.8 <= clip.duration_seconds <= 2.3
    assert clip.preview_key == f"previews/footage/{clip.key}/preview.mp4"
    assert clip.preview_expires_at > NOW + timedelta(days=6)
    assert (local_storage / "previews" / "footage" / clip.key / "preview.mp4").is_file()

    # read only: listings and RETR, never a write; each file read once; the temp copies are gone
    assert {c[0] for c in fake_ftp.calls} <= {"scan", "retrieve", "close"}
    assert sorted(c[1] for c in fake_ftp.calls if c[0] == "retrieve") == sorted(
        posixpath.join(FOLDER, n) for n in ("photo1.jpg", "photo2.jpg", "rally.mp4"))
    assert not work.exists()
    # one event per file, so the desk can refresh as they come
    assert _events() == [{"item_id": item_id, "done": n, "total": 3, "expired": 0} for n in (1, 2, 3)]

    # the desk's item carries the preview fields
    footage = desk.get(f"/desk/items/{item_id}").json()["item"]["footage"]
    assert footage["previews"] == {"done": 3, "total": 3, "expired": 0}
    by_name = {f["name"]: f for f in footage["files"]}
    v = by_name["rally.mp4"]
    assert v["key"] == clip.key and v["kind"] == "video" and (v["width"], v["height"]) == (640, 360)
    assert v["thumb_url"] == f"/items/{item_id}/footage/{clip.key}/thumb"
    assert v["preview_url"] == f"/items/{item_id}/footage/{clip.key}/preview"
    assert v["preview_state"] == "done"
    doc = by_name["script.docx"]
    assert doc["kind"] == "other" and doc["thumb_url"] is None and doc["preview_url"] is None
    assert doc["preview_state"] is None and doc["key"]

    # served: thumb, the clip with Range for seeking
    r = desk.get(v["thumb_url"])
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"] == "private, max-age=86400"
    assert Image.open(BytesIO(r.content)).size == (320, 180)
    full = desk.get(v["preview_url"])
    assert full.status_code == 200 and full.headers["content-type"] == "video/mp4"
    assert full.headers["cache-control"] == "private, max-age=3600"
    part = desk.get(v["preview_url"], headers={"Range": "bytes=100-199"})
    assert part.status_code == 206 and part.content == full.content[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(full.content)}"
    p = desk.get(by_name["photo1.jpg"]["preview_url"])
    assert p.status_code == 200 and Image.open(BytesIO(p.content)).size == (1600, 800)


def test_two_items_on_one_folder_share_the_work(local_storage, fake_ftp):
    first, second = _story(fake_ftp), _story(fake_ftp)
    _queue(first)
    _run_jobs()
    made = {c[1] for c in fake_ftp.calls if c[0] == "retrieve"}
    assert _queue(second) == 0 and _jobs(second) == []  # the same files: nothing to do, nothing queued
    assert {c[1] for c in fake_ftp.calls if c[0] == "retrieve"} == made


def test_unchanged_list_is_not_requeued_but_a_changed_file_is(local_storage, fake_ftp, media_files):
    item_id = _story(fake_ftp)
    _queue(item_id)
    _run_jobs()
    jobs = len(_jobs())
    assert _queue(item_id) == 0 and _queue(item_id, refresh=True) == 0 and len(_jobs()) == jobs

    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:  # photo2 was uploaded again (new size): a new key, made again; the rest are kept
        item = db.get(Item, uuid.UUID(item_id))
        files = [dict(f) for f in item.footage_files]
        next(f for f in files if f["name"] == "photo2.jpg")["size"] += 1
        item.footage_files = files
    assert _queue(item_id) == 1 and len(_jobs()) == jobs + 1


def test_the_limits(local_storage, fake_ftp, desk, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "footage_preview_max_files", 1)
    item_id = _story(fake_ftp)
    assert _queue(item_id) == 1
    _run_jobs()
    footage = desk.get(f"/desk/items/{item_id}").json()["item"]["footage"]
    assert footage["previews"] == {"done": 1, "total": 1, "expired": 0}
    states = {f["name"]: f["preview_state"] for f in footage["files"]}
    assert states["photo1.jpg"] == "done" and states["photo2.jpg"] is None


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_big_videos_get_a_thumb_only_or_are_skipped(local_storage, fake_ftp, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "preview_video_max_mb", 0)  # over it: thumbnail only
    item_id = _story(fake_ftp)
    _queue(item_id)
    _run_jobs()
    clip = _rows()["rally.mp4"]
    assert clip.state == "done" and clip.thumb_key and clip.preview_key is None and clip.width == 640

    monkeypatch.setattr(get_settings(), "footage_download_max_mb", 0)  # over it: not even downloaded
    fake_ftp.sizes[posixpath.join(FOLDER, "rally.mp4")] = 5_000_000  # a different file now: a new key
    fake_ftp.calls.clear()
    other = _story(fake_ftp)
    _queue(other)
    _run_jobs()
    skipped = [r for r in _rows().values() if r.path.endswith("rally.mp4") and r.size == 5_000_000][0]
    assert skipped.state == "skipped" and "FOOTAGE_DOWNLOAD_MAX_MB" in skipped.error and skipped.thumb_key is None
    assert ("retrieve", posixpath.join(FOLDER, "rally.mp4")) not in fake_ftp.calls


def test_a_file_bigger_than_listed_stops_mid_download(local_storage, fake_ftp, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "footage_download_max_mb", 0)
    item_id = _story(fake_ftp, files=[{"name": "photo1.jpg", "size": 0, "modified": None}])  # size unknown
    _queue(item_id)
    _run_jobs()
    assert _rows()["photo1.jpg"].state == "skipped"


def test_a_broken_file_fails_alone_and_is_retried_only_on_the_desks_recheck(local_storage, fake_ftp,
                                                                            media_files, caplog):
    media_files["photo2.jpg"].write_bytes(b"not a jpeg at all")
    item_id = _story(fake_ftp)
    _queue(item_id)
    _run_jobs()
    rows = _rows()
    assert rows["photo2.jpg"].state == "failed" and "image" in rows["photo2.jpg"].error
    assert rows["photo1.jpg"].state == "done"
    assert "footage preview of" in caplog.text

    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        assert db.get(Item, uuid.UUID(item_id)).footage_status == "manual"  # footage status untouched

    assert _queue(item_id) == 0  # the scan's own trigger never retries a failure
    assert _queue(item_id, refresh=True) == 0  # nor the desk, within RETRY_AFTER
    _set(rows["photo2.jpg"].key, made_at=NOW - timedelta(hours=1))
    assert _queue(item_id, refresh=True) == 1


def _job_row(item_id):
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Job

    with session_scope() as db:
        job = db.scalars(select(Job).where(Job.type == "footage_previews").order_by(Job.id.desc())).first()
        assert job.payload["item_id"] == item_id
        db.expunge(job)
        return job


def _due_now(job_id):
    from app.db import session_scope
    from app.models import Job

    with session_scope() as db:
        db.get(Job, job_id).run_after = NOW - timedelta(seconds=1)


def test_ftp_down_retries_without_using_attempts_then_gives_up(local_storage, fake_ftp, monkeypatch):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Job
    from app.services import ftp

    item_id = _story(fake_ftp)
    _queue(item_id)

    def refused():
        raise ConnectionRefusedError("down")
    monkeypatch.setattr(ftp, "connect", refused)
    _run_jobs()
    job = _job_row(item_id)
    assert job.status == "pending" and job.attempts == 0 and "FTP unavailable" in job.last_error
    assert job.run_after > NOW + timedelta(seconds=200)  # every 5 minutes
    assert {r.state for r in _rows().values()} == {"pending"}

    for _ in range(6):  # down for a while: still no attempt used
        _due_now(job.id)
        _run_jobs()
    assert _job_row(item_id).attempts == 0

    with session_scope() as db:  # down longer than FOOTAGE_PREVIEW_RETRY_HOURS: give up, files failed
        db.get(Job, job.id).created_at = NOW - timedelta(hours=get_settings().footage_preview_retry_hours, minutes=1)
    _due_now(job.id)
    _run_jobs()
    assert _job_row(item_id).status == "failed"
    rows = _rows()
    assert {r.state for r in rows.values()} == {"failed"}
    assert all("FTP unavailable" in r.error for r in rows.values())
    assert _events()[-1]["done"] == _events()[-1]["total"]  # the desk's spinner stops


@pytest.mark.parametrize("error", [
    ConnectionResetError("reset by peer"), EOFError(), TimeoutError("timed out"),
    ftplib.error_temp("421 Too many connections"), OSError("network is unreachable"),
], ids=["reset", "eof", "timeout", "error_temp", "oserror"])
def test_a_dropped_transfer_leaves_the_file_pending(local_storage, fake_ftp, error):
    item_id = _story(fake_ftp, files=[{"name": "photo1.jpg", "size": 10, "modified": None}])
    fake_ftp.fail[posixpath.join(FOLDER, "photo1.jpg")] = error
    _queue(item_id)
    _run_jobs()
    assert _rows()["photo1.jpg"].state == "pending"
    job = _job_row(item_id)
    assert job.status == "pending" and job.attempts == 0 and "interrupted" in job.last_error

    del fake_ftp.fail[posixpath.join(FOLDER, "photo1.jpg")]  # the line is back
    _due_now(job.id)
    _run_jobs()
    assert _rows()["photo1.jpg"].state == "done"


def test_a_dropped_sftp_transfer_leaves_the_file_pending(local_storage, fake_ftp):
    paramiko = pytest.importorskip("paramiko")
    item_id = _story(fake_ftp, files=[{"name": "photo1.jpg", "size": 10, "modified": None}])
    fake_ftp.fail[posixpath.join(FOLDER, "photo1.jpg")] = paramiko.SSHException("channel closed")
    _queue(item_id)
    _run_jobs()
    assert _rows()["photo1.jpg"].state == "pending" and _job_row(item_id).attempts == 0


def test_a_refused_file_fails_alone(local_storage, fake_ftp):
    item_id = _story(fake_ftp)
    fake_ftp.fail[posixpath.join(FOLDER, "photo2.jpg")] = ftplib.error_perm("550 No such file")
    _queue(item_id)
    _run_jobs()
    rows = _rows()
    assert rows["photo2.jpg"].state == "failed" and rows["photo2.jpg"].error.startswith("download: ")
    assert "550" in rows["photo2.jpg"].error and rows["photo1.jpg"].state == "done"
    assert _job_row(item_id).status == "done"


def test_a_download_over_its_time_fails(local_storage, fake_ftp):
    from app.services import ftp

    item_id = _story(fake_ftp, files=[{"name": "photo1.jpg", "size": 10, "modified": None}])
    fake_ftp.fail[posixpath.join(FOLDER, "photo1.jpg")] = ftp.DownloadTimeout("took longer than 900 s")
    _queue(item_id)
    _run_jobs()
    row = _rows()["photo1.jpg"]
    assert row.state == "failed" and row.error == "download: DownloadTimeout: took longer than 900 s"


def test_a_storage_failure_is_named(local_storage, fake_ftp, monkeypatch):
    from app.services import storage

    def refused(*a, **k):
        raise RuntimeError("bucket full")
    monkeypatch.setattr(storage, "upload_file", refused)
    item_id = _story(fake_ftp, files=[{"name": "photo1.jpg", "size": 10, "modified": None}])
    _queue(item_id)
    _run_jobs()
    row = _rows()["photo1.jpg"]
    assert row.state == "failed" and "store: RuntimeError: bucket full" in row.error
    assert "ffmpeg" not in row.error


def test_after_the_last_attempt_pending_files_are_failed(local_storage, fake_ftp, monkeypatch):
    from app.db import session_scope
    from app.models import Job
    from app.services import footage_previews

    def bug(*a, **k):
        raise RuntimeError("a bug")
    monkeypatch.setattr(footage_previews, "_make_one", bug)
    item_id = _story(fake_ftp)
    _queue(item_id)
    job = _job_row(item_id)
    with session_scope() as db:
        db.get(Job, job.id).max_attempts = 1
    _run_jobs()
    assert _job_row(item_id).status == "failed"
    rows = _rows()
    assert {r.state for r in rows.values()} == {"failed"}
    assert all(r.error == "job failed: RuntimeError: a bug" for r in rows.values())


def test_the_job_keeps_its_lock_fresh(local_storage, fake_ftp, monkeypatch):
    """A long file: between steps the job moves jobs.locked_at to now, so reset_stale (30 min) leaves it alone."""
    from sqlalchemy import update

    from app.db import session_scope
    from app.jobs import heartbeat
    from app.models import Job
    from app.services import previews

    heartbeat()  # outside a job: nothing to do, no error
    item_id = _story(fake_ftp, files=[{"name": "photo1.jpg", "size": 10, "modified": None}])
    _queue(item_id)
    long_ago = NOW - timedelta(hours=1)
    real = previews.make

    def slow(*a, **k):  # as if the transcode had run for an hour
        with session_scope() as db:
            db.execute(update(Job).where(Job.type == "footage_previews").values(locked_at=long_ago))
        return real(*a, **k)
    monkeypatch.setattr(previews, "make", slow)
    _run_jobs()
    job = _job_row(item_id)
    assert job.status == "done" and job.locked_at > long_ago + timedelta(minutes=30)


def test_an_undeletable_temp_file_does_not_fail_the_file(local_storage, fake_ftp, monkeypatch):
    from app.services import footage_previews

    def locked(path):
        raise PermissionError("in use")
    monkeypatch.setattr(footage_previews.os, "remove", locked)
    item_id = _story(fake_ftp, files=[{"name": "photo1.jpg", "size": 10, "modified": None}])
    _queue(item_id)
    _run_jobs()
    assert _rows()["photo1.jpg"].state == "done"


def test_an_expired_clip_says_expired(local_storage, fake_ftp, desk):
    item_id = _story(fake_ftp, files=[{"name": "photo1.jpg", "size": 10, "modified": None}])
    _queue(item_id)
    _run_jobs()
    key = _rows()["photo1.jpg"].key
    _set(key, preview_expires_at=NOW - timedelta(minutes=1))
    footage = desk.get(f"/desk/items/{item_id}").json()["item"]["footage"]
    f = footage["files"][0]
    assert f["preview_state"] == "expired" and f["preview_url"] is None and f["thumb_url"]
    assert footage["previews"] == {"done": 1, "total": 1, "expired": 1}


# --- where the job is queued -----------------------------------------------------------------------------------

def test_desk_pick_and_recheck_queue_the_job(local_storage, fake_ftp, desk):
    item_id = _story(fake_ftp, status="not_checked", folder=None, files=[])
    version = desk.get(f"/desk/items/{item_id}").json()["item"]["version"]
    r = desk.put(f"/desk/items/{item_id}/footage", json={"path": FOLDER, "version": version})
    assert r.status_code == 200, r.text
    footage = r.json()["item"]["footage"]
    assert footage["status"] == "manual"
    assert footage["previews"]["done"] == 0 and footage["previews"]["total"] >= 2
    assert {f["preview_state"] for f in footage["files"] if f["kind"] != "other"} == {"pending"}
    assert [j[0] for j in _jobs(item_id)] == ["previews"]
    _run_jobs()

    r = desk.post(f"/desk/items/{item_id}/footage/recheck")  # nothing changed: nothing queued
    assert r.status_code == 200 and len(_jobs(item_id)) == 1
    assert r.json()["item"]["footage"]["previews"]["done"] == r.json()["item"]["footage"]["previews"]["total"]

    key = _rows()["photo1.jpg"].key  # an expired clip is made again when the desk re-checks
    _set(key, preview_expires_at=NOW - timedelta(minutes=1))
    assert desk.post(f"/desk/items/{item_id}/footage/recheck").status_code == 200
    assert len(_jobs(item_id)) == 2 and _rows()["photo1.jpg"].state == "pending"


def test_footage_scan_queues_found_footage_once(local_storage, fake_ftp, monkeypatch):
    from app.db import session_scope
    from app.models import Item
    from app.services import footage
    from app.tasks import footage_scan

    item_id = _story(fake_ftp, status="waiting", folder=None, files=[])
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        item.reporter_slug, item.slug_key, item.footage_checked_at = "301126_JPR_RALLY_AV_RAM", "x" * 14, None
        item.footage_wait_until = NOW + timedelta(hours=2)
    entries = _file_entries(fake_ftp)
    monkeypatch.setattr(footage, "compute", lambda lister, item: footage.Match(FOLDER, "exact", entries, 1))
    monkeypatch.setattr(footage, "eligible", lambda item: True)
    with session_scope() as db:
        footage_scan(db, {})
    assert len(_jobs(item_id)) == 1
    with session_scope() as db:
        db.get(Item, uuid.UUID(item_id)).footage_checked_at = None  # due again; same files
        footage_scan(db, {})
    assert len(_jobs(item_id)) == 1  # not re-queued while that run is pending
    _run_jobs()
    with session_scope() as db:
        db.get(Item, uuid.UUID(item_id)).footage_checked_at = None
    with session_scope() as db:
        footage_scan(db, {})
    assert len(_jobs(item_id)) == 1  # done, unchanged: nothing more


# --- the endpoints ---------------------------------------------------------------------------------------------

def test_endpoints_serve_only_the_items_own_keys(local_storage, fake_ftp, desk):
    item_id = _story(fake_ftp)
    other = _story(fake_ftp, folder="/Jaipur/301126/OTHER", files=[{"name": "x.jpg", "size": 5, "modified": None}])
    _queue(item_id)
    _run_jobs()
    key = _rows()["photo1.jpg"].key
    assert desk.get(f"/items/{item_id}/footage/{key}/thumb").status_code == 200
    assert desk.get(f"/items/{item_id}/footage/{key}/preview").status_code == 200
    assert desk.get(f"/items/{other}/footage/{key}/thumb").status_code == 404  # not that item's file
    assert desk.get(f"/items/{uuid.uuid4()}/footage/{key}/thumb").status_code == 404
    assert desk.get(f"/items/{item_id}/footage/{'0' * 20}/thumb").status_code == 404
    assert desk.get(f"/items/{item_id}/footage/..%2F..%2Fx/thumb").status_code == 404
    assert desk.get(f"/items/not-a-uuid/footage/{key}/thumb").status_code == 422

    _set(key, preview_expires_at=NOW - timedelta(minutes=1))  # expired, not purged yet
    assert desk.get(f"/items/{item_id}/footage/{key}/preview").status_code == 404
    doc_key = next(f["key"] for f in desk.get(f"/desk/items/{item_id}").json()["item"]["footage"]["files"]
                   if f["name"] == "script.docx")
    assert desk.get(f"/items/{item_id}/footage/{doc_key}/thumb").status_code == 404  # never made


def test_endpoints_need_a_desk_session(local_storage, fake_ftp, anon, make_user):
    item_id = _story(fake_ftp)
    _queue(item_id)
    _run_jobs()
    key = _rows()["photo1.jpg"].key
    reporter = _login(make_user, "rep1", "reporter")
    for path in (f"/items/{item_id}/footage/{key}/thumb", f"/items/{item_id}/footage/{key}/preview"):
        assert anon.get(path).status_code == 401
        assert reporter.get(path).status_code == 403


def test_list_rows_leave_previews_out_and_full_pages_batch_them(local_storage, fake_ftp, desk, stack):
    from sqlalchemy import event

    ids = [_story(fake_ftp) for _ in range(3)]
    _queue(ids[0])
    _run_jobs()
    rows = desk.get("/desk/items").json()["items"]
    assert all("previews" not in r["footage"] and "key" not in r["footage"]["files"][0] for r in rows)

    seen = []
    listener = lambda conn, cursor, statement, *a: seen.append(statement)  # noqa: E731
    event.listen(stack.engine, "before_cursor_execute", listener)
    try:
        full = desk.get("/desk/items", params={"full": "true"}).json()["items"]
    finally:
        event.remove(stack.engine, "before_cursor_execute", listener)
    assert len([s for s in seen if "FROM footage_previews" in s]) == 1  # one query for the page
    assert {r["id"] for r in full} == set(ids)
    n = 3 if HAS_FFMPEG else 2
    assert all(r["footage"]["previews"] == {"done": n, "total": n, "expired": 0} for r in full)  # the same folder: all three items share the made files


# --- retention ---------------------------------------------------------------------------------------------------

def test_purge_drops_expired_clips_and_old_thumbs(local_storage, fake_ftp):
    from app.config import get_settings
    from app.db import session_scope
    from app.tasks import purge_previews

    item_id = _story(fake_ftp)
    _queue(item_id)
    _run_jobs()
    rows = _rows()
    one, two = rows["photo1.jpg"], rows["photo2.jpg"]
    _set(one.key, preview_expires_at=NOW - timedelta(hours=1))
    _set(two.key, preview_expires_at=NOW - timedelta(hours=1),
         made_at=NOW - timedelta(days=get_settings().thumb_keep_days, hours=1))
    with session_scope() as db:
        purge_previews(db, {})
    rows = _rows()
    assert rows["photo1.jpg"].preview_key is None and rows["photo1.jpg"].thumb_key  # clip gone, thumb kept
    assert rows["photo1.jpg"].preview_expires_at is not None  # so a re-check knows it expired
    assert rows["photo2.jpg"].thumb_key is None and rows["photo2.jpg"].preview_key is None
    assert not (local_storage / "previews" / "footage" / one.key / "preview.jpg").exists()
    assert (local_storage / "previews" / "footage" / one.key / "thumb.jpg").is_file()
    assert not (local_storage / "previews" / "footage" / two.key / "thumb.jpg").exists()

    _set(two.key, created_at=NOW - timedelta(days=get_settings().thumb_keep_days, hours=1))
    with session_scope() as db:  # a row holding no file, past the keep time, goes
        purge_previews(db, {})
    assert "photo2.jpg" not in _rows()
    assert _queue(item_id, refresh=True) == 2  # expired is gone: the desk's re-check makes both again


def test_the_job_runs_on_its_own_queue():
    from app.jobs import ALL_QUEUES, QUEUE_FOR
    from app.tasks import HANDLERS

    assert QUEUE_FOR["footage_previews"] == "previews" and "previews" in ALL_QUEUES  # local: one worker, every queue
    assert HANDLERS["footage_previews"][1] is not None  # on_failure: pending files are marked failed


def test_render_runs_previews_in_their_own_worker():
    """A worker runs one job at a time: previews get their own process, which schedules nothing."""
    import re

    text = (Path(__file__).resolve().parents[2] / "render.yaml").read_text(encoding="utf-8")
    services = {}  # name -> its block (no YAML library in the project: the file's own layout is enough)
    for block in re.split(r"\n  - type: ", text)[1:]:
        services[re.search(r"\n    name: (\S+)", block).group(1)] = "type: " + block
    worker, previews = services["vartmaan-worker"], services["vartmaan-previews"]
    assert "\n    dockerCommand: python -m app.worker --queues default,media,checks,portal_media\n" in worker
    assert previews.startswith("type: worker") and "\n    runtime: docker\n" in previews
    assert "\n    dockerCommand: python -m app.worker --queues previews --no-schedule\n" in previews
    env = set(re.findall(r"- key: (\w+)", previews))
    assert {"DATABASE_URL", "SUPABASE_URL", "SUPABASE_SERVICE_KEY", "FTP_HOST", "FTP_USER", "FTP_PASSWORD"} <= env
    assert not env & {"MS_CLIENT_SECRET", "WHATSAPP_TOKEN", "FEED_SECRET"}  # it needs none of them


def test_a_no_schedule_worker_schedules_nothing():
    from app.jobs import reset_stale
    from app.worker import schedule

    assert schedule(True) == []  # not even reset_stale: the main worker owns it
    main = schedule(False)
    assert main[0] == (60, reset_stale)
    assert "queue_purge_previews" in [fn.__name__ for _, fn in main]


def test_purge_drops_pending_rows_left_too_long(local_storage, fake_ftp):
    from app.config import get_settings
    from app.db import session_scope
    from app.tasks import purge_previews

    item_id = _story(fake_ftp, files=[{"name": "photo1.jpg", "size": 10, "modified": None},
                                      {"name": "photo2.jpg", "size": 10, "modified": None}])
    _queue(item_id)  # never run
    rows = _rows()
    _set(rows["photo1.jpg"].key, created_at=NOW - timedelta(days=get_settings().thumb_keep_days, hours=1))
    with session_scope() as db:
        purge_previews(db, {})
    assert set(_rows()) == {"photo2.jpg"}  # the fresh pending row stays
