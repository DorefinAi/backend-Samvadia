"""Desk chat view: previews made when a file lands in Storage, served by GET /media/{id}/thumb|preview, purged when
they expire. Real API, migrations and Postgres; STORAGE_BACKEND=local in a temp folder; WhatsApp and Supabase faked."""
import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO

import httpx
import pytest
from PIL import Image

from tests.integration.conftest import PASSWORD

NOW = datetime.now(timezone.utc)


@pytest.fixture
def local_storage(tmp_path, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "storage_backend", "local")
    monkeypatch.setattr(get_settings(), "local_storage_dir", str(tmp_path / "storage"))
    return tmp_path / "storage"


def _login(client, make_user, username, role):
    make_user(username, role)
    r = client.post("/auth/login", json={"username": username, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return client


@pytest.fixture
def desk(make_user):
    from fastapi.testclient import TestClient

    from app.main import app
    return _login(TestClient(app), make_user, "desk1", "assignment_desk")


def _jpeg(size=(2400, 1200)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, (30, 60, 200)).save(buf, "JPEG")
    return buf.getvalue()


def _item_with_media(content_type="image/jpeg", source="whatsapp", messages=1):
    """An item, its messages (received in reverse insert order), and one file waiting to download from the first."""
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item, Media, Message

    with session_scope() as db:
        item = Item(org_id=get_settings().org_id, source=source, headline="h", body="", intake_state="collecting",
                    review_state="pending", received_at=NOW, last_message_at=NOW)
        db.add(item)
        db.flush()
        rows = []
        for i in range(messages):  # inserted newest first, so the API's order comes from received_at
            rows.append(Message(item_id=item.id, source=source, external_id=f"ext-{uuid.uuid4()}",
                                text=f"message {messages - i}", raw={},
                                received_at=NOW - timedelta(minutes=i)))
        db.add_all(rows)
        db.flush()
        media_id = uuid.uuid4()
        db.add(Media(id=media_id, item_id=item.id, message_id=rows[-1].id, source=source, state="downloading",
                     content_type=content_type, kind=content_type.split("/")[0], external_ref="wa-media-1",
                     storage_key=f"items/{item.id}/{media_id}", received_at=rows[-1].received_at))
        return item.id, media_id, rows[-1].id


def _fetch(monkeypatch, media_id, data: bytes, mime: str):
    """Run the real fetch_whatsapp_media job with Meta faked."""
    from app.db import session_scope
    from app.services import whatsapp
    from app.tasks import fetch_whatsapp_media

    monkeypatch.setattr(whatsapp, "media_info", lambda ref: {"url": "https://meta.invalid/x", "mime_type": mime,
                                                              "file_size": len(data)})
    monkeypatch.setattr(whatsapp, "stream_media", lambda url: iter([data[:1000], data[1000:]]))
    with session_scope() as db:
        fetch_whatsapp_media(db, {"media_id": str(media_id)})


def _media_row(media_id):
    from app.db import session_scope
    from app.models import Media
    with session_scope() as db:
        m = db.get(Media, media_id)
        db.expunge(m)
        return m


# --- made on intake ---------------------------------------------------------------------------------

def test_photo_from_whatsapp_gets_thumb_and_preview(local_storage, monkeypatch, desk):
    item_id, media_id, message_id = _item_with_media()
    _fetch(monkeypatch, media_id, _jpeg(), "image/jpeg")

    m = _media_row(media_id)
    assert m.state == "in_storage" and (m.width, m.height) == (2400, 1200)
    assert m.thumb_key == f"previews/{media_id}/thumb.jpg" and m.preview_key == f"previews/{media_id}/preview.jpg"
    assert (local_storage / "previews" / str(media_id) / "thumb.jpg").is_file()

    media = desk.get(f"/desk/items/{item_id}").json()["item"]["media"][0]
    assert media["message_id"] == str(message_id)
    assert media["thumb_url"] == f"/media/{media_id}/thumb"
    assert media["preview_url"] == f"/media/{media_id}/preview"

    r = desk.get(media["thumb_url"])
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"] == "private, max-age=86400"  # not immutable: a retry rewrites the key
    assert Image.open(BytesIO(r.content)).size == (320, 160)
    r = desk.get(media["preview_url"])
    assert r.status_code == 200 and Image.open(BytesIO(r.content)).size == (1600, 800)


def test_preview_failure_never_fails_the_download(local_storage, monkeypatch, caplog):
    from app.services import previews

    def broken(*a, **k):
        raise RuntimeError("ffmpeg exploded")
    monkeypatch.setattr(previews, "make", broken)
    _, media_id, _ = _item_with_media()
    _fetch(monkeypatch, media_id, _jpeg(), "image/jpeg")  # no exception: the job is done, not retried
    m = _media_row(media_id)
    assert m.state == "in_storage" and m.thumb_key is None and m.preview_key is None
    assert "ffmpeg exploded" in caplog.text


def test_ftp_storage_delete_keeps_derived_files(local_storage, monkeypatch):
    """purge_storage (the same delete ftp_upload makes) removes the original only."""
    from app.db import session_scope
    from app.models import Media
    from app.tasks import purge_storage

    _, media_id, _ = _item_with_media()
    _fetch(monkeypatch, media_id, _jpeg(), "image/jpeg")
    with session_scope() as db:
        m = db.get(Media, media_id)
        m.state, original = "on_ftp", m.storage_key
    with session_scope() as db:
        purge_storage(db, {})
    assert not (local_storage / original).exists()
    assert (local_storage / "previews" / str(media_id) / "thumb.jpg").is_file()
    assert (local_storage / "previews" / str(media_id) / "preview.jpg").is_file()


@pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="ffmpeg not installed")
def test_video_preview_answers_range(local_storage, monkeypatch, desk, tmp_path):
    import subprocess

    clip = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", "lavfi", "-i",
                    "testsrc=size=640x360:rate=25:duration=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)],
                   check=True, timeout=60)
    item_id, media_id, _ = _item_with_media("video/mp4")
    _fetch(monkeypatch, media_id, clip.read_bytes(), "video/mp4")
    media = desk.get(f"/desk/items/{item_id}").json()["item"]["media"][0]
    assert (media["width"], media["height"]) == (640, 360) and 1.8 <= media["duration_seconds"] <= 2.3

    full = desk.get(media["preview_url"])
    assert full.status_code == 200 and full.headers["content-type"] == "video/mp4"
    assert full.headers["accept-ranges"] == "bytes"
    part = desk.get(media["preview_url"], headers={"Range": "bytes=100-199"})
    assert part.status_code == 206
    assert part.headers["content-range"] == f"bytes 100-199/{len(full.content)}"
    assert part.content == full.content[100:200]
    tail = desk.get(media["preview_url"], headers={"Range": "bytes=-50"})
    assert tail.status_code == 206 and tail.content == full.content[-50:]


# --- the endpoints ----------------------------------------------------------------------------------

def test_endpoints_404(local_storage, monkeypatch, desk):
    from app.db import session_scope
    from app.models import Media

    assert desk.get(f"/media/{uuid.uuid4()}/thumb").status_code == 404  # no such media
    assert desk.get("/media/not-a-uuid/thumb").status_code == 422
    _, pdf_id, _ = _item_with_media("application/pdf")
    _fetch(monkeypatch, pdf_id, b"%PDF-1.4 " * 300, "application/pdf")
    assert desk.get(f"/media/{pdf_id}/thumb").status_code == 404  # never made
    assert desk.get(f"/media/{pdf_id}/preview").status_code == 404

    _, media_id, _ = _item_with_media()
    _fetch(monkeypatch, media_id, _jpeg(), "image/jpeg")
    with session_scope() as db:
        db.get(Media, media_id).preview_expires_at = NOW - timedelta(minutes=1)  # expired, not purged yet
    assert desk.get(f"/media/{media_id}/preview").status_code == 404
    (local_storage / "previews" / str(media_id) / "thumb.jpg").unlink()  # key kept but the file is gone
    assert desk.get(f"/media/{media_id}/thumb").status_code == 404


def test_endpoints_need_a_desk_session(local_storage, monkeypatch, anon, make_user):
    from fastapi.testclient import TestClient

    from app.main import app

    _, media_id, _ = _item_with_media()
    _fetch(monkeypatch, media_id, _jpeg(), "image/jpeg")
    for path in (f"/media/{media_id}/thumb", f"/media/{media_id}/preview"):
        assert anon.get(path).status_code == 401
    reporter = _login(TestClient(app), make_user, "rep1", "reporter")
    for path in (f"/media/{media_id}/thumb", f"/media/{media_id}/preview"):
        assert reporter.get(path).status_code == 403


def test_supabase_redirects_to_signed_link(monkeypatch, desk):
    """Supabase mode (faked): a 302 to a short-lived signed link, not cached; a missing object is a 404."""
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Media
    from app.services import storage

    monkeypatch.setattr(get_settings(), "storage_backend", "supabase")
    monkeypatch.setattr(get_settings(), "supabase_url", "https://proj.supabase.invalid")
    _, media_id, _ = _item_with_media()
    with session_scope() as db:
        m = db.get(Media, media_id)
        m.state, m.thumb_key = "on_ftp", f"previews/{media_id}/thumb.jpg"
        m.preview_key, m.preview_expires_at = f"previews/{media_id}/preview.mp4", NOW + timedelta(days=1)

    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append((url, json))
        request = httpx.Request("POST", url)
        if "missing" in url:
            return httpx.Response(400, json={"error": "not_found"}, request=request)
        return httpx.Response(200, json={"signedURL": "/object/sign/intake/k?token=abc"}, request=request)
    monkeypatch.setattr(storage.httpx, "post", fake_post)

    r = desk.get(f"/media/{media_id}/preview", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "https://proj.supabase.invalid/storage/v1/object/sign/intake/k?token=abc"
    assert r.headers["cache-control"] == "private, no-store"
    assert calls[-1] == (f"https://proj.supabase.invalid/storage/v1/object/sign/intake/previews/{media_id}/preview.mp4",
                         {"expiresIn": 3600})
    assert desk.get(f"/media/{media_id}/thumb", follow_redirects=False).status_code == 302
    assert calls[-1][1] == {"expiresIn": 600}

    with session_scope() as db:
        db.get(Media, media_id).thumb_key = "previews/missing/thumb.jpg"
    assert desk.get(f"/media/{media_id}/thumb", follow_redirects=False).status_code == 404


# --- messages in order, files grouped by message ----------------------------------------------------

def test_messages_oldest_first_with_body_text(desk):
    from app.db import session_scope
    from app.models import Message

    item_id, _, first_id = _item_with_media(source="outlook", messages=3)
    with session_scope() as db:
        db.get(Message, first_id).text = "first\n\nOn Mon, Desk <d@example.com> wrote:\n> old"
    item = desk.get(f"/desk/items/{item_id}").json()["item"]
    assert [m["text"].split("\n")[0] for m in item["messages"]] == ["first", "message 2", "message 3"]
    assert item["messages"][0]["body_text"] == "first"
    assert item["messages"][0]["text"].endswith("> old")
    assert item["media"][0]["message_id"] == item["messages"][0]["id"]


# --- retention --------------------------------------------------------------------------------------

def test_purge_previews(local_storage, monkeypatch):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Media
    from app.tasks import purge_previews

    _, old_id, _ = _item_with_media()
    _, new_id, _ = _item_with_media()
    for media_id in (old_id, new_id):
        _fetch(monkeypatch, media_id, _jpeg(), "image/jpeg")
    with session_scope() as db:
        old = db.get(Media, old_id)
        old.preview_expires_at = NOW - timedelta(hours=1)
        old.created_at = NOW - timedelta(days=get_settings().thumb_keep_days, hours=1)
    with session_scope() as db:
        purge_previews(db, {})

    old, new = _media_row(old_id), _media_row(new_id)
    assert (old.thumb_key, old.preview_key, old.preview_expires_at) == (None, None, None)
    assert old.width == 2400  # what the file is stays known
    assert not (local_storage / "previews" / str(old_id) / "thumb.jpg").exists()
    assert not (local_storage / "previews" / str(old_id) / "preview.jpg").exists()
    assert new.thumb_key and new.preview_key
    assert (local_storage / "previews" / str(new_id) / "preview.jpg").is_file()

    with session_scope() as db:  # only the preview expired: the thumbnail stays
        db.get(Media, new_id).preview_expires_at = NOW - timedelta(seconds=1)
    with session_scope() as db:
        purge_previews(db, {})
    new = _media_row(new_id)
    assert new.preview_key is None and new.thumb_key


def test_purge_previews_is_scheduled_on_the_media_queue():
    from app.jobs import QUEUE_FOR
    from app.tasks import HANDLERS
    assert QUEUE_FOR["purge_previews"] == "media" and "purge_previews" in HANDLERS
