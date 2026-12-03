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
import contextvars
import ftplib
import os
import shutil
import posixpath
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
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


def preview_root() -> str | None:
    """FOOTAGE_PREVIEW_DIR, the folder footage thumbnails and previews are written to; None when unset or not
    absolute. Never "/": that would open the whole server."""
    root = clean_path(get_settings().footage_preview_dir)
    return root if root.startswith("/") and root != "/" else None


# FOOTAGE_PREVIEW_DIR is writable only inside `with preview_writes():` (the preview maker and its purge), never for
# story uploads, renames or anything else: a wrong value must not open other FTP folders to all of Samvadia
# (review, 2 Dec 2026).
_previews_allowed: contextvars.ContextVar[bool] = contextvars.ContextVar("ftp_previews_allowed", default=False)


@contextmanager
def preview_writes() -> Iterator[None]:
    token = _previews_allowed.set(True)
    try:
        yield
    finally:
        _previews_allowed.reset(token)


# Story uploads and folder renames run inside `with story_writes():`. With FTP_UPLOAD_DIR set (testing) they go to that
# local folder (connect_upload), laid out as the FTP; any folder in it is writable there, only inside the block
# (LocalDirRemote keeps every path inside the folder).
_local_story_writes: contextvars.ContextVar[bool] = contextvars.ContextVar("ftp_local_story_writes", default=False)


@contextmanager
def story_writes() -> Iterator[None]:
    if not get_settings().ftp_upload_dir:
        yield
        return
    token = _local_story_writes.set(True)
    try:
        yield
    finally:
        _local_story_writes.reset(token)


def write_roots() -> list[str]:
    roots = [write_root()]
    if _previews_allowed.get() and preview_root():
        roots.append(preview_root())
    if _local_story_writes.get():  # a local test folder laid out as the FTP: district folders included
        roots.append("/")
    return roots


def _inside(root: str, target: str, strict: bool) -> bool:
    if target == root:
        return not strict
    return root == "/" or target.startswith(root + "/")


def is_writable(path: str, strict: bool = False) -> bool:
    """True when path is FTP_WRITE_ROOT or FOOTAGE_PREVIEW_DIR, or inside one of them (strict: only strictly inside,
    for put, rename and delete, so a root itself can never be renamed away or removed). Case-sensitive, after
    resolving . and ..: on a case-sensitive server /vartamaan_dnd would be another folder."""
    target = clean_path(path)
    if not target.startswith("/"):
        return False
    return any(_inside(root, target, strict) for root in write_roots())


def check_writable(*paths: str, strict: bool = False) -> None:
    for path in paths:
        if not is_writable(path, strict):
            if clean_path(path) in write_roots():
                raise FtpWriteRefused(f"Refused: {path!r} is a write root itself; it is never written over, "
                                      "renamed or deleted.")
            raise FtpWriteRefused(f"Refused: {path!r} is outside FTP_WRITE_ROOT {write_root()!r}; "
                                  "Samvadia only reads there.")


def _above_root(path: str) -> bool:
    """A parent of a write root (and not inside another one): it must already exist, and we never create it."""
    target = clean_path(path)
    if any(_inside(root, target, False) for root in write_roots()):
        return False
    return any(root != "/" and root.startswith(target.rstrip("/") + "/") for root in write_roots())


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


class LocalDirRemote:
    """The Remote calls on a local folder laid out as the FTP (FTP_UPLOAD_DIR, testing): /Vartamaan_DND/SLUG/a.mp4 is
    <root>/Vartamaan_DND/SLUG/a.mp4. The same write rules apply, and no path can leave the root."""

    def __init__(self, root: str):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _local(self, path: str) -> Path:
        clean = clean_path(path)
        if not clean.startswith("/"):
            raise FtpWriteRefused(f"Refused: {path!r} is not an absolute path.")
        full = (self.root / clean.lstrip("/")).resolve()
        if full != self.root and self.root not in full.parents:
            raise FtpWriteRefused(f"Refused: {path!r} leaves the upload folder.")
        return full

    def exists(self, path: str) -> bool:
        return self._local(path).exists()

    def makedirs(self, path: str) -> None:
        check_writable(path)
        self._local(path).mkdir(parents=True, exist_ok=True)

    def listdir(self, path: str) -> list[str]:
        folder = self._local(path)
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def scan(self, path: str) -> list[Entry]:
        folder = self._local(path)
        if not folder.is_dir():
            return []
        out = []
        for p in sorted(folder.iterdir()):
            st = p.stat()
            out.append(Entry(p.name, p.is_dir(), 0 if p.is_dir() else st.st_size,
                             datetime.fromtimestamp(st.st_mtime, timezone.utc)))
        return out

    def put(self, local_path: str, remote_path: str) -> None:
        check_writable(remote_path, strict=True)
        target = self._local(remote_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local_path, target)

    def size(self, path: str) -> int | None:
        target = self._local(path)
        return target.stat().st_size if target.is_file() else None

    def rename(self, src: str, dst: str, replace: bool = False) -> None:
        check_writable(src, dst, strict=True)
        source, target = self._local(src), self._local(dst)
        if target.exists() and not replace and target != source:
            raise FileExistsError(dst)
        os.replace(source, target)

    def delete(self, path: str) -> None:
        check_writable(path, strict=True)
        self._local(path).unlink()

    def retrieve(self, path: str, local_path: str, max_bytes: int | None = None, timeout: float | None = None) -> int:
        with open(self._local(path), "rb") as src, open(local_path, "wb") as f:
            write = _limited_writer(f, max_bytes, timeout)
            while chunk := src.read(1024 * 1024):
                write(chunk)
            return f.tell()

    def close(self) -> None:
        pass


def connect_upload() -> Remote:
    """Where story files are written: the local FTP_UPLOAD_DIR when set (testing), else the FTP."""
    folder = get_settings().ftp_upload_dir.strip()
    return LocalDirRemote(folder) if folder else connect()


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
