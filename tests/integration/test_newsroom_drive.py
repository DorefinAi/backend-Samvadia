"""NEWSROOM_DRIVE_DIR: footage is listed and read from the mounted share; the only place written is FOOTAGE_PREVIEW_DIR."""
import pytest

from app.config import get_settings
from app.services import ftp


@pytest.fixture
def drive(monkeypatch, tmp_path):
    s = get_settings()
    root = tmp_path / "drive"
    (root / "JODHPUR" / "DEC" / "a story").mkdir(parents=True)
    (root / "JODHPUR" / "DEC" / "a story" / "v.mp4").write_bytes(b"x" * 100)
    (root / "VARTMAAN").mkdir()
    for k, v in {"newsroom_drive_dir": str(root), "ftp_upload_dir": "", "ftp_write_root": "/__reads_only__",
                 "footage_preview_dir": "/VARTMAAN/_previews"}.items():
        monkeypatch.setattr(s, k, v)
    return root


def test_reads_come_from_the_drive(drive, tmp_path):
    remote = ftp.connect()
    assert isinstance(remote, ftp.LocalDirRemote)
    assert remote.listdir("/JODHPUR/DEC/a story") == ["v.mp4"]
    out = tmp_path / "copy.mp4"
    assert remote.retrieve("/JODHPUR/DEC/a story/v.mp4", str(out)) == 100


def test_no_drive_means_the_ftp(monkeypatch):
    monkeypatch.setattr(get_settings(), "newsroom_drive_dir", "")
    monkeypatch.setattr(get_settings(), "ftp_protocol", "nope")
    with pytest.raises(RuntimeError):
        ftp.connect()


def test_previews_can_be_written_and_deleted_in_their_folder_only(drive):
    remote = ftp.connect()
    src = drive.parent / "thumb.jpg"
    src.write_bytes(b"jpg")
    with ftp.preview_writes():
        remote.put(str(src), "/VARTMAAN/_previews/k_thumb.jpg")
        assert remote.size("/VARTMAAN/_previews/k_thumb.jpg") == 3
        remote.delete("/VARTMAAN/_previews/k_thumb.jpg")
        assert not remote.exists("/VARTMAAN/_previews/k_thumb.jpg")


@pytest.mark.parametrize("path", ["/JODHPUR/DEC/a story/new.txt", "/VARTMAAN/other.txt", "/JODHPUR/DEC/a story/v.mp4"])
def test_nothing_else_on_the_drive_is_writable(drive, path):
    remote = ftp.connect()
    src = drive.parent / "x.txt"
    src.write_bytes(b"x")
    with ftp.preview_writes():
        with pytest.raises(ftp.FtpWriteRefused):
            remote.put(str(src), path)
        with pytest.raises(ftp.FtpWriteRefused):
            remote.delete(path)


def test_writes_are_refused_outside_the_preview_block(drive):
    remote = ftp.connect()
    src = drive.parent / "x.txt"
    src.write_bytes(b"x")
    with pytest.raises(ftp.FtpWriteRefused):
        remote.put(str(src), "/VARTMAAN/_previews/k_thumb.jpg")
