"""Story uploads use FTP_WRITE_USER / FTP_WRITE_PASSWORD when both are set; reads keep FTP_USER / FTP_PASSWORD."""
import pytest

from app.config import get_settings
from app.services import ftp


@pytest.fixture
def seen(monkeypatch):
    """Records the login each FtpRemote is built with, without opening a connection."""
    logins: list[tuple[str, str]] = []

    class Fake:
        def __init__(self, s):
            logins.append((s.ftp_user, s.ftp_password))

    monkeypatch.setattr(ftp, "FtpRemote", Fake)
    s = get_settings()
    for k, v in {"ftp_protocol": "ftp", "ftp_upload_dir": "", "ftp_user": "reader", "ftp_password": "r-pass",
                 "ftp_write_user": "", "ftp_write_password": ""}.items():
        monkeypatch.setattr(s, k, v)
    return logins


def test_upload_uses_read_login_when_no_write_login(seen):
    ftp.connect_upload()
    assert seen == [("reader", "r-pass")]


def test_upload_uses_write_login_when_set(seen, monkeypatch):
    monkeypatch.setattr(get_settings(), "ftp_write_user", "writer")
    monkeypatch.setattr(get_settings(), "ftp_write_password", "w-pass")
    ftp.connect_upload()
    assert seen == [("writer", "w-pass")]


def test_reads_keep_the_read_login_even_with_a_write_login(seen, monkeypatch):
    monkeypatch.setattr(get_settings(), "ftp_write_user", "writer")
    monkeypatch.setattr(get_settings(), "ftp_write_password", "w-pass")
    ftp.connect()
    assert seen == [("reader", "r-pass")]


def test_half_a_write_login_is_ignored(seen, monkeypatch):
    monkeypatch.setattr(get_settings(), "ftp_write_user", "writer")  # password missing
    ftp.connect_upload()
    assert seen == [("reader", "r-pass")]


def test_local_upload_dir_wins_over_the_write_login(seen, monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "ftp_upload_dir", str(tmp_path))
    monkeypatch.setattr(get_settings(), "ftp_write_user", "writer")
    monkeypatch.setattr(get_settings(), "ftp_write_password", "w-pass")
    assert isinstance(ftp.connect_upload(), ftp.LocalDirRemote)
    assert seen == []
