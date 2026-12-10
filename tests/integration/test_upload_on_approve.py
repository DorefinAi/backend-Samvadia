"""FTP_UPLOAD_ON=approve (files go to the FTP only once the desk approves; until then the story waits in "ready"),
FTP_UPLOAD_DIR (testing: story uploads go to a local folder laid out as the FTP), and WhatsApp notes kept out of the
story text. Real API, migrations and Postgres; no FTP is touched."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)

pytestmark = pytest.mark.usefixtures("slug_date_always_trusted")

NOW = datetime.now(timezone.utc)
SLUG = "031226_JPR_CHOMU_BUS_HADSA_AV_RAM"


@pytest.fixture
def local_ftp(tmp_path, monkeypatch):
    """The live-test setup: the FTP itself is read only; story uploads go to a local folder, after Approve."""
    from app.config import get_settings
    s = get_settings()
    monkeypatch.setattr(s, "ftp_upload_on", "approve")
    monkeypatch.setattr(s, "ftp_upload_dir", str(tmp_path / "SamvadiaFTP"))
    monkeypatch.setattr(s, "ftp_write_root", "/__samvadia_preview_reads_only__")
    monkeypatch.setattr(s, "ftp_host", "")
    return tmp_path / "SamvadiaFTP"


def _closed_story(slug=SLUG):
    from app.config import get_settings
    from app.db import session_scope
    from app.intake import finalize
    from app.models import Item

    with session_scope() as db:
        item = Item(org_id=get_settings().org_id, source="whatsapp", headline="चौमूं बस हादसा", body="तीन घायल",
                    reporter_slug=slug, intake_state="collecting", review_state="pending", kind="story",
                    conversation_key=str(uuid.uuid4()), received_at=NOW - timedelta(minutes=10),
                    last_message_at=NOW - timedelta(minutes=10))
        db.add(item)
        db.flush()
        finalize(db, item)
        return str(item.id)


def _state(item_id):
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        return item.intake_state, item.slug, item.ftp_folder


def _upload_jobs():
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Job
    with session_scope() as db:
        return db.scalars(select(Job.status).where(Job.type == "ftp_upload")).all()


def _run(queue="media"):
    from app.jobs import run_one
    while run_one([queue]):
        pass


def test_a_closed_story_waits_and_approve_sends_it_to_the_local_folder(local_ftp, desk):  # noqa: F811
    item_id = _closed_story()
    assert _state(item_id)[0] == "ready" and _upload_jobs() == []  # nothing written before the desk decides

    r = desk.post(f"/desk/items/{item_id}/approve", json={})
    assert r.status_code == 200, r.text
    assert r.json()["story"]["state"] == "waiting"  # in the feed once the files have landed
    assert _state(item_id)[0] == "uploading"
    _run()
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/Vartamaan_DND/{slug}"
    assert (local_ftp / "Vartamaan_DND" / slug).is_dir()  # D:\SamvadiaFTP\Vartamaan_DND\<slug>
    stories = desk.get(f"/desk/items/{item_id}").json()["item"]
    assert stories["review_state"] == "approved"


def test_a_rejected_story_never_leaves_this_machine(local_ftp, desk):  # noqa: F811
    item_id = _closed_story()
    assert desk.post(f"/desk/items/{item_id}/reject", json={"reason": "quality"}).status_code == 200
    _run()
    assert _state(item_id)[0] == "ready" and _upload_jobs() == []
    assert not (local_ftp / "Vartamaan_DND").exists()


def test_close_mode_uploads_at_once_as_before(monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "ftp_upload_on", "close")
    item_id = _closed_story()
    assert _state(item_id)[0] == "uploading" and _upload_jobs() == ["pending"]


def test_the_upload_folder_is_writable_only_for_story_uploads(local_ftp):
    from app.services import ftp

    assert not ftp.is_writable("/Vartamaan_DND/X/a.mp4", strict=True)  # outside the upload jobs: read only
    with ftp.story_writes():  # the local test folder is laid out as the FTP: district folders too, inside it only
        assert ftp.is_writable("/Vartamaan_DND/X/a.mp4", strict=True)
        assert ftp.is_writable("/Jaipur/X/a.mp4", strict=True)
        remote = ftp.connect_upload()
        assert isinstance(remote, ftp.LocalDirRemote)
        remote.put(__file__, "/Jaipur/DEC/031226/S/x.py")
        assert (local_ftp / "Jaipur" / "DEC" / "031226" / "S" / "x.py").is_file()
        # ".." cannot climb out: the path is normalised first and stays inside the upload folder
        assert remote._local("/Vartamaan_DND/../../outside.txt") == (local_ftp / "outside.txt").resolve()


def test_upload_on_must_be_close_or_approve():
    from pydantic import ValidationError

    from app.config import Settings
    with pytest.raises(ValidationError, match="FTP_UPLOAD_ON"):
        Settings(ftp_upload_on="later")


def test_a_whatsapp_note_is_shown_but_never_story_text(monkeypatch):
    import hashlib
    import hmac
    import json

    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.db import session_scope
    from app.main import app
    from app.models import Item, Message
    from sqlalchemy import select

    monkeypatch.setattr(get_settings(), "whatsapp_app_secret", "s")
    ts = str(int(NOW.timestamp()))
    msgs = [{"id": "w.note", "from": "919800001111", "timestamp": ts, "type": "unsupported",
             "errors": [{"title": "Message type unknown"}]},
            {"id": "w.text", "from": "919800001111", "timestamp": ts, "type": "text",
             "text": {"body": "केलवाड़ा के जंगलों में दिखा तेंदुआ"}}]
    raw = json.dumps({"entry": [{"changes": [{"value": {"messages": msgs}}]}]}).encode()
    sig = "sha256=" + hmac.new(b"s", raw, hashlib.sha256).hexdigest()
    assert TestClient(app).post("/webhooks/whatsapp", content=raw, headers={"X-Hub-Signature-256": sig}).status_code == 200
    with session_scope() as db:
        item = db.scalars(select(Item)).one()
        assert item.body == "केलवाड़ा के जंगलों में दिखा तेंदुआ" and item.headline == "केलवाड़ा के जंगलों में दिखा तेंदुआ"
        notes = db.scalars(select(Message.text).where(Message.external_id == "w.note")).all()
        assert notes and "did not come through" in notes[0]  # still on the desk


def test_approving_a_story_whose_upload_failed_tries_again(local_ftp, desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Item

    item_id = _closed_story()
    with session_scope() as db:  # closed while uploads were refused (the live test before 3 Dec)
        db.get(Item, uuid.UUID(item_id)).intake_state = "ftp_failed"
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run()
    assert _state(item_id)[0] == "on_ftp"


class _NewsroomFtp:
    """The newsroom FTP, read only: Jaipur's December day folders."""
    def scan(self, path):
        from app.services import ftp as f
        tree = {"/": ["Jaipur"], "/Jaipur": ["DEC"], "/Jaipur/DEC": ["021226", "031226"]}
        return [f.Entry(n, True) for n in tree.get(f.clean_path(path), [])]

    def close(self):
        pass


def _jaipur_story(monkeypatch, footage_status="not_checked", footage_path=None):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item
    from app.services import footage, ftp

    monkeypatch.setattr(get_settings(), "ftp_host", "newsroom")  # the newsroom FTP is read for the folders
    monkeypatch.setattr(ftp, "connect", lambda: _NewsroomFtp())
    monkeypatch.setattr(footage, "compute", lambda lister, item: None)  # one more look finds nothing
    item_id = _closed_story(slug="031226_JPR_CHOMU_TEST_AV_RAM")
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        item.district_code, item.footage_status, item.footage_path = "JPR", footage_status, footage_path
        item.parsed = {"date": "2026-12-03"}
    return item_id


def test_no_footage_on_the_ftp_saves_in_the_districts_day_folder(local_ftp, desk, monkeypatch):  # noqa: F811
    item_id = _jaipur_story(monkeypatch)
    assert desk.post(f"/desk/items/{item_id}/approve", json={}).status_code == 200
    _run()
    state, slug, folder = _state(item_id)
    assert state == "on_ftp" and folder == f"/Jaipur/DEC/031226/{slug}"
    assert (local_ftp / "Jaipur" / "DEC" / "031226" / slug).is_dir()  # D:\SamvadiaFTP\Jaipur\DEC\031226\<slug>
    assert not (local_ftp / "Vartamaan_DND").exists()
    feed = _feed_text()
    assert f"FTP: /Jaipur/DEC/031226/{slug}/" in feed


def test_footage_on_the_ftp_saves_nothing_and_goes_straight_to_the_feed(local_ftp, desk, monkeypatch):  # noqa: F811
    item_id = _jaipur_story(monkeypatch, "found", "/Jaipur/DEC/031226/031226_JPR_CHOMU_TEST_AV_RAM")
    r = desk.post(f"/desk/items/{item_id}/approve", json={})
    assert r.status_code == 200
    _run()
    state, _, folder = _state(item_id)
    assert state == "on_ftp" and folder is None  # nothing written by Samvadia
    assert not local_ftp.exists() or not any(local_ftp.rglob("*031226_JPR_CHOMU*"))
    assert "FTP: /Jaipur/DEC/031226/031226_JPR_CHOMU_TEST_AV_RAM/" in _feed_text()  # the reporter's own folder


def _feed_text():
    from fastapi.testclient import TestClient

    from app.main import app
    return TestClient(app).get("/feed/feed-secret/feed.xml").text
