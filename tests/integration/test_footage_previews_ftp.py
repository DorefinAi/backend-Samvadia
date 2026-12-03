"""Footage thumbnails and previews kept on the newsroom FTP (FOOTAGE_PREVIEW_STORE=ftp, the default; owner, 2 Dec
2026: not Supabase). The reporter's files are only read; the only writes go to FOOTAGE_PREVIEW_DIR, also when
FTP_WRITE_ROOT is elsewhere (the live test). Served from the API's local copy, fetched from the FTP on a miss.
Real API, migrations and Postgres; a fake FTP that applies the real write rules."""
import ftplib
import posixpath
import shutil
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from tests.integration.test_footage_previews import (  # noqa: F401  (desk and media_files are fixtures)
    FOLDER, FakeFtp, _queue, _rows, _run_jobs, _story, desk, media_files,
)

PREVIEWS = "/Vartamaan_DND/_previews"


class WritableFtp(FakeFtp):
    """FakeFtp that takes writes, each checked by the real ftp.check_writable first."""

    def __init__(self, files, store: Path):
        super().__init__(files)
        self.store, self.written, self.down = store, {}, False

    def makedirs(self, path):
        from app.services import ftp
        ftp.check_writable(path)
        self.calls.append(("makedirs", path))

    def put(self, local_path, remote_path):
        from app.services import ftp
        ftp.check_writable(remote_path, strict=True)
        self.calls.append(("put", remote_path))
        dest = self.store / remote_path.strip("/").replace("/", "__")
        shutil.copyfile(local_path, dest)
        self.written[remote_path] = dest

    def size(self, path):
        return self.written[path].stat().st_size

    def rename(self, src, dst, replace=False):
        from app.services import ftp
        ftp.check_writable(src, dst, strict=True)
        self.written[dst] = self.written.pop(src)
        self.files[dst] = self.written[dst]

    def delete(self, path):
        from app.services import ftp
        ftp.check_writable(path, strict=True)
        self.calls.append(("delete", path))
        if path not in self.written and path not in self.files:
            raise ftplib.error_perm("550 No such file")
        self.written.pop(path, None)
        self.files.pop(path, None)

    def retrieve(self, path, local_path, max_bytes=None, timeout=None):
        if path not in self.files:
            self.calls.append(("retrieve", path))
            raise ftplib.error_perm("550 No such file")
        return super().retrieve(path, local_path, max_bytes, timeout)


@pytest.fixture
def ftp_store(tmp_path, monkeypatch):
    """The live-test setup: the write root is a folder that does not exist, previews go to PREVIEWS."""
    from app.config import get_settings
    s = get_settings()
    monkeypatch.setattr(s, "footage_preview_store", "ftp")
    monkeypatch.setattr(s, "footage_preview_dir", PREVIEWS)
    monkeypatch.setattr(s, "ftp_write_root", "/__samvadia_preview_reads_only__")
    monkeypatch.setattr(s, "footage_preview_cache_dir", str(tmp_path / "cache"))
    monkeypatch.setattr(s, "storage_backend", "local")
    monkeypatch.setattr(s, "local_storage_dir", str(tmp_path / "storage"))
    return tmp_path / "cache"


@pytest.fixture
def wftp(monkeypatch, media_files, tmp_path):  # noqa: F811
    from app.api import desk as desk_api
    from app.services import ftp

    store = tmp_path / "ftp-written"
    store.mkdir()
    remote = WritableFtp({posixpath.join(FOLDER, n): p for n, p in media_files.items()}, store)

    def connect():
        if remote.down:
            raise ConnectionRefusedError("FTP down")
        return remote
    monkeypatch.setattr(ftp, "connect", connect)
    monkeypatch.setattr(desk_api, "_connect", connect)
    return remote


def test_the_preview_folder_is_writable_only_for_previews(ftp_store):
    from app.services import ftp

    # outside the preview code nothing but FTP_WRITE_ROOT is writable, whatever FOOTAGE_PREVIEW_DIR says
    assert not ftp.is_writable(PREVIEWS + "/abc_thumb.jpg", strict=True)
    with ftp.preview_writes():
        _preview_rules()


def _preview_rules():
    from app.services import ftp

    assert ftp.is_writable(PREVIEWS + "/abc_thumb.jpg", strict=True)
    assert ftp.is_writable(PREVIEWS)  # created if missing
    assert not ftp.is_writable(PREVIEWS, strict=True)  # never deleted or renamed away
    assert not ftp.is_writable("/Vartamaan_DND/301126_JPR_RALLY_AV_RAM/x.mp4", strict=True)
    assert not ftp.is_writable(FOLDER + "/photo1.jpg", strict=True)
    assert not ftp.is_writable(PREVIEWS + "/../Jaipur/x.jpg", strict=True)
    assert not ftp.is_writable("/Vartamaan_DND/_previews_other/x.jpg", strict=True)
    assert ftp._above_root("/Vartamaan_DND")  # must exist; never created
    with pytest.raises(ftp.FtpWriteRefused):
        ftp.check_writable(FOLDER + "/x.jpg", strict=True)


def test_previews_land_on_the_ftp_and_are_served(ftp_store, wftp, desk):  # noqa: F811
    item_id = _story(wftp)
    assert _queue(item_id) >= 2
    _run_jobs()
    rows = _rows()
    photo = rows["photo1.jpg"]
    assert photo.state == "done", photo.error
    assert photo.thumb_key == f"ftp:{PREVIEWS}/{photo.key}_thumb.jpg"
    assert photo.preview_key == f"ftp:{PREVIEWS}/{photo.key}_preview.jpg"
    # every write is in the preview folder; the reporter's folder is only read
    writes = [c for c in wftp.calls if c[0] in ("put", "makedirs", "delete")]
    assert writes and all(c[1].startswith(PREVIEWS) for c in writes)
    assert f"{PREVIEWS}/{photo.key}_thumb.jpg" in wftp.written
    assert not (Path(ftp_store).parent / "storage" / "previews").exists()  # nothing in Storage

    item = desk.get(f"/desk/items/{item_id}").json()["item"]
    f = {x["name"]: x for x in item["footage"]["files"]}["photo1.jpg"]
    r = desk.get(f["thumb_url"])
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert Image.open(BytesIO(r.content)).size == (320, 160)

    # the local copy gone (another machine, or pruned): fetched from the FTP once, then served from the copy
    shutil.rmtree(ftp_store)
    wftp.calls.clear()
    assert desk.get(f["preview_url"]).status_code == 200
    assert desk.get(f["preview_url"]).status_code == 200
    assert [c for c in wftp.calls if c[0] == "retrieve"] == [("retrieve", f"{PREVIEWS}/{photo.key}_preview.jpg")]
    part = desk.get(f["preview_url"], headers={"Range": "bytes=0-9"})
    assert part.status_code == 206 and len(part.content) == 10


def test_ftp_down_or_file_gone_when_serving(ftp_store, wftp, desk):  # noqa: F811
    item_id = _story(wftp, files=None)
    _queue(item_id)
    _run_jobs()
    f = {x["name"]: x for x in desk.get(f"/desk/items/{item_id}").json()["item"]["footage"]["files"]}["photo2.jpg"]
    shutil.rmtree(ftp_store)
    wftp.down = True
    assert desk.get(f["thumb_url"]).status_code == 502
    wftp.down = False
    key = _rows()["photo2.jpg"].key
    del wftp.files[f"{PREVIEWS}/{key}_thumb.jpg"]
    assert desk.get(f["thumb_url"]).status_code == 404


def test_a_refused_write_fails_the_file_not_the_job(ftp_store, wftp, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "footage_preview_dir", "")  # nowhere to keep them
    item_id = _story(wftp)
    _queue(item_id)
    _run_jobs()
    row = _rows()["photo1.jpg"]
    assert row.state == "failed" and "store:" in row.error
    assert not wftp.written


def test_purge_deletes_from_the_ftp_and_the_local_copy(ftp_store, wftp):
    from datetime import datetime, timedelta, timezone

    from app.db import session_scope
    from app.services import footage_previews

    item_id = _story(wftp)
    _queue(item_id)
    _run_jobs()
    key = _rows()["photo1.jpg"].key
    clip = f"{PREVIEWS}/{key}_preview.jpg"
    assert clip in wftp.written and (ftp_store / f"{key}_preview.jpg").is_file()
    later = datetime.now(timezone.utc) + timedelta(days=8)  # past PREVIEW_KEEP_DAYS, before THUMB_KEEP_DAYS
    with session_scope() as db:
        assert footage_previews.purge(db, at=later) >= 1
    assert clip not in wftp.written and not (ftp_store / f"{key}_preview.jpg").exists()
    assert f"{PREVIEWS}/{key}_thumb.jpg" in wftp.written  # thumbnails stay longer
    assert _rows()["photo1.jpg"].preview_key is None


def test_ftp_trouble_is_told_apart_from_a_refused_file(ftp_store, wftp, desk):  # noqa: F811
    from app.services import footage_previews as fp

    assert fp.line_down(ftplib.error_temp("421 too many connections"))
    assert not fp.line_down(ftplib.error_temp("452 insufficient storage"))  # fails the file, no 6 h loop
    assert not fp.line_down(PermissionError("local disk"))
    assert fp.line_down(ConnectionResetError())

    item_id = _story(wftp)
    real_put = wftp.put

    def full(local_path, remote_path):
        raise ftplib.error_temp("452 insufficient storage")
    wftp.put = full
    _queue(item_id)
    _run_jobs()
    row = _rows()["photo1.jpg"]
    assert row.state == "failed" and "452" in row.error
    wftp.put = real_put


def test_a_permission_problem_is_a_502_not_a_404(ftp_store, wftp, desk):  # noqa: F811
    item_id = _story(wftp)
    _queue(item_id)
    _run_jobs()
    f = {x["name"]: x for x in desk.get(f"/desk/items/{item_id}").json()["item"]["footage"]["files"]}["photo1.jpg"]
    shutil.rmtree(ftp_store)

    def refused(path, local_path, max_bytes=None, timeout=None):
        raise ftplib.error_perm("530 Not logged in")
    wftp.retrieve = refused
    assert desk.get(f["thumb_url"]).status_code == 502


def test_parallel_views_of_one_file_download_it_once(ftp_store, wftp):
    import threading as th

    from app.services import footage_previews as fp

    item_id = _story(wftp)
    _queue(item_id)
    _run_jobs()
    key = _rows()["photo1.jpg"].thumb_key
    shutil.rmtree(ftp_store)
    wftp.calls.clear()
    results = []
    threads = [th.Thread(target=lambda: results.append(fp.local_copy(key))) for _ in range(6)]
    for x in threads:
        x.start()
    for x in threads:
        x.join()
    assert len(results) == 6 and all(r.is_file() for r in results)
    assert len([c for c in wftp.calls if c[0] == "retrieve"]) == 1


def test_a_moved_preview_folder_never_stalls_purge_and_old_previews_still_show(ftp_store, wftp, desk, monkeypatch):  # noqa: F811
    from datetime import datetime, timedelta, timezone

    from app.config import get_settings
    from app.db import session_scope
    from app.services import footage_previews

    item_id = _story(wftp)
    _queue(item_id)
    _run_jobs()
    key = _rows()["photo1.jpg"].key
    f = {x["name"]: x for x in desk.get(f"/desk/items/{item_id}").json()["item"]["footage"]["files"]}["photo1.jpg"]
    monkeypatch.setattr(get_settings(), "footage_preview_dir", "/Vartamaan_DND/_previews_new")  # the folder moved
    shutil.rmtree(ftp_store)
    assert desk.get(f["thumb_url"]).status_code == 200  # read from the old folder (read only)
    later = datetime.now(timezone.utc) + timedelta(days=8)
    with session_scope() as db:  # the old clip cannot be deleted any more: forgotten, not stuck
        assert footage_previews.purge(db, at=later) >= 1
    assert _rows()["photo1.jpg"].preview_key is None
    assert f"{PREVIEWS}/{key}_preview.jpg" in wftp.written  # left on the FTP, outside today's folder


def test_no_local_copy_where_nothing_serves_it_and_old_copies_age_out(ftp_store, wftp, monkeypatch):
    import os
    import time

    from app.config import get_settings
    from app.services import footage_previews

    monkeypatch.setattr(get_settings(), "footage_preview_cache_on_make", False)  # a separate worker machine
    item_id = _story(wftp)
    _queue(item_id)
    _run_jobs()
    assert _rows()["photo1.jpg"].state == "done"
    assert not ftp_store.exists() or not any(ftp_store.iterdir())

    key = _rows()["photo1.jpg"].thumb_key
    copy = footage_previews.local_copy(key)  # served once: kept
    old = time.time() - (get_settings().footage_preview_cache_days + 1) * 86400
    os.utime(copy, (old, old))
    footage_previews._prune_cache()
    assert not copy.exists()  # not served for longer than FOOTAGE_PREVIEW_CACHE_DAYS
