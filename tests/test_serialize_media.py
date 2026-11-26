"""media_out / message_out fields for the desk's chat view."""
import uuid
from datetime import datetime, timedelta, timezone

from app.models import Media, Message
from app.serialize import media_out, message_out

NOW = datetime.now(timezone.utc)


def _media(**kw):
    base = dict(id=uuid.uuid4(), item_id=uuid.uuid4(), source="whatsapp", kind="video", state="on_ftp",
                received_at=NOW)
    return Media(**{**base, **kw})


def test_media_out_with_previews():
    message_id = uuid.uuid4()
    m = _media(message_id=message_id, width=1280, height=720, duration_seconds=12.5,
               thumb_key="previews/x/thumb.jpg", preview_key="previews/x/preview.mp4",
               preview_expires_at=NOW + timedelta(days=1))
    out = media_out(m)
    assert out["message_id"] == str(message_id)
    assert (out["width"], out["height"], out["duration_seconds"]) == (1280, 720, 12.5)
    assert out["thumb_url"] == f"/media/{m.id}/thumb"
    assert out["preview_url"] == f"/media/{m.id}/preview"


def test_media_out_without_previews():
    out = media_out(_media(kind="document"))
    for field in ("message_id", "width", "height", "duration_seconds", "thumb_url", "preview_url"):
        assert out[field] is None
    # the fields that were there before are unchanged
    assert {"id", "kind", "original_name", "file_name", "content_type", "size_bytes", "state", "ftp_path", "error",
            "received_at"} <= out.keys()


def test_expired_preview_has_no_url_but_thumb_stays():
    m = _media(thumb_key="previews/x/thumb.jpg", preview_key="previews/x/preview.jpg",
               preview_expires_at=NOW - timedelta(seconds=1))
    out = media_out(m)
    assert out["preview_url"] is None and out["thumb_url"] == f"/media/{m.id}/thumb"


def test_message_out_body_text():
    email = Message(id=uuid.uuid4(), source="outlook", text="New.\n\nOn Mon, X <x@y.com> wrote:\n> old",
                    raw={"subject": "S"}, received_at=NOW)
    out = message_out(email)
    assert out["text"] == email.text  # full text unchanged
    assert out["body_text"] == "New."
    wa = Message(id=uuid.uuid4(), source="whatsapp", text="> quoted-looking\nOn Mon, X <x@y.com> wrote:",
                 raw={}, received_at=NOW)
    assert message_out(wa)["body_text"] == wa.text  # WhatsApp: never cut
