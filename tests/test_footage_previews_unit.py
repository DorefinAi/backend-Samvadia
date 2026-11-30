"""Footage previews without a database: file identity, kinds, paths, the max-files limit, the read-only FTP read."""
from types import SimpleNamespace

import pytest

from app.services import footage_previews as fp


def _item(path="/Jaipur/301126/STORY", files=(), status="found"):
    return SimpleNamespace(id="11111111-1111-1111-1111-111111111111", footage_status=status, footage_path=path,
                           footage_files=list(files))


def test_file_key_is_the_files_identity():
    key = fp.file_key("/Jaipur/a.mp4", 100, "2026-11-30T10:00:00Z")
    assert len(key) == 20 and fp.KEY_RE.fullmatch(key)
    assert key == fp.file_key("/Jaipur/a.mp4", 100, "2026-11-30T10:00:00Z")  # same file, same key
    assert key != fp.file_key("/Jaipur/b.mp4", 100, "2026-11-30T10:00:00Z")
    assert key != fp.file_key("/Jaipur/a.mp4", 101, "2026-11-30T10:00:00Z")  # grew: a new key, made again
    assert key != fp.file_key("/Jaipur/a.mp4", 100, "2026-11-30T10:00:01Z")
    assert fp.file_key("/x", 1, None) == fp.file_key("/x", 1, "")


@pytest.mark.parametrize("name, kind", [
    ("clip.MP4", "video"), ("cam/00001.MTS", "video"), ("a.mov", "video"), ("x.mxf", "video"),
    ("p.JPG", "image"), ("p.jpeg", "image"), ("p.png", "image"), ("script.docx", "other"), ("v.heic", "other"),
    ("noext", "other"), ("a.mp3", "other"),
])
def test_file_kind(name, kind):
    assert fp.file_kind(name) == kind


def test_paths_of_a_folder_a_subfolder_and_a_single_picked_file():
    item = _item(files=[{"name": "a.mp4", "size": 1, "modified": None},
                        {"name": "sub/b.jpg", "size": 2, "modified": None}])
    assert [f.path for f in fp.files_of(item)] == ["/Jaipur/301126/STORY/a.mp4", "/Jaipur/301126/STORY/sub/b.jpg"]
    single = _item(path="/Jaipur/301126/a.mp4", files=[{"name": "a.mp4", "size": 1, "modified": None}],
                   status="manual")
    assert fp.files_of(single)[0].path == "/Jaipur/301126/a.mp4"  # the pick is the file itself
    loose = _item(path="/Jaipur/301126", files=[{"name": "301126_x_av.mp4", "size": 1, "modified": None}])
    assert fp.files_of(loose)[0].path == "/Jaipur/301126/301126_x_av.mp4"  # loose files in a day folder


def test_only_found_or_manual_footage_has_files():
    files = [{"name": "a.mp4", "size": 1, "modified": None}]
    for status in ("not_checked", "waiting", "not_found"):
        assert fp.files_of(_item(files=files, status=status)) == []
    assert fp.files_of(_item(path=None, files=files)) == []


def test_max_files_counts_images_and_videos_only(monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "footage_preview_max_files", 2)
    item = _item(files=[{"name": n, "size": 1, "modified": None}
                        for n in ("a.docx", "b.jpg", "c.txt", "d.mp4", "e.jpg")])
    got = {f.name: f.wanted for f in fp.files_of(item)}
    assert got == {"a.docx": False, "b.jpg": True, "c.txt": False, "d.mp4": True, "e.jpg": False}
    assert fp.progress(fp.files_of(item), {}) == {"done": 0, "total": 2, "expired": 0}


def test_owns_refuses_odd_keys():
    item = _item(files=[{"name": "a.mp4", "size": 1, "modified": None}])
    key = fp.files_of(item)[0].key
    assert fp.owns(item, key)
    assert not fp.owns(item, key.upper())
    assert not fp.owns(item, "../../etc/passwd")
    assert not fp.owns(item, "0" * 20)


def test_ftp_retrieve_stops_past_max_bytes(tmp_path):
    from app.services import ftp

    out = tmp_path / "f"
    with open(out, "wb") as f:
        write = ftp._limited_writer(f, 10)
        write(b"x" * 10)
        with pytest.raises(ftp.TooBig):
            write(b"y")


@pytest.mark.parametrize("name, ok", [
    ("clip.mp4", True), ("sub/clip.mp4", True), ("..", False), (".", False), ("../x.mp4", False),
    ("sub/../x.mp4", False), ("/etc/passwd", False), ("a/b/c.mp4", False), ("a" + chr(92) + "b.mp4", False), ("", False),
    ("sub/", False), ("x" + chr(0) + ".mp4", False),
])
def test_safe_name(name, ok):
    assert fp.safe_name(name) is ok


def test_unsafe_names_are_left_out():
    item = _item(files=[{"name": n, "size": 1, "modified": None} for n in ("../up.mp4", "ok.mp4", "..", "a/b/c.jpg")])
    assert [f.name for f in fp.files_of(item)] == ["ok.mp4"]
    assert fp.full_path(item, "../up.mp4") is None


def test_preview_state_expired():
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    row = SimpleNamespace(state="done", thumb_key="t", preview_key="p", preview_expires_at=now + timedelta(days=1))
    assert fp.preview_state(row, now) == "done"
    assert fp.preview_state(SimpleNamespace(**{**vars(row), "preview_expires_at": now}), now) == "expired"
    assert fp.preview_state(SimpleNamespace(**{**vars(row), "preview_key": None}), now) == "expired"  # purged
    assert fp.preview_state(SimpleNamespace(**{**vars(row), "thumb_key": None}), now) == "expired"
    too_big = SimpleNamespace(state="done", thumb_key="t", preview_key=None, preview_expires_at=None)
    assert fp.preview_state(too_big, now) == "done"  # never had a clip: not expired
    assert fp.preview_state(SimpleNamespace(**{**vars(row), "state": "failed", "thumb_key": None}), now) == "failed"
    assert fp.preview_state(None, now) is None


def test_ftp_retrieve_stops_past_its_total_time(tmp_path, monkeypatch):
    from app.services import ftp

    clock = iter([100.0, 100.5, 200.0])
    monkeypatch.setattr(ftp.time, "monotonic", lambda: next(clock))
    with open(tmp_path / "f", "wb") as f:
        write = ftp._limited_writer(f, None, timeout=60)  # deadline 160
        write(b"x")  # at 100.5
        with pytest.raises(ftp.DownloadTimeout):
            write(b"y")  # at 200
    assert not issubclass(ftp.DownloadTimeout, OSError)  # a slow file is the file's problem, not a network blip
