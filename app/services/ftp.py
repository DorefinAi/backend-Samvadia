"""One interface over FTP, FTPS and SFTP; FTP_PROTOCOL picks which.

Story files are written once, straight under their final name (write_once): the newsroom FTP lets Samvadia create
folders, write new files, read sizes and append, but not read, overwrite, rename or delete (permission check, 7 Dec
2026). A transfer cut half-way is finished by appending the rest. Footage previews still use upload_verified (".part"
then rename), which needs a server that allows rename and delete.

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
import re
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from app.config import Settings, get_settings
from app.services.slug import dated


class FtpWriteRefused(PermissionError):
    """A write, rename or delete outside FTP_WRITE_ROOT."""


class BrokenCopy(IOError):
    """write_once could not make the file whole: its size is wrong and Samvadia may not remove it. The caller writes a
    fresh copy under another name and tells the desk which file to remove by hand."""

    def __init__(self, path: str, detail: str):
        super().__init__(f"{path}: {detail}")
        self.path = path


class DriveUnreachable(OSError):
    """The newsroom share (NEWSROOM_DRIVE_DIR) is not there: a save must wait for it, never go somewhere else."""


class NameTaken(FileExistsError):
    """write_once: the server refused a new file because one of that name appeared after the folder was listed."""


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
# On the real FTP, with FTP_DISTRICT_WRITES on: the story's own district top folder (Location.ftp_folder), writable for
# its upload only, inside the block. It is a root: the story's folder may be made inside it, the top folder itself is
# never made or written over.
_district_top: contextvars.ContextVar[str | None] = contextvars.ContextVar("ftp_district_top", default=None)
# The story's own folder (item.ftp_folder) while its files are written: files go straight into it, and only it and the
# folders above it may be made, so an upload never writes into a sibling day folder or another story's folder.
_story_folder: contextvars.ContextVar[str | None] = contextvars.ContextVar("ftp_story_folder", default=None)


@contextmanager
def story_writes(district_folder: str | None = None, story_folder: str | None = None) -> Iterator[None]:
    local = bool(upload_dir())
    top = _write_root_for(district_folder) if not local and get_settings().ftp_district_writes else None
    tokens = (_local_story_writes.set(local), _district_top.set(top),
              _story_folder.set(clean_path(story_folder) if story_folder else None))
    try:
        yield
    finally:
        for var, token in zip((_local_story_writes, _district_top, _story_folder), tokens):
            var.reset(token)


# One folder name as Windows allows it: no control characters, no \ / : * ? " < > |, no trailing dot or space
_FOLDER_NAME = re.compile(r'[^\x00-\x1f\\/:*?"<>|]*[^\x00-\x1f\\/:*?"<>|. ]')
# Device names Windows keeps for itself, with or without an extension (CON, NUL.txt, COM1)
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def _write_root_for(folder: str | None) -> str | None:
    """A district's top folder name as a write root ("Jaipur" -> "/Jaipur"). Anything but one plain folder name ("..",
    "Jaipur/DEC", "C:", "Jaipur ", a newline, CON) is refused (None), never cleaned into some other folder."""
    name = (folder or "").strip("/")
    if name != name.strip() or not _FOLDER_NAME.fullmatch(name) or name.split(".")[0].rstrip().upper() in _RESERVED:
        return None
    return "/" + name


def district_writes_allowed() -> bool:
    """Story files may go to the districts' own folders: the local test folder, or FTP_DISTRICT_WRITES on."""
    return bool(upload_dir()) or get_settings().ftp_district_writes


def write_roots() -> list[str]:
    roots = [write_root()]
    if _previews_allowed.get() and preview_root():
        roots.append(preview_root())
    if _local_story_writes.get():  # a local test folder laid out as the FTP: district folders included
        roots.append("/")
    if _district_top.get() and _story_folder.get():  # a district folder only ever for one story's folder in it
        roots.append(_district_top.get())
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
    story = _story_folder.get()
    if story is not None:  # a story upload: its own folder and the folders above it, files only straight inside it
        if strict and posixpath.dirname(target) != story:
            return False
        if not strict and target != story and not story.startswith(target.rstrip("/") + "/"):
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
    def append(self, local_path: str, remote_path: str, offset: int) -> None: ...  # local bytes from offset on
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
        self._binary = True  # False after a listing: ftplib sends TYPE A for NLST and MLSD

    def exists(self, path: str) -> bool:
        parent, name = posixpath.split(path.rstrip("/"))
        return name in self.listdir(parent or "/")

    def makedirs(self, path: str) -> None:
        check_writable(path)
        current = ""
        for part in clean_path(path).strip("/").split("/"):
            current += "/" + part
            if _above_root(current) or current == _district_top.get():  # a district's own folder is never made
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
        self._binary = False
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
        self._binary = False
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
        self._binary = True

    def append(self, local_path: str, remote_path: str, offset: int) -> None:
        check_writable(remote_path, strict=True)
        with open(local_path, "rb") as f:
            f.seek(offset)
            self.ftp.storbinary(f"APPE {remote_path}", f, blocksize=1024 * 1024)
        self._binary = True

    def size(self, path: str) -> int | None:
        try:
            if not self._binary:  # many servers (vsftpd, pyftpdlib) refuse SIZE in the ASCII mode a listing leaves on
                self.ftp.voidcmd("TYPE I")
                self._binary = True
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
            if _above_root(current) or current == _district_top.get():  # a district's own folder is never made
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

    def append(self, local_path: str, remote_path: str, offset: int) -> None:
        check_writable(remote_path, strict=True)
        with open(local_path, "rb") as src, self.sftp.open(remote_path, "ab") as dst:
            src.seek(offset)
            while chunk := src.read(1024 * 1024):
                dst.write(chunk)

    def size(self, path: str) -> int | None:
        try:
            return self.sftp.stat(path).st_size
        except FileNotFoundError:
            return None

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
    """The Remote calls on a local folder laid out as the FTP (FTP_UPLOAD_DIR, testing; or the newsroom share):
    /Vartamaan_DND/SLUG/a.mp4 is <root>/Vartamaan_DND/SLUG/a.mp4. The same write rules apply, and no path can leave the
    root. must_exist: inside this folder (the share's root), the root must already be there: a share that is not
    connected raises DriveUnreachable instead of reading as empty or being made on this PC's disk."""

    def __init__(self, root: str, must_exist: str | None = None):
        if must_exist is not None and not _is_dir(must_exist):
            raise DriveUnreachable(f"The newsroom drive {must_exist} is not reachable.")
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

    def append(self, local_path: str, remote_path: str, offset: int) -> None:
        check_writable(remote_path, strict=True)
        with open(local_path, "rb") as src, open(self._local(remote_path), "ab") as dst:
            src.seek(offset)
            shutil.copyfileobj(src, dst, 1024 * 1024)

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


def _is_dir(path: str) -> bool:
    try:
        return Path(path).is_dir()
    except OSError:
        return False


def upload_dir() -> str:
    """The folder story files are written to instead of the FTP, "" for the FTP: the newsroom share (or its test folder)
    with SAVE_ON_NEWSROOM_DRIVE, else FTP_UPLOAD_DIR. A test folder that would leave the share is refused."""
    s = get_settings()
    if not s.save_on_newsroom_drive:
        return s.ftp_upload_dir.strip()
    drive = s.newsroom_drive_dir.strip()
    if not drive:
        raise RuntimeError("SAVE_ON_NEWSROOM_DRIVE needs NEWSROOM_DRIVE_DIR (the newsroom share, for example A:\\).")
    test = s.save_test_folder.strip().strip("\\/")
    if not test:
        return drive
    parts = re.split(r"[\\/]+", test)
    if any(p in ("", ".", "..") or not _FOLDER_NAME.fullmatch(p) or p.split(".")[0].rstrip().upper() in _RESERVED
           for p in parts):
        raise RuntimeError(f"SAVE_TEST_FOLDER {test!r} must be plain folder names inside the newsroom drive.")
    return str(Path(drive, *parts))


def connect_upload() -> Remote:
    """Where story files are written: the newsroom share (SAVE_ON_NEWSROOM_DRIVE) or FTP_UPLOAD_DIR, else the FTP.
    The share not connected: DriveUnreachable (the caller waits and tries again)."""
    s = get_settings()
    folder = upload_dir()
    if folder:
        return LocalDirRemote(folder, must_exist=s.newsroom_drive_dir.strip() if s.save_on_newsroom_drive else None)
    if s.ftp_write_user and s.ftp_write_password:  # the write login; reads and listings keep the read login
        return connect(s.model_copy(update={"ftp_user": s.ftp_write_user, "ftp_password": s.ftp_write_password}))
    return connect(s)


def connect(s: Settings | None = None) -> Remote:
    if s is None:  # a read connection (listings, footage, previews); uploads pass their own settings
        s = get_settings()
        drive = s.newsroom_drive_dir.strip()
        if drive:
            return LocalDirRemote(drive, must_exist=drive)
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


def write_once(remote: Remote, local_path: str, remote_path: str, expected_size: int, present: bool) -> str:
    """Write a story file under its final name, never over another file, with no rename and no delete (the newsroom
    FTP allows neither). present: the name was already in the folder's listing and an earlier attempt of this same
    upload began it there (the caller records the path right before the first byte, under the folder lock). One small
    window stays open: a job that dies between recording the path and its STOR, while someone else writes that very
    name, would take their file as its own. Closing it needs RETR (to compare contents), which the newsroom refuses.
    Returns "written", "resumed" (an earlier cut-off copy was finished by appending the rest) or "already" (an earlier
    attempt finished it). BrokenCopy when the file cannot be made whole; it stays on the server.
    A server that refuses SIZE gets no size check: the upload's own 226 reply is all we have."""
    how = "written"
    if present:
        have = remote.size(remote_path)
        if have is None:
            raise BrokenCopy(remote_path, "an earlier attempt began this file and the server does not tell its size")
        if have == expected_size:
            return "already"
        if have > expected_size:
            raise BrokenCopy(remote_path, f"{have} bytes on the FTP, expected {expected_size}")
        remote.append(local_path, remote_path, have)
        how = "resumed"
    else:
        if remote.size(remote_path) is not None:  # SFTP and the local test folder would write over it silently
            raise NameTaken(remote_path)
        try:  # the server's 550 is the second guard (a file that lands after the size check, or SIZE refused)
            remote.put(local_path, remote_path)
        except ftplib.error_perm as e:
            parent, name = posixpath.split(remote_path)
            # Case-insensitive, as the newsroom's Windows server is: Photo.jpg there refuses photo.jpg
            if str(e)[:3] == "550" and name.lower() in {n.lower() for n in remote.listdir(parent)}:
                raise NameTaken(remote_path) from e  # someone else's file: never append to it, never use it
            raise
    got = remote.size(remote_path)
    if got is not None and got < expected_size:  # cut short without an error: append the rest once
        remote.append(local_path, remote_path, got)
        how = "resumed"
        got = remote.size(remote_path)
    if got is not None and got != expected_size:
        raise BrokenCopy(remote_path, f"{got} bytes on the FTP, expected {expected_size}")
    return how


def folder_for(slug: str) -> str:
    """Samvadia's own folder for a slug: FTP_BASE_DIR/<slug>, which must sit inside FTP_WRITE_ROOT."""
    folder = posixpath.join(get_settings().ftp_base_dir, slug)
    check_writable(folder)
    return folder


FILE_NAME_ALLOWANCE = 40  # a saved file's name, as the path check counts it (generated names are about 30)


def disk_path_length(folder: str) -> int:
    """How long the full Windows path of a file saved in this FTP folder is: FTP_DISK_ROOT, the folder, and a file name
    of FILE_NAME_ALLOWANCE characters (D:\\SamvadiaFTP\\<District>\\<Month>\\<DDMMYY>\\<SLUG>\\<file>)."""
    root = get_settings().ftp_disk_root.rstrip("\\/")
    return len(root) + len(clean_path("/" + folder.lstrip("/"))) + 1 + FILE_NAME_ALLOWANCE


def likely_folder(district_folder: str | None, slug: str, any_of: list[str] | None = None) -> str:
    """Where the upload will most likely save a story, before it has a folder (for the path check when the slug is
    built, while the desk can still change it): the district's day folder when district folders are written (the
    longest month name, a DDMMYY day; app/services/save_place.py names them), else FTP_BASE_DIR/<slug>.
    any_of: the story has no district yet but may get any of these (picked at Approve, DISTRICT_AT_APPROVE): the
    longest one is measured, the worst case."""
    writes = bool(get_settings().ftp_host) and district_writes_allowed()
    if not district_folder and any_of and writes:
        roots = [r for r in (_write_root_for(f) for f in any_of) if r]
        district_folder = max(roots, key=len, default="").strip("/") or None
    root = _write_root_for(district_folder) if district_folder and writes else None
    if root:
        return posixpath.join(root, "SEPTEMBER", "DDMMYY", slug)
    return posixpath.join(get_settings().ftp_base_dir, dated(slug, "DDMMYY"))


def path_too_long(folder: str, frozen: bool = False) -> str | None:
    """The desk's note when files saved in this folder would pass FTP_PATH_MAX characters, else None. frozen: the
    story is approved, so its slug can no longer change."""
    length, most = disk_path_length(folder), get_settings().ftp_path_max
    if length <= most:
        return None
    fix = ("The story is approved, so its slug cannot change: an admin saves these files by hand." if frozen
           else "Type a shorter slug.")
    return f"The FTP path would be {length} characters ({folder}/<file>); at most {most} can be saved. {fix} " \
           "Nothing was saved."
