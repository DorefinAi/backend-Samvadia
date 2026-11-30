"""One interface over FTP, FTPS and SFTP; FTP_PROTOCOL picks which.

Uploads go to "<name>.part" first and are renamed only after the size matches,
so nobody on the newsroom side ever opens a half-written file.

FTP servers differ (IIS, Pure-FTPd, vsftpd, FileZilla): some refuse SIZE, some answer MKD on an
existing folder with 521 or 553 instead of 550, some need OPTS UTF8 ON before Hindi names work.

Read-only outside FTP_WRITE_ROOT: the newsroom FTP holds every district's footage. Every remote refuses
makedirs for a path that is not FTP_WRITE_ROOT or below it, and put, rename and delete for a path that is not
strictly below it (the root itself is never moved or removed), whatever called it (FtpWriteRefused).
A rename never replaces an existing target (FileExistsError) unless the caller says so (upload_verified's
.part -> final step). Listing and reading (retrieve: RETR / SFTP read) work everywhere.
"""
import base64
import ftplib
import posixpath
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from app.config import Settings, get_settings


class FtpWriteRefused(PermissionError):
    """A write, rename or delete outside FTP_WRITE_ROOT."""


class TooBig(IOError):
    """retrieve() stopped: the file is bigger than the caller's max_bytes. The connection is unusable afterwards
    (the transfer was cut mid-way): close it."""


class DownloadTimeout(Exception):
    """retrieve() stopped: the whole transfer took longer than the caller's timeout (the socket's own timeout only
    covers one stalled read). Not an OSError on purpose: a file this slow is the file's problem, not a blip. The
    connection is unusable afterwards: close it."""


def _limited_writer(f, max_bytes: int | None, timeout: float | None = None):
    written = 0
    deadline = time.monotonic() + timeout if timeout else None

    def write(chunk: bytes) -> None:
        nonlocal written
        written += len(chunk)
        if max_bytes is not None and written > max_bytes:
            raise TooBig(f"over {max_bytes} bytes")
        if deadline is not None and time.monotonic() > deadline:
            raise DownloadTimeout(f"took longer than {timeout:.0f} s")
        f.write(chunk)
    return write


@dataclass
class Entry:
    name: str
    is_dir: bool
    size: int = 0
    modified: datetime | None = None


def clean_path(path: str | None) -> str:
    """Normalised, no trailing slash ("/" stays "/"). Relative paths stay relative (and are refused for writes)."""
    if not path:
        return ""
    norm = posixpath.normpath(path.replace("\\", "/"))
    if norm.startswith("//"):
        norm = "/" + norm.lstrip("/")
    return norm if norm == "/" else norm.rstrip("/")


def write_root() -> str:
    return clean_path(get_settings().ftp_write_root) or "/"


def is_writable(path: str, strict: bool = False) -> bool:
    """True when path is FTP_WRITE_ROOT or inside it (strict: only strictly inside it, for put, rename and
    delete, so the root itself can never be renamed away or removed). Case-sensitive, after resolving . and ..:
    on a case-sensitive server /vartamaan_dnd would be another folder."""
    root, target = write_root(), clean_path(path)
    if not target.startswith("/"):
        return False
    if target == root:
        return not strict
    return root == "/" or target.startswith(root + "/")


def check_writable(*paths: str, strict: bool = False) -> None:
    for path in paths:
        if not is_writable(path, strict):
            if clean_path(path) == write_root():
                raise FtpWriteRefused(f"Refused: {path!r} is FTP_WRITE_ROOT itself; it is never written over, "
                                      "renamed or deleted.")
            raise FtpWriteRefused(f"Refused: {path!r} is outside FTP_WRITE_ROOT {write_root()!r}; "
                                  "Samvadia only reads there.")


def _above_root(path: str) -> bool:
    """A parent of the write root: it must already exist, and we never create it."""
    root = write_root()
    return root != "/" and root.startswith(clean_path(path).rstrip("/") + "/")


def _mlsd_time(value: str | None) -> datetime | None:
    try:
        return datetime.strptime((value or "")[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class Remote(Protocol):
    def exists(self, path: str) -> bool: ...
    def makedirs(self, path: str) -> None: ...
    def listdir(self, path: str) -> list[str]: ...
    def scan(self, path: str) -> list[Entry]: ...  # name, dir flag, size, modified; [] when missing
    def put(self, local_path: str, remote_path: str) -> None: ...
    def size(self, path: str) -> int | None: ...  # None: the server cannot tell us
    def rename(self, src: str, dst: str, replace: bool = False) -> None: ...  # FileExistsError unless replace
    def delete(self, path: str) -> None: ...
    def retrieve(self, path: str, local_path: str, max_bytes: int | None = None,  # read only; bytes copied
                 timeout: float | None = None) -> int: ...
    def close(self) -> None: ...


class FtpRemote:
    def __init__(self, s: Settings):
        self.ftp: ftplib.FTP = ftplib.FTP_TLS() if s.ftp_protocol == "ftps" else ftplib.FTP()
        self.ftp.encoding = "utf-8"  # Hindi file names
        self.ftp.connect(s.ftp_host, s.ftp_port, timeout=60)
        self.ftp.login(s.ftp_user, s.ftp_password)
        try:
            self.ftp.sendcmd("OPTS UTF8 ON")  # Hindi file names; ftplib does not send it
        except ftplib.Error:
            pass  # servers that do not know the command already use UTF-8 or never will
        if isinstance(self.ftp, ftplib.FTP_TLS):
            self.ftp.prot_p()  # encrypt the data channel too
        self.ftp.set_pasv(s.ftp_passive)
        self.ftp.voidcmd("TYPE I")

    def exists(self, path: str) -> bool:
        parent, name = posixpath.split(path.rstrip("/"))
        return name in self.listdir(parent or "/")

    def makedirs(self, path: str) -> None:
        check_writable(path)
        current = ""
        for part in clean_path(path).strip("/").split("/"):
            current += "/" + part
            if _above_root(current):
                continue
            try:
                self.ftp.mkd(current)
            except ftplib.error_perm as e:
                if str(e)[:3] not in ("550", "521", "553"):  # "already exists", by server
                    raise
                try:
                    self.ftp.cwd(current)  # the same codes also mean "not allowed": check it is a usable folder
                except ftplib.error_perm:
                    raise e from None

    def listdir(self, path: str) -> list[str]:
        try:
            return [posixpath.basename(n) for n in self.ftp.nlst(path)]
        except (ftplib.error_perm, ftplib.error_temp) as e:
            if str(e)[:3] in ("550", "450"):  # empty or missing folder (450 on vsftpd and IIS)
                return []
            raise

    def scan(self, path: str) -> list[Entry]:
        """MLSD (type, size, modify). A server without MLSD gets names only, each probed with CWD."""
        try:
            self.ftp.cwd(path)
        except ftplib.error_perm:
            return []
        try:
            rows = list(self.ftp.mlsd("", facts=["type", "size", "modify"]))
        except ftplib.error_perm as e:
            if str(e)[:3] in ("550", "450"):
                return []
            return self._scan_without_mlsd(path)
        return [Entry(n, f.get("type") == "dir", int(f.get("size") or 0), _mlsd_time(f.get("modify")))
                for n, f in rows if n not in (".", "..") and f.get("type") in ("dir", "file")]

    def _scan_without_mlsd(self, path: str) -> list[Entry]:
        out = []
        for name in self.listdir(path):
            full = posixpath.join(path, name)
            try:
                self.ftp.cwd(full)
                out.append(Entry(name, True))
            except ftplib.error_perm:
                out.append(Entry(name, False, self.size(full) or 0))
        return out

    def put(self, local_path: str, remote_path: str) -> None:
        check_writable(remote_path, strict=True)
        with open(local_path, "rb") as f:
            self.ftp.storbinary(f"STOR {remote_path}", f, blocksize=1024 * 1024)

    def size(self, path: str) -> int | None:
        try:
            got = self.ftp.size(path)
        except ftplib.error_perm:
            return None  # SIZE refused or not implemented
        return int(got) if got is not None else None

    def rename(self, src: str, dst: str, replace: bool = False) -> None:
        check_writable(src, dst, strict=True)
        if not replace and self.exists(dst):
            raise FileExistsError(f"Not renaming {src} to {dst}: {dst} already exists on the FTP server.")
        self.ftp.rename(src, dst)

    def delete(self, path: str) -> None:
        check_writable(path, strict=True)
        self.ftp.delete(path)

    def retrieve(self, path: str, local_path: str, max_bytes: int | None = None, timeout: float | None = None) -> int:
        """Copy a remote file to local_path (RETR: read only, allowed anywhere). TooBig past max_bytes,
        DownloadTimeout past timeout seconds for the whole transfer."""
        with open(local_path, "wb") as f:
            self.ftp.retrbinary(f"RETR {path}", _limited_writer(f, max_bytes, timeout), blocksize=1024 * 1024)
            return f.tell()

    def close(self) -> None:
        try:
            self.ftp.quit()
        except Exception:
            self.ftp.close()


class SftpRemote:
    def __init__(self, s: Settings):
        import paramiko

        self.ssh = paramiko.SSHClient()
        if s.sftp_host_key:
            key_type, key_b64 = s.sftp_host_key.split()[:2]
            key = paramiko.PKey.from_type_string(key_type, base64.b64decode(key_b64))
            host = s.ftp_host if s.ftp_port == 22 else f"[{s.ftp_host}]:{s.ftp_port}"
            self.ssh.get_host_keys().add(host, key_type, key)
            self.ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
        elif s.sftp_allow_any_host_key:
            self.ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        else:
            raise RuntimeError("Set SFTP_HOST_KEY (or SFTP_ALLOW_ANY_HOST_KEY=true for testing only).")
        self.ssh.connect(s.ftp_host, port=s.ftp_port, username=s.ftp_user, password=s.ftp_password, timeout=60)
        self.sftp = self.ssh.open_sftp()

    def exists(self, path: str) -> bool:
        try:
            self.sftp.stat(path)
            return True
        except FileNotFoundError:
            return False

    def makedirs(self, path: str) -> None:
        check_writable(path)
        current = ""
        for part in clean_path(path).strip("/").split("/"):
            current += "/" + part
            if _above_root(current):
                continue
            if not self.exists(current):
                self.sftp.mkdir(current)

    def listdir(self, path: str) -> list[str]:
        try:
            return self.sftp.listdir(path)
        except FileNotFoundError:
            return []

    def scan(self, path: str) -> list[Entry]:
        try:
            rows = self.sftp.listdir_attr(path)
        except FileNotFoundError:
            return []
        return [Entry(a.filename, stat.S_ISDIR(a.st_mode or 0), int(a.st_size or 0),
                      datetime.fromtimestamp(a.st_mtime, timezone.utc) if a.st_mtime else None) for a in rows]

    def put(self, local_path: str, remote_path: str) -> None:
        check_writable(remote_path, strict=True)
        self.sftp.put(local_path, remote_path)

    def size(self, path: str) -> int | None:
        return self.sftp.stat(path).st_size

    def rename(self, src: str, dst: str, replace: bool = False) -> None:
        check_writable(src, dst, strict=True)
        if not replace and self.exists(dst):  # posix_rename would silently replace it
            raise FileExistsError(f"Not renaming {src} to {dst}: {dst} already exists on the SFTP server.")
        self.sftp.posix_rename(src, dst)

    def delete(self, path: str) -> None:
        check_writable(path, strict=True)
        self.sftp.remove(path)

    def retrieve(self, path: str, local_path: str, max_bytes: int | None = None, timeout: float | None = None) -> int:
        """Copy a remote file to local_path (read only, allowed anywhere). TooBig past max_bytes, DownloadTimeout
        past timeout seconds for the whole transfer."""
        with self.sftp.open(path, "rb") as src, open(local_path, "wb") as f:
            src.prefetch()
            write = _limited_writer(f, max_bytes, timeout)
            while chunk := src.read(1024 * 1024):
                write(chunk)
            return f.tell()

    def close(self) -> None:
        self.sftp.close()
        self.ssh.close()


def connect() -> Remote:
    s = get_settings()
    if s.ftp_protocol == "sftp":
        return SftpRemote(s)
    if s.ftp_protocol in ("ftp", "ftps"):
        return FtpRemote(s)
    raise RuntimeError(f"Unknown FTP_PROTOCOL {s.ftp_protocol!r}; use ftp, ftps or sftp.")


def upload_verified(remote: Remote, local_path: str, remote_path: str, expected_size: int) -> None:
    """Upload as .part, compare sizes, then rename into place. Raises if the sizes differ.

    A server that refuses SIZE gets no size check; the upload's own 226 reply is all we have.
    On any failure the .part is removed, so a retry or a person never finds a half file."""
    part = remote_path + ".part"
    try:
        remote.put(local_path, part)
        got = remote.size(part)
        if got is not None and got != expected_size:
            raise IOError(f"Size check failed for {remote_path}: FTP has {got} bytes, expected {expected_size}.")
        remote.rename(part, remote_path, replace=True)  # our own file: a retry replaces its earlier copy
    except Exception:
        try:
            remote.delete(part)
        except Exception:
            pass  # the connection may be gone; the next upload overwrites the .part
        raise


def folder_for(slug: str) -> str:
    """Samvadia's own folder for a slug: FTP_BASE_DIR/<slug>, which must sit inside FTP_WRITE_ROOT."""
    folder = posixpath.join(get_settings().ftp_base_dir, slug)
    check_writable(folder)
    return folder
