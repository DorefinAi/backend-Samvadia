"""Reporters' portal files from Cloudflare R2 (app/services/media_edge.py): collected onto their story, saved in the
story's folder by the usual upload, and confirmed to the Worker only once they are on the drive. A fake Worker; local
test folders only."""
import json
import logging

import httpx
import pytest

from app.config import get_settings
from app.services import media_edge as M
from tests.integration.test_desk_decisions import desk  # noqa: F401  (fixtures)
from tests.integration.test_duplicates import _reporter
from tests.integration.test_portal_arrival_save import MONTH, TODAY, _close_and_upload, _state, folders  # noqa: F401
from tests.integration.test_portal_cloud import _items, _pull, cloud  # noqa: F401
from tests.integration.test_portal_v2 import _shared

UP1, UP2 = "a" * 32, "b" * 32


class Worker:
    """A stand-in for the media Worker's office calls."""

    def __init__(self):
        self.ready: list[dict] = []
        self.files: dict[str, bytes] = {}
        self.done: list[str] = []
        self.claimed: list[str] = []
        self.rejected: list[str] = []
        self.pages = 0
        self.auth: set[str] = set()
        self.status = 200

    def add(self, upload_id, submission_id, data=b"video-bytes", name="clip.mp4", ctype="video/mp4", size=None):
        self.ready.append({"id": upload_id, "submission_id": submission_id, "filename": name, "content_type": ctype,
                           "size": len(data) if size is None else size, "state": "ready",
                           "completed_at": len(self.ready) + 1})
        self.files[upload_id] = data

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.auth.add(request.headers.get("authorization", ""))
        path = request.url.path
        if self.status != 200:
            return httpx.Response(self.status)
        if path == "/office/ready":
            self.pages += 1
            q = request.url.params
            limit, after = int(q.get("limit", 50)), (int(q.get("after_t", 0)), q.get("after_id", ""))
            left = [u for u in self.ready if not isinstance(u, dict) or (
                u["id"] not in self.done + self.rejected and (u.get("completed_at", 0), str(u["id"])) > after)]
            page = left[:limit]
            nxt = ({"after_t": page[-1].get("completed_at", 0), "after_id": str(page[-1].get("id"))}
                   if len(page) == limit else None)
            return httpx.Response(200, json={"items": page, "next": nxt})
        if path == "/office/claim":
            ids = json.loads(request.content)["ids"]
            self.claimed += ids
            for u in self.ready:
                if isinstance(u, dict) and u["id"] in ids:
                    u["state"] = "claimed"
            return httpx.Response(200, json={"claimed": len(ids)})
        if path == "/office/reject":
            self.rejected += json.loads(request.content)["ids"]
            return httpx.Response(200, json={"rejected": 1})
        if path.startswith("/office/file/"):
            uid = path.rsplit("/", 1)[1]
            return httpx.Response(200, content=self.files[uid]) if uid in self.files else httpx.Response(404)
        if path == "/office/done":
            self.done += json.loads(request.content)["ids"]
            return httpx.Response(200, json={"done": len(self.done)})
        if path == "/office/stats":
            return httpx.Response(200, json={"ready": 1, "uploading": 0, "bytes_held": 7 * 1024 ** 3,
                                             "oldest_ready_age_seconds": 7 * 3600})
        return httpx.Response(404)


@pytest.fixture
def edge(monkeypatch, tmp_path, folders):  # noqa: F811
    s = get_settings()
    for k, v in {"media_edge_url": "https://media.example", "media_edge_key": "k", "storage_backend": "local",
                 "local_storage_dir": str(tmp_path / "storage")}.items():
        monkeypatch.setattr(s, k, v)
    for k, v in {"_failing": False, "_last_stats": 0.0, "_last_warn": 0.0, "_last_waiting_warn": 0.0}.items():
        monkeypatch.setattr(M, k, v)
    w = Worker()
    real_client = httpx._client.Client  # the cloud fixture swaps httpx.Client for its fake Supabase
    monkeypatch.setattr(M, "_client", lambda timeout=M.TIMEOUT: real_client(
        base_url="https://media.example", transport=httpx.MockTransport(w.handler), headers={"Authorization": "Bearer k"}))
    return w


def _media(item_id):
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Media
    with session_scope() as db:
        return [(m.state, m.original_name, m.external_ref, m.ftp_path, m.error)
                for m in db.scalars(select(Media).where(Media.item_id == item_id).order_by(Media.created_at))]


def _media_jobs():
    from app.jobs import run_one
    while run_one(["portal_media"]) or run_one(["media"]):
        pass


def _saved_story(cloud):  # noqa: F811
    _reporter("KAMALKANT")
    sid = _shared(cloud)
    assert _pull() == 1
    [item] = _items(sid)
    _close_and_upload(item.id)
    assert _state(item.id)[0] == "on_ftp"
    return sid, item.id


def test_a_file_reaches_the_storys_folder_and_only_then_leaves_cloudflare(desk, cloud, folders, edge):  # noqa: F811
    sid, item_id = _saved_story(cloud)
    edge.add(UP1, sid, b"0123456789" * 1000, name="टैंकर clip.MP4")
    assert M.collect() == 1
    assert M.collect() == 0  # seen again: never a second file
    assert [m[0] for m in _media(item_id)] == ["downloading"] and edge.done == []
    _media_jobs()  # Cloudflare -> storage
    assert _media(item_id)[0][0] == "in_storage" and _state(item_id)[0] == "collecting"
    _close_and_upload(item_id)  # the story's finalize: the usual upload into its folder
    state, slug, folder = _state(item_id)
    [(mstate, name, ref, ftp_path, _)] = _media(item_id)
    assert state == "on_ftp" and mstate == "on_ftp" and ref == f"r2:{UP1}"
    assert ftp_path.startswith(f"/Vartamaan_DND/JAIPUR/{MONTH}/{TODAY}/{slug}/")
    on_disk = folders / ftp_path.lstrip("/")
    assert on_disk.read_bytes() == b"0123456789" * 1000
    assert edge.done == []  # confirmed on the next round, now that it is on the drive
    M.collect()
    assert edge.done == [UP1] and edge.auth == {"Bearer k"}


def test_a_file_for_a_story_not_in_the_office_yet_waits(desk, cloud, folders, edge, caplog):  # noqa: F811
    _reporter("KAMALKANT")
    sid = _shared(cloud)  # not pulled yet
    edge.add(UP1, sid)
    with caplog.at_level(logging.WARNING, logger="media_edge"):
        assert M.collect() == 0
    assert "wait in Cloudflare for stories not in the office yet" in caplog.text
    assert edge.done == []
    _pull()
    [item] = _items(sid)
    assert M.collect() == 1 and len(_media(item.id)) == 1


def test_a_file_the_reporter_removed_fails_visibly_without_retries(desk, cloud, folders, edge):  # noqa: F811
    sid, item_id = _saved_story(cloud)
    edge.add(UP1, sid)
    M.collect()
    del edge.files[UP1]
    _media_jobs()
    [(mstate, *_, error)] = _media(item_id)
    assert mstate == "failed" and "the reporter removed it" in error


def test_a_short_download_is_tried_again_not_stored(desk, cloud, folders, edge):  # noqa: F811
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Job
    sid, item_id = _saved_story(cloud)
    edge.add(UP1, sid, b"abc", size=10)
    M.collect()
    from app.jobs import run_one
    run_one(["portal_media"])
    assert _media(item_id)[0][0] == "downloading"
    with session_scope() as db:
        job = db.scalar(select(Job).where(Job.type == "fetch_portal_media"))
        assert job.status == "pending" and "ended at 3 of 10 bytes" in job.last_error


def test_the_desk_can_retry_a_failed_portal_file(desk, cloud, folders, edge):  # noqa: F811
    sid, item_id = _saved_story(cloud)
    edge.add(UP1, sid)
    M.collect()
    data = edge.files.pop(UP1)
    _media_jobs()
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Media
    with session_scope() as db:
        media_id = db.scalar(select(Media.id).where(Media.item_id == item_id))
    edge.files[UP1] = data
    r = desk.post(f"/desk/media/{media_id}/retry")
    assert r.status_code == 200, r.text
    _media_jobs()
    assert _media(item_id)[0][0] == "in_storage"


def test_a_merged_storys_file_goes_to_the_story_it_joined(desk, cloud, folders, edge):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    sid, item_id = _saved_story(cloud)
    other = _shared(cloud, headline="दूसरी खबर")
    _pull()
    [second] = _items(other)
    with session_scope() as db:
        merged = db.get(Item, second.id)
        merged.merged_into, merged.review_state = item_id, "merged"
    edge.add(UP1, other)
    assert M.collect() == 1
    assert len(_media(item_id)) == 1 and _media(second.id) == []


def test_off_without_url_and_never_over_plain_http(desk, edge, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(get_settings(), "media_edge_url", "")
    assert M.collect() == 0 and edge.auth == set()
    monkeypatch.setattr(get_settings(), "media_edge_url", "http://media.example")
    with caplog.at_level(logging.WARNING, logger="media_edge"):
        assert M.collect() == 0
    assert edge.auth == set() and "https://" in caplog.text


def test_a_refused_key_is_warned_once_an_hour_with_a_hint(desk, edge, caplog):  # noqa: F811
    edge.status = 401
    with caplog.at_level(logging.WARNING, logger="media_edge"):
        M.collect()
        M.collect()
    assert caplog.text.count("MEDIA_EDGE_KEY") == 1


def test_too_much_waiting_in_r2_is_warned(desk, edge, caplog):  # noqa: F811
    with caplog.at_level(logging.WARNING, logger="media_edge"):
        M.collect()
    assert "7.0 GB" in caplog.text and "7.0 hours" in caplog.text


def test_a_bad_entry_is_skipped_and_the_rest_still_come(desk, cloud, folders, edge):  # noqa: F811
    sid, item_id = _saved_story(cloud)
    edge.ready.append({"id": "../../x", "submission_id": sid, "filename": "x.mp4", "content_type": "video/mp4", "size": 1})
    edge.ready.append({"id": UP2, "submission_id": "not-a-uuid", "filename": "x.mp4", "content_type": "video/mp4", "size": 1})
    edge.ready.append("not a dict")
    edge.add(UP1, sid)
    assert M.collect() == 1 and len(_media(item_id)) == 1
    assert edge.rejected == [UP2]  # a real id that can never be taken leaves R2; "../../x" cannot be named


def _job(type_="fetch_portal_media"):
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Job
    with session_scope() as db:
        job = db.scalar(select(Job).where(Job.type == type_).order_by(Job.id.desc()))
        return job.status, job.queue, job.attempts, job.max_attempts, job.last_error


def test_new_files_are_claimed_once_and_downloads_run_in_their_own_lane(desk, cloud, folders, edge):  # noqa: F811
    sid, item_id = _saved_story(cloud)
    edge.add(UP1, sid)
    M.collect()
    M.collect()
    assert edge.claimed == [UP1]  # claimed: the reporter can no longer remove it; not claimed again
    assert _job()[1] == "portal_media"
    from app.jobs import run_one
    assert run_one(["media"]) is False  # the WhatsApp / FTP loop never picks up a portal download
    assert run_one(["portal_media"]) is True


def test_files_that_cannot_move_never_hide_newer_ones(desk, cloud, folders, edge):  # noqa: F811
    import uuid
    waiting = str(uuid.uuid4())  # a story that never reaches the office: its files wait
    for i in range(120):
        edge.add(f"{i:032x}", waiting)
    sid, item_id = _saved_story(cloud)
    edge.add(UP1, sid)
    assert M.collect() == 1 and len(_media(item_id)) == 1
    assert edge.pages == 3


def test_a_busy_story_is_tried_next_round_without_holding_the_loop(desk, cloud, folders, edge, monkeypatch):  # noqa: F811
    import time

    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Item
    monkeypatch.setattr(M, "LOCK_WAIT", "200ms")
    sid, item_id = _saved_story(cloud)
    edge.add(UP1, sid)
    with session_scope() as holder:
        holder.scalar(select(Item).where(Item.id == item_id).with_for_update())  # the desk holds the story
        started = time.monotonic()
        assert M.collect() == 0
        assert time.monotonic() - started < 5
    assert M.collect() == 1


def test_a_database_outage_stops_the_round_with_one_line(desk, cloud, folders, edge, monkeypatch, caplog):  # noqa: F811
    from contextlib import contextmanager

    from sqlalchemy.exc import OperationalError
    sid, _ = _saved_story(cloud)
    edge.add(UP1, sid)
    edge.add(UP2, sid)
    calls = []

    @contextmanager
    def down():
        calls.append(1)
        raise OperationalError("SELECT 1", {}, ConnectionRefusedError("refused"))
        yield  # pragma: no cover

    monkeypatch.setattr(M, "session_scope", down)
    with caplog.at_level(logging.WARNING, logger="media_edge"):
        assert M.collect() == 0
    assert len(calls) == 1 and caplog.text.count("database is not reachable") == 1
    assert "Traceback" not in caplog.text


def test_a_merge_chain_too_deep_waits(desk, cloud, folders, edge, monkeypatch):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    monkeypatch.setattr(M, "MAX_MERGE_STEPS", 0)
    sid, item_id = _saved_story(cloud)
    other = _shared(cloud, headline="दूसरी खबर")
    _pull()
    [second] = _items(other)
    with session_scope() as db:
        merged = db.get(Item, second.id)
        merged.merged_into, merged.review_state = item_id, "merged"
    edge.add(UP1, other)
    assert M.collect() == 0 and _media(item_id) == []


def test_downloads_wait_instead_of_failing_when_not_set_up_or_short_of_disk(desk, cloud, folders, edge, monkeypatch):  # noqa: F811
    import shutil
    from collections import namedtuple

    from app.jobs import run_one
    sid, item_id = _saved_story(cloud)
    edge.add(UP1, sid)
    M.collect()
    monkeypatch.setattr(get_settings(), "media_edge_key", "")
    run_one(["portal_media"])
    status, _, attempts, _, error = _job()
    assert status == "pending" and attempts == 0 and "not set" in error
    monkeypatch.setattr(get_settings(), "media_edge_key", "k")
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: usage(10, 10, 0))
    _force_due()
    run_one(["portal_media"])
    status, _, attempts, _, error = _job()
    assert status == "pending" and attempts == 0 and "Not enough disk space" in error
    assert _media(item_id)[0][0] == "downloading"


def _force_due():
    from sqlalchemy import update

    from app.db import session_scope
    from app.jobs import now
    from app.models import Job
    with session_scope() as db:
        db.execute(update(Job).where(Job.status == "pending").values(run_after=now()))


def test_a_long_download_beats_by_time_not_by_bytes(desk, cloud, folders, edge, monkeypatch):  # noqa: F811
    beats = []
    monkeypatch.setattr(M, "HEARTBEAT_SECONDS", 0.0)
    monkeypatch.setattr(M, "heartbeat", lambda: beats.append(1))
    sid, item_id = _saved_story(cloud)
    edge.add(UP1, sid, b"x" * (3 * 1024 * 1024))
    M.collect()
    _media_jobs()
    assert _media(item_id)[0][0] == "in_storage" and len(beats) >= 2


def test_a_download_stopped_part_way_closes_its_connection(desk, cloud, folders, edge, monkeypatch):  # noqa: F811
    from app import tasks
    closed = []

    def stream(upload_id, size):
        try:
            yield b"x"
            yield b"y"
        finally:
            closed.append(upload_id)

    def broken_storage(key, chunks, content_type, tmp_path):
        next(iter(chunks))
        raise OSError("storage full")

    sid, item_id = _saved_story(cloud)
    edge.add(UP1, sid, b"xy")
    M.collect()
    monkeypatch.setattr(M, "stream", stream)
    monkeypatch.setattr(tasks.storage, "upload_chunks", broken_storage)
    from app.jobs import run_one
    run_one(["portal_media"])
    assert closed == [UP1] and "storage full" in _job()[4]


def test_the_desks_retry_gets_as_many_tries_as_the_first(desk, cloud, folders, edge):  # noqa: F811
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Media
    sid, item_id = _saved_story(cloud)
    edge.add(UP1, sid)
    M.collect()
    edge.files.pop(UP1)
    _media_jobs()
    with session_scope() as db:
        media_id = db.scalar(select(Media.id).where(Media.item_id == item_id))
    assert desk.post(f"/desk/media/{media_id}/retry").status_code == 200
    _, queue, _, max_attempts, _ = _job()
    assert (queue, max_attempts) == ("portal_media", 6)


def test_a_late_file_does_not_write_the_story_text_twice(desk, cloud, folders, edge):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    sid, item_id = _saved_story(cloud)
    _, slug, folder = _state(item_id)
    with session_scope() as db:
        db.get(Item, item_id).body += " (desk edit)"
    edge.add(UP1, sid)
    M.collect()
    _media_jobs()
    _close_and_upload(item_id)
    texts = sorted(p.name for p in (folders / folder.lstrip("/")).iterdir() if p.suffix == ".txt")
    assert texts == [f"{slug}.txt"]
