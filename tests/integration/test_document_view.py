"""A document's original on the desk: GET /media/{id}/file (app/services/originals.py). A PDF opens in the browser, any
other type is only a download; from Storage before the save, from the newsroom drive after it."""
import uuid

import pytest

from tests.integration.test_media_previews import _item_with_media, desk, local_storage  # noqa: F401

PDF = b"%PDF-1.4 a press note"


def _document(storage_dir, name, content_type="application/pdf", data=PDF, **fields):
    from app.db import session_scope
    from app.models import Media
    item_id, media_id, _ = _item_with_media(content_type)
    with session_scope() as db:
        m = db.get(Media, media_id)
        m.kind, m.state, m.original_name = "document", "in_storage", name
        for k, v in fields.items():
            setattr(m, k, v)
        key = m.storage_key
    if data is not None:
        (storage_dir / key).parent.mkdir(parents=True, exist_ok=True)
        (storage_dir / key).write_bytes(data)
    return item_id, media_id


def _file_url(desk, item_id):  # noqa: F811
    return desk.get(f"/desk/items/{item_id}").json()["item"]["media"][0]["file_url"]


@pytest.mark.parametrize("mime", ["application/pdf", "application/octet-stream"])
def test_a_pdf_opens_in_the_browser(local_storage, desk, mime):  # noqa: F811
    item_id, media_id = _document(local_storage, "उपभोक्ता दिवस.pdf", mime)
    assert _file_url(desk, item_id) == f"/media/{media_id}/file"
    r = desk.get(f"/media/{media_id}/file")
    assert r.status_code == 200 and r.content == PDF
    assert r.headers["content-type"] == "application/pdf" and r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-disposition"].startswith("inline")


@pytest.mark.parametrize("name,mime", [("a.docx", "application/msword"), ("old.DOC", "application/octet-stream"), ("x.txt", "text/html")])
def test_any_other_document_is_only_a_download(local_storage, desk, name, mime):  # noqa: F811
    _, media_id = _document(local_storage, name, mime, b"<script>1</script>")
    r = desk.get(f"/media/{media_id}/file")
    assert r.status_code == 200 and r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith("attachment")


def test_after_the_save_it_is_read_from_the_drive(local_storage, desk, tmp_path, monkeypatch):  # noqa: F811
    from app.config import get_settings
    from app.jobs import now
    drive = tmp_path / "drive"
    (drive / "JAIPUR" / "SLUG").mkdir(parents=True)
    (drive / "JAIPUR" / "SLUG" / "note.pdf").write_bytes(PDF)
    (tmp_path / "secret.pdf").write_bytes(b"outside")
    monkeypatch.setattr(get_settings(), "ftp_upload_dir", str(drive))
    saved = dict(state="on_ftp", storage_deleted_at=now(), data=None)
    item_id, media_id = _document(local_storage, "note.pdf", ftp_path="/JAIPUR/SLUG/note.pdf", **saved)
    assert _file_url(desk, item_id) and desk.get(f"/media/{media_id}/file").content == PDF
    for path in ("/../secret.pdf", "/JAIPUR/SLUG/gone.pdf", "/JAIPUR/SLUG"):
        _, other = _document(local_storage, "note.pdf", ftp_path=path, **saved)
        assert desk.get(f"/media/{other}/file").status_code == 404, path
    monkeypatch.setattr(get_settings(), "ftp_upload_dir", "")  # saved on the FTP server only: no link, the path is shown
    assert _file_url(desk, item_id) is None and desk.get(f"/media/{media_id}/file").status_code == 404


def test_not_for_photos_unfinished_or_missing_files(local_storage, desk):  # noqa: F811
    for fields in (dict(kind="image"), dict(state="downloading"), dict(state="failed")):
        item_id, media_id = _document(local_storage, "a.pdf", **fields)
        assert _file_url(desk, item_id) is None and desk.get(f"/media/{media_id}/file").status_code == 404
    _, media_id = _document(local_storage, "a.pdf", data=None)
    assert desk.get(f"/media/{media_id}/file").status_code == 404
    assert desk.get(f"/media/{uuid.uuid4()}/file").status_code == 404


def test_needs_a_desk_session(local_storage, anon):  # noqa: F811
    _, media_id = _document(local_storage, "a.pdf")
    assert anon.get(f"/media/{media_id}/file").status_code == 401



@pytest.mark.parametrize("name", ["setup.exe", "page.html", "x.svg", "macro.docm", "noending", "inv\u202efdp.exe"])
def test_no_link_for_a_file_that_is_not_a_document(local_storage, desk, name):  # noqa: F811
    item_id, media_id = _document(local_storage, name, "application/octet-stream")
    assert _file_url(desk, item_id) is None and desk.get(f"/media/{media_id}/file").status_code == 404


def test_read_in_place_through_the_runners_folder(local_storage, desk, monkeypatch, tmp_path):  # noqa: F811
    """The office runner (testing/local-dev/stack.py) keeps originals in its own folder and replaces original_path. A PDF
    viewer asks for a big file in pieces: each piece comes from the file itself, never through a copy of it."""
    from app.services import storage
    theirs = tmp_path / "runner.pdf"
    theirs.write_bytes(PDF)
    monkeypatch.setattr(storage, "original_path", lambda key: theirs)
    monkeypatch.setattr(storage, "download", lambda *a: pytest.fail("copied"))
    _, media_id = _document(local_storage, "a.pdf", data=None)
    r = desk.get(f"/media/{media_id}/file", headers={"Range": "bytes=0-3"})
    assert r.status_code == 206 and r.content == b"%PDF"
    assert desk.get(f"/media/{media_id}/file", headers={"Range": "bytes=99999-"}).status_code == 416


def test_a_disk_that_does_not_answer_is_a_502(local_storage, desk, monkeypatch):  # noqa: F811
    from app.services import storage

    def broken(key):
        raise PermissionError("the disk")
    monkeypatch.setattr(storage, "original_path", broken)
    _, media_id = _document(local_storage, "a.pdf")
    assert desk.get(f"/media/{media_id}/file").status_code == 502
