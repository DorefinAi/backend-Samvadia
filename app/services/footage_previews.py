"""Thumbnails and 480p previews of a story's FTP footage (the reporter's own files on the newsroom FTP), so the desk
can click and play them like WhatsApp media.

One row per FTP file in footage_previews, keyed by the file's identity:

    key = sha1(f"{full FTP path}|{size}|{modified}")[:20]

so two items pointing at the same folder share the work, and a re-check never redoes a file whose path, size and
modified time did not change. Derived files are made with the same code as WhatsApp/Outlook media (previews.make)
and kept, by FOOTAGE_PREVIEW_STORE:
  ftp      (default; owner, 2 Dec 2026: not Supabase, and every system that reads the FTP can use them) on the
           newsroom FTP as FOOTAGE_PREVIEW_DIR/<key>_thumb.jpg and <key>_preview.{jpg,mp4}, the only folder outside
           FTP_WRITE_ROOT Samvadia writes to; the row's keys are "ftp:<that path>". The API serves them from a local
           copy (FOOTAGE_PREVIEW_CACHE_DIR), fetched from the FTP on the first view; the maker puts its own output
           there straight away.
  storage  Storage, under previews/footage/<key>/thumb.jpg and preview.{jpg,mp4}.

    queue()    called where an item's footage is written (footage_scan, the desk's recheck, the by-hand PUT): marks
               the image/video files that need work as pending and queues the footage_previews job
    run()      the job, on the "previews" queue, which runs in its own worker (Render vartmaan-previews) so a
               transcode never holds up intake: one file at a time, RETR to a temp file (the reporter's files are
               only read), make, store, commit, SSE footage.preview {item_id, done, total, expired}
    failed()   the job's on_failure: the item's files still pending are marked failed, so no spinner turns forever
    annotate() the preview fields of footage_out(), from one batched query
    purge()    with purge_previews: clips past preview_expires_at, thumbnails THUMB_KEEP_DAYS after made_at

Per file, by cause:
  - too big (FOOTAGE_DOWNLOAD_MAX_MB, listed or found while reading)   skipped
  - the FTP refuses the file (550...), a download over FOOTAGE_DOWNLOAD_TIMEOUT_SECONDS, Pillow/ffmpeg cannot read
    it, Storage refuses the upload                                     failed, with the error; tried again only when
                                                                       the desk re-checks or re-picks (RETRY_AFTER)
  - the FTP cannot be reached or drops the transfer (login refused, socket errors, timeouts, 4xx, SSH errors)
                                                                       stays pending; the job retries every 5 min
                                                                       (RetryLater, no attempt used) for
                                                                       FOOTAGE_PREVIEW_RETRY_HOURS, then failed()
None of it touches the item's footage status.
"""
import ftplib
import hashlib
import logging
import os
import posixpath
import re
import shutil
import socket
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.events import emit
from app.models import FootagePreview, Item
from app.services import ftp, previews, storage

log = logging.getLogger("footage_previews")

JOB = "footage_previews"
ACTIVE = ("found", "manual")  # footage states whose files are the item's own
RETRY_AFTER = timedelta(minutes=10)  # a failed file is tried again on the desk's next re-check, not sooner
FTP_DOWN_RETRY_SECONDS = 300
PURGE_BATCH = 500
KEY_RE = re.compile(r"[0-9a-f]{20}")
_FINAL = ("done", "failed", "skipped")

# By extension: cameras write .MTS/.MXF that mimetypes does not know. HEIC is left out (Pillow cannot read it).
VIDEO_EXT = {"mp4", "mov", "m4v", "mkv", "avi", "mts", "m2ts", "ts", "3gp", "wmv", "mpg", "mpeg", "webm", "mxf",
             "flv", "vob", "dv"}
IMAGE_EXT = {"jpg", "jpeg", "png", "webp", "gif", "bmp", "tif", "tiff"}


def _transient_errors() -> tuple[type[BaseException], ...]:
    """Network trouble while reading: the server or the line, not the file. OSError covers socket errors and
    timeouts (and ftp.TooBig, which is checked first)."""
    errors: tuple[type[BaseException], ...] = (OSError, EOFError, ftplib.error_temp)
    try:
        import paramiko
        errors += (paramiko.SSHException,)
    except ImportError:
        pass
    return errors


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- which files ---------------------------------------------------------------------------------------------

def file_kind(name: str) -> str:
    ext = posixpath.splitext(name or "")[1].lower().lstrip(".")
    return "video" if ext in VIDEO_EXT else "image" if ext in IMAGE_EXT else "other"


def file_key(path: str, size: int | None, modified: str | None) -> str:
    """The identity of one FTP file: the same path, size and modified time give the same key."""
    return hashlib.sha1(f"{path}|{size}|{modified or ''}".encode("utf-8")).hexdigest()[:20]


def safe_name(name: str) -> bool:
    """A name as footage.list_files writes it: a file, or one subfolder and a file ("sub/clip.mp4"). Never empty,
    ".", "..", an absolute path or a backslash: the FTP listing is the reporter's text."""
    if not name or "\\" in name or "\x00" in name:
        return False
    parts = name.split("/")
    return len(parts) <= 2 and all(p not in ("", ".", "..") for p in parts)


def full_path(item: "Item | Picked", name: str) -> str | None:
    """The FTP path of one of the item's footage files, or None for a name that is not safe_name. A desk pick of a
    single file stores the file itself as footage_path (and its name as the only file); otherwise footage_path is
    the folder the names are in."""
    if not safe_name(name):
        return None
    base = ftp.clean_path(item.footage_path or "")
    files = item.footage_files or []
    if item.footage_status == "manual" and len(files) == 1 and posixpath.basename(base) == name:
        return base
    return posixpath.join(base or "/", name)


@dataclass(frozen=True)
class Picked:
    """A folder or file picked for a story that does not exist yet (New story): read like an item's hand-picked footage."""
    footage_path: str
    footage_files: list
    footage_status: str = "manual"
    id: None = None


@dataclass(frozen=True)
class FootageFile:
    name: str
    path: str
    size: int | None
    modified: str | None
    kind: str
    key: str
    wanted: bool  # an image/video within FOOTAGE_PREVIEW_MAX_FILES: it gets a thumbnail


def files_of(item: Item | Picked) -> list[FootageFile]:
    """Every footage file of the item, in footage_files order, with its key and kind (unsafe names left out)."""
    if item.footage_status not in ACTIVE or not item.footage_path:
        return []
    limit, taken, out = get_settings().footage_preview_max_files, 0, []
    for f in item.footage_files or []:
        if not isinstance(f, dict) or not f.get("name"):
            continue
        name = str(f["name"])
        path = full_path(item, name)
        if path is None:
            continue
        kind = file_kind(name)
        wanted = kind != "other" and taken < limit
        taken += wanted
        out.append(FootageFile(name, path, f.get("size"), f.get("modified"), kind,
                               file_key(path, f.get("size"), f.get("modified")), wanted))
    return out


def rows_for(db: Session, items: list[Item | Picked]) -> dict[str, FootagePreview]:
    """The footage_previews rows of these items' files: one query for a page of items."""
    keys = {f.key for item in items for f in files_of(item) if f.wanted}
    if not keys:
        return {}
    return {r.key: r for r in db.scalars(select(FootagePreview).where(FootagePreview.key.in_(keys)))}


def preview_live(row: FootagePreview | None, at: datetime | None = None) -> bool:
    return bool(row and row.preview_key and row.preview_expires_at and row.preview_expires_at > (at or _now()))


def _expired(row: FootagePreview, at: datetime) -> bool:
    """Made once, and what was made has passed its keep time: the clip (PREVIEW_KEEP_DAYS) or the thumbnail
    (THUMB_KEEP_DAYS). A video too big for a clip never had one, so it is not expired for lacking it."""
    if row.state != "done":
        return False
    clip_gone = row.preview_expires_at is not None and (row.preview_key is None or row.preview_expires_at <= at)
    return clip_gone or row.thumb_key is None


def preview_state(row: FootagePreview | None, at: datetime | None = None) -> str | None:
    """pending | done | failed | skipped | expired (done, but the clip or thumbnail has gone) | None (no row)."""
    if row is None:
        return None
    return "expired" if _expired(row, at or _now()) else row.state


def progress(files: list[FootageFile], rows: dict[str, FootagePreview], at: datetime | None = None) -> dict:
    """done: wanted files whose work is over (done, failed, skipped or expired); total: the wanted files;
    expired: those whose clip or thumbnail has gone (a desk re-check makes them again)."""
    at = at or _now()
    states = [preview_state(rows.get(f.key), at) for f in files if f.wanted]
    return {"done": sum(1 for s in states if s in (*_FINAL, "expired")), "total": len(states),
            "expired": states.count("expired")}


def annotate(out: dict, item: Item | Picked, rows: dict[str, FootagePreview]) -> dict:
    """Add the preview fields to footage_out(item): each file gains key, kind, width, height, duration_seconds,
    thumb_url, preview_url and preview_state; the footage gains previews {done, total, expired}."""
    at = _now()
    files = files_of(item)
    by_name = {f.name: f for f in files}
    decorated = []
    for entry in out["files"]:
        f = by_name.get(entry.get("name")) if isinstance(entry, dict) else None
        if f is None:
            decorated.append(entry)
            continue
        row = rows.get(f.key) if f.wanted else None
        base = f"/items/{item.id}/footage/{f.key}" if item.id else f"/media/footage/{f.key}"
        decorated.append({
            **entry, "key": f.key, "kind": f.kind,
            "width": row.width if row else None, "height": row.height if row else None,
            "duration_seconds": row.duration_seconds if row else None,
            "thumb_url": f"{base}/thumb" if row is not None and row.thumb_key else None,
            "preview_url": f"{base}/preview" if preview_live(row, at) else None,
            "preview_state": preview_state(row, at),
        })
    out["files"] = decorated
    out["previews"] = progress(files, rows, at)
    return out


def owns(item: Item, key: str) -> bool:
    """The key is one of the item's current footage files (the endpoints serve nothing else)."""
    return bool(KEY_RE.fullmatch(key or "")) and any(f.key == key for f in files_of(item))


# --- queueing --------------------------------------------------------------------------------------------------

def _download_limit() -> int:
    return get_settings().footage_download_max_mb * 1024 * 1024


def _redo(row: FootagePreview, at: datetime) -> bool:
    """On the desk's re-check: a failed file (not tried in the last RETRY_AFTER), a file skipped as too big that
    the limit now allows, and a done file whose thumbnail or clip has expired."""
    if row.state == "failed":
        return row.made_at is None or row.made_at <= at - RETRY_AFTER
    if row.state == "skipped":
        return (row.size or 0) <= _download_limit()
    return _expired(row, at)


PICKED_AT_ONCE = 6  # folders picked in New story waiting for previews: they never pile up in front of the stories' own


def _picked_waiting(db: Session, but: str) -> int:
    """Picked folders whose job is still to do, this one left out."""
    from app.models import Job

    return db.scalar(select(func.count()).select_from(Job).where(
        Job.type == JOB, Job.status.in_(("pending", "running")), Job.dedupe_key.like(f"{JOB}:picked:%"),
        Job.dedupe_key != but)) or 0


def queue(db: Session, item: Item | Picked, *, refresh: bool = False) -> int:
    """Mark the item's wanted files that need work as pending and queue the job, in the caller's transaction.
    New or changed files (a new key) always; refresh (the desk's re-check or pick) also redoes failed and expired
    ones. Returns how many files are pending. An unchanged, finished list queues nothing."""
    files = [f for f in files_of(item) if f.wanted]
    if not files:
        return 0
    at = _now()
    rows = {r.key: r for r in db.scalars(select(FootagePreview).where(
        FootagePreview.key.in_([f.key for f in files])))}
    new = [f for f in files if f.key not in rows]
    redo = [k for k, r in rows.items() if refresh and _redo(r, at)]
    pending = sorted({f.key for f in new} | set(redo) | {k for k, r in rows.items() if r.state == "pending"})
    if not pending:
        return 0
    if item.id:
        # The dedupe key names the pending set: a job already running for this item may have read the list before the
        # new files came, so a new set gets its own run (the per-file lock keeps the two from doing a file twice)
        named, payload = [str(item.id), *pending], {"item_id": str(item.id)}
    else:
        # The whole set: New story asks again while the job runs, and what is left shrinks each time
        names = {f.name for f in files}
        named = ["picked", *sorted(f.key for f in files)]
        payload = {"path": item.footage_path, "files": [e for e in item.footage_files if e.get("name") in names]}
    dedupe = f"{JOB}:{named[0]}:{hashlib.sha1(','.join(named[1:]).encode()).hexdigest()[:12]}"
    if new:
        db.execute(insert(FootagePreview).values([
            {"key": f.key, "path": f.path, "size": f.size, "modified": f.modified, "kind": f.kind, "state": "pending"}
            for f in new]).on_conflict_do_nothing(index_elements=["key"]))
    if redo:  # created_at: when the row was (re)queued, so purge() never drops a file just queued again
        db.execute(update(FootagePreview).where(FootagePreview.key.in_(redo))
                   .values(state="pending", error=None, created_at=func.now())
                   .execution_options(synchronize_session="fetch"))
    from app.jobs import enqueue  # late: keeps this module light for serialize

    if not item.id and _picked_waiting(db, dedupe) >= PICKED_AT_ONCE:
        return len(pending)  # still pending: New story asks again, and so does the story's own job once it is sent
    enqueue(db, JOB, payload, dedupe_key=dedupe)
    return len(pending)


# --- the job ---------------------------------------------------------------------------------------------------

class NoConnection(ConnectionError):
    """The FTP server could not be reached, or dropped the transfer: the file stays pending and the job is
    retried, rather than the file (or every file of the item) being marked failed."""


class _Remote:
    """The FTP connection, opened for the first download and dropped after a failed call (a transfer cut mid-way
    leaves the control connection out of step). It reads the reporter's files and writes only FOOTAGE_PREVIEW_DIR
    (ftp.check_writable refuses anything else)."""

    def __init__(self):
        self.remote: ftp.Remote | None = None
        self.made_dir = False

    def _connected(self) -> ftp.Remote:
        if self.remote is None:
            try:
                self.remote = ftp.connect()
            except Exception as e:
                raise NoConnection(f"FTP login failed: {type(e).__name__}: {e}") from e
        return self.remote

    def retrieve(self, path: str, local: str, max_bytes: int, timeout: float) -> int:
        remote = self._connected()
        try:
            return remote.retrieve(path, local, max_bytes, timeout)
        except Exception:
            self.close()
            raise

    def put(self, local: str, path: str) -> None:
        size = os.path.getsize(local)  # a local problem, raised before the FTP is touched: this file fails
        remote = self._connected()
        try:
            with ftp.preview_writes():  # the preview folder is writable here only
                if not self.made_dir:
                    remote.makedirs(posixpath.dirname(path))
                    self.made_dir = True
                ftp.upload_verified(remote, local, path, size)
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        remote, self.remote = self.remote, None
        self.made_dir = False
        if remote is not None:
            try:
                remote.close()
            except Exception:
                log.debug("closing the FTP connection failed", exc_info=True)


@contextmanager
def _file_lock(key: str) -> Iterator[bool]:
    """True when this worker may make the file now; False when another job is making it. Held on its own
    autocommit connection, so the job's session can commit after every file."""
    from app.db import engine

    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        got = bool(conn.scalar(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": f"footage_preview:{key}"}))
        try:
            yield got
        finally:
            if got:
                try:
                    conn.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": f"footage_preview:{key}"})
                except Exception as e:  # never hand back to the pool a connection that may still hold the lock
                    log.warning("footage preview unlock failed, dropping the connection: %s", e)
                    conn.invalidate()


def _ext(name: str) -> str:
    ext = posixpath.splitext(name)[1].lower().lstrip(".")
    return "." + ext if re.fullmatch(r"[a-z0-9]{1,5}", ext) else ""


def _nothing_made(kind: str) -> str:
    if kind == "video" and previews._tool(get_settings().ffmpeg_path) is None:
        return "make: ffmpeg not found (FFMPEG_PATH)"
    return "make: nothing could be made from this file"


def _too_big(row: FootagePreview) -> None:
    row.state = "skipped"
    row.error = f"over FOOTAGE_DOWNLOAD_MAX_MB ({get_settings().footage_download_max_mb} MB)"


def _make_one(row: FootagePreview, f: FootageFile, remote: _Remote, workdir: str) -> None:
    """Download, make, store and record one file. A problem with the file is recorded on the row (failed or
    skipped); a problem with the server raises NoConnection and leaves the row as it was (pending)."""
    from app.jobs import heartbeat

    s = get_settings()
    if f.kind == "video" and (f.size or 0) > _download_limit():
        row.made_at = _now()
        _too_big(row)
        return
    local = os.path.join(workdir, f.key + _ext(f.name))  # never the remote name: it is the reporter's text
    out_dir = os.path.join(workdir, f.key)
    try:
        os.makedirs(out_dir, exist_ok=True)
        try:
            size = remote.retrieve(f.path, local, _download_limit(), s.footage_download_timeout_seconds)
        except ftp.TooBig:  # an IOError: before the transient check
            row.made_at = _now()
            _too_big(row)
            return
        except NoConnection:
            raise
        except _transient_errors() as e:
            raise NoConnection(f"download of {f.path} interrupted: {previews.describe(e)}") from e
        except Exception as e:  # error_perm (550: not there, no access), DownloadTimeout, a bad reply
            row.made_at = _now()
            row.state, row.error = "failed", f"download: {previews.describe(e)}"[:500]
            return
        heartbeat()  # the download may have taken minutes; the transcode may take minutes more
        row.made_at = _now()
        try:
            out = previews.make(local, out_dir, f.kind, size)
        except Exception as e:  # make() records its own step errors; anything else is a bug worth naming
            row.state, row.error = "failed", f"make: {previews.describe(e)}"[:500]
            return
        heartbeat()
        thumb, preview = _store(f.key, out, remote)  # store failures land in out.errors
        row.width, row.height, row.duration_seconds = out.width, out.height, out.duration_seconds
        row.thumb_key = thumb or row.thumb_key
        if preview:
            row.preview_key, row.preview_expires_at = preview, _now() + timedelta(days=s.preview_keep_days)
        if thumb or preview:
            row.state, row.error = "done", "; ".join(out.errors)[:500] or None
        else:
            row.state, row.error = "failed", ("; ".join(out.errors) or _nothing_made(f.kind))[:500]
    finally:
        try:
            os.remove(local)
        except OSError:
            pass  # never there (skipped, refused) or already gone; the workdir goes at the end of the run anyway
        shutil.rmtree(out_dir, ignore_errors=True)
        if row.state == "failed":
            log.warning("footage preview of %s failed: %s", f.path, row.error)


# --- where the made files are kept ---------------------------------------------------------------------------

FTP_PREFIX = "ftp:"
_CACHE_NAME = re.compile(r"[0-9a-f]{20}_(?:thumb\.jpg|preview\.(?:jpg|mp4))")


def on_ftp() -> bool:
    return get_settings().footage_preview_store == "ftp"


def ftp_path(key: str, what: str) -> str:
    """FOOTAGE_PREVIEW_DIR/<file key>_<what>, what = thumb.jpg / preview.jpg / preview.mp4."""
    root = ftp.preview_root()
    if root is None:
        raise ftp.FtpWriteRefused("FOOTAGE_PREVIEW_DIR is not set: nowhere on the FTP to keep previews")
    return posixpath.join(root, f"{key}_{what}")


def _ftp_put(key: str, what: str, path: str | None, remote: _Remote, errors: list[str]) -> str | None:
    if not path:
        return None
    target = what
    try:
        target = ftp_path(key, what)
        remote.put(path, target)
    except ftp.FtpWriteRefused as e:  # a PermissionError, so before the network errors: a setup problem, not a blip
        log.warning("storing %s on the FTP refused: %s", target, e)
        errors.append(f"store: {e}")
        return None
    except Exception as e:
        if line_down(e):  # the FTP went away: the file stays pending and the job retries
            raise NoConnection(f"upload of {target} interrupted: {previews.describe(e)}") from e
        # refused (550, 452 no space, a size mismatch, a local file gone): this file fails, nothing loops for hours
        log.warning("storing %s on the FTP failed: %s", target, previews.describe(e))
        errors.append(f"store: {previews.describe(e)}")
        return None
    if get_settings().footage_preview_cache_on_make:  # only where the API serves from this disk
        try:  # the API serves this copy until the cache drops it; a failure only means one FTP read later
            _cache_put(path, posixpath.basename(target))
        except OSError as e:
            log.debug("could not cache %s: %s", target, e)
    return FTP_PREFIX + target


def line_down(e: BaseException) -> bool:
    """The connection to the FTP failed (worth waiting for), as opposed to the FTP refusing this file or a local
    problem. 452 (no space) is a 4xx reply but not a blip; a disk or permission error on this machine is not the line
    either (review, 2 Dec 2026)."""
    if isinstance(e, ftp.FtpWriteRefused):
        return False
    if isinstance(e, ftplib.error_temp):
        return not str(e).startswith("452")
    line = (ConnectionError, TimeoutError, EOFError, socket.gaierror, ftplib.error_reply, ftplib.error_proto)
    if isinstance(e, line):
        return True
    try:
        import paramiko
        return isinstance(e, paramiko.SSHException)
    except ImportError:
        return False


def _store(key: str, out: "previews.Derived", remote: _Remote) -> tuple[str | None, str | None]:
    """(thumb key, preview key) of what make() produced, kept where FOOTAGE_PREVIEW_STORE says."""
    if not on_ftp():
        return previews.store(f"footage/{key}", out)
    thumb = _ftp_put(key, "thumb.jpg", out.thumb_path, remote, out.errors)
    preview = None
    if out.preview_path:
        preview = _ftp_put(key, "preview." + out.preview_path.rsplit(".", 1)[-1], out.preview_path, remote,
                           out.errors)
    return thumb, preview


def _cache_dir() -> Path:
    return Path(get_settings().footage_preview_cache_dir)


def _cache_file(name: str) -> Path:
    if not _CACHE_NAME.fullmatch(name):
        raise ValueError(f"not a footage preview file name: {name!r}")
    return _cache_dir() / name


def _cache_put(src: str, name: str) -> None:
    dest = _cache_file(name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)  # a half copy (disk full) never stays behind
    _prune_cache(keep=dest)


def _prune_cache(keep: Path | None = None) -> None:
    """Files not served or made for FOOTAGE_PREVIEW_CACHE_DAYS go, then the oldest until the cache is under
    FOOTAGE_PREVIEW_CACHE_MB; never `keep`, the file about to be served."""
    s = get_settings()
    limit = s.footage_preview_cache_mb * 1024 * 1024
    too_old = time.time() - s.footage_preview_cache_days * 86400
    try:
        files = [(f.stat(), f) for f in _cache_dir().iterdir() if f.is_file() and _CACHE_NAME.fullmatch(f.name)]
    except OSError:
        return
    total = sum(st.st_size for st, _ in files)
    for st, f in sorted(files, key=lambda x: x[0].st_mtime):
        if keep is not None and f.name == keep.name:
            continue
        if total <= limit and st.st_mtime >= too_old:
            break
        try:
            f.unlink()
            total -= st.st_size
        except OSError:
            pass


class NotKept(LookupError):
    """The file is not on the FTP (any more)."""


def local_copy(stored_key: str) -> Path:
    """A local file for an "ftp:" key: the cached copy, or fetched from the FTP into the cache first.
    Raises NotKept when the FTP does not have it, NoConnection when the FTP cannot be reached."""
    path = ftp.clean_path(stored_key[len(FTP_PREFIX):])
    # Any folder, not only today's FOOTAGE_PREVIEW_DIR: previews made before the folder moved are still read from where
    # they are (read only; the name must be one of ours, so nothing else on the FTP can be asked for)
    if not stored_key.startswith(FTP_PREFIX) or not path.startswith("/"):
        raise NotKept(stored_key)
    name = posixpath.basename(path)
    try:
        dest = _cache_file(name)
    except ValueError:
        raise NotKept(stored_key) from None
    if _cached(dest):
        return dest
    with _fetch_lock(name), _FETCHES:  # one download per file, at most FETCH_PARALLEL at once (review, 2 Dec 2026)
        if _cached(dest):  # another request fetched it while this one waited
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}")
        try:
            remote = ftp.connect()
        except Exception as e:
            raise NoConnection(f"FTP login failed: {type(e).__name__}: {e}") from e
        try:
            remote.retrieve(path, str(tmp), None, get_settings().footage_download_timeout_seconds)
            os.replace(tmp, dest)
        except FileNotFoundError as e:
            raise NotKept(f"{path}: {e}") from e
        except ftplib.error_perm as e:
            if str(e).startswith("550"):  # not there (any more)
                raise NotKept(f"{path}: {e}") from e
            raise NoConnection(f"reading {path}: {e}") from e  # 530 / 553...: a setup problem, a 502 not a 404
        except Exception as e:
            if line_down(e):
                raise NoConnection(f"reading {path}: {previews.describe(e)}") from e
            raise
        finally:
            tmp.unlink(missing_ok=True)
            try:
                remote.close()
            except Exception:
                pass
    _prune_cache(keep=dest)
    return dest


FETCH_PARALLEL = 3  # FTP downloads the API runs at once for previews not yet on its disk
_FETCHES = threading.BoundedSemaphore(FETCH_PARALLEL)
_FETCH_LOCKS: dict[str, threading.Lock] = {}
_FETCH_LOCKS_GUARD = threading.Lock()


@contextmanager
def _fetch_lock(name: str) -> Iterator[None]:
    with _FETCH_LOCKS_GUARD:
        lock = _FETCH_LOCKS.setdefault(name, threading.Lock())
    with lock:
        yield
    with _FETCH_LOCKS_GUARD:
        if _FETCH_LOCKS.get(name) is lock and not lock.locked():
            del _FETCH_LOCKS[name]


def _cached(dest: Path) -> bool:
    if not dest.is_file():
        return False
    try:
        os.utime(dest)  # recently served stays longest
    except OSError:
        pass
    return True


def delete_kept(keys: list[str]) -> None:
    """Remove derived files wherever they are kept: "ftp:" keys from the FTP (a file already gone is fine) and the
    local copy, the rest from Storage. Raises when the FTP or Storage cannot be reached, so purge tries again."""
    on_server = [k[len(FTP_PREFIX):] for k in keys if k.startswith(FTP_PREFIX)]
    storage.delete([k for k in keys if not k.startswith(FTP_PREFIX)])
    if not on_server:
        return
    remote = ftp.connect()
    try:
        for path in on_server:
            try:
                with ftp.preview_writes():
                    remote.delete(path)
            except ftp.FtpWriteRefused as e:  # made before FOOTAGE_PREVIEW_DIR moved: forget it, never stall purge
                log.warning("old preview %s left on the FTP (outside today's preview folder): %s", path, e)
            except ftplib.error_perm as e:
                if not str(e).startswith("550"):
                    raise
            except FileNotFoundError:
                pass
            try:
                _cache_file(posixpath.basename(path)).unlink(missing_ok=True)
            except (ValueError, OSError):
                pass
    finally:
        remote.close()


def _emit(db: Session, item_id: uuid.UUID | str | None, files: list[FootageFile]) -> None:
    if item_id is None:
        return  # picked for a story not made yet: New story asks by itself
    rows = {r.key: r for r in db.scalars(select(FootagePreview).where(
        FootagePreview.key.in_([f.key for f in files if f.wanted] or [""])))}
    emit(db, "desk", "footage.preview", {"item_id": str(item_id), **progress(files, rows)})


def _ftp_down(error: NoConnection) -> Exception:
    """What the job raises when the FTP is unreachable: RetryLater (no attempt used) every
    FTP_DOWN_RETRY_SECONDS while the job is younger than FOOTAGE_PREVIEW_RETRY_HOURS, then GiveUp (failed())."""
    from app.jobs import GiveUp, RetryLater, current_job_started

    started = current_job_started() or _now()
    if _now() - started < timedelta(hours=get_settings().footage_preview_retry_hours):
        return RetryLater(FTP_DOWN_RETRY_SECONDS, f"FTP unavailable, trying again: {error}")
    return GiveUp(f"FTP unavailable for {get_settings().footage_preview_retry_hours:g} h: {error}")


def run(db: Session, item_id: uuid.UUID | str | None, picked: Picked | None = None) -> None:
    """Make the item's pending files, one at a time, each committed on its own. Re-reads the item before each
    file, so files added meanwhile are made too and a cleared pick stops the run. Stops after
    FOOTAGE_PREVIEW_JOB_SECONDS and continues as a new run (RetryLater); between and within files it refreshes the
    job's lock (jobs.heartbeat), so reset_stale never hands it to another worker while it runs."""
    from app.jobs import RetryLater, heartbeat

    started = time.monotonic()
    budget = get_settings().footage_preview_job_seconds
    remote = _Remote()
    workdir = tempfile.mkdtemp(prefix="vai-footage-")
    tried: set[str] = set()
    busy = made = 0
    item: Item | Picked | None = None
    try:
        while True:
            db.rollback()  # nothing held between files; fresh rows each time
            item = picked or db.get(Item, item_id, populate_existing=True)
            if item is None:
                return
            files = files_of(item)
            wanted = {f.key: f for f in files if f.wanted and f.key not in tried}
            if not wanted:
                break
            pending = set(db.scalars(select(FootagePreview.key).where(
                FootagePreview.key.in_(list(wanted)), FootagePreview.state == "pending")).all())
            todo = [k for k in wanted if k in pending]  # footage_files order
            if not todo:
                break
            if time.monotonic() - started > budget:
                raise RetryLater(1, f"{len(todo)} footage file(s) left after {budget} s; continuing")
            heartbeat()
            key = todo[0]
            tried.add(key)
            f = wanted[key]
            with _file_lock(key) as mine:
                if not mine:
                    busy += 1  # another item's job is making it
                    continue
                row = db.get(FootagePreview, key, with_for_update=True, populate_existing=True)
                if row is None or row.state != "pending":
                    db.rollback()
                    continue
                db.commit()  # no row lock held during the download and transcode
                try:
                    _make_one(row, f, remote, workdir)
                except NoConnection as e:
                    db.rollback()  # the row stays pending
                    raise _ftp_down(e) from e
                made += 1
                _emit(db, item_id, files)
                db.commit()
        if busy:  # come back once the other job is through, so this item's desk hears about it
            raise RetryLater(30, f"{busy} footage file(s) being made by another job")
        if not made and item is not None:
            _emit(db, item_id, files_of(item))
    finally:
        remote.close()
        shutil.rmtree(workdir, ignore_errors=True)


def failed(db: Session, item_id: uuid.UUID | str | None, error: str, picked: Picked | None = None) -> int:
    """The job's on_failure (its last attempt failed, or the FTP stayed down): the item's files still pending are
    marked failed with the reason, so the desk stops waiting. Returns how many."""
    item = picked or db.get(Item, item_id)
    if item is None:
        return 0
    files = files_of(item)
    keys = [f.key for f in files if f.wanted]
    if not keys:
        return 0
    marked = db.execute(update(FootagePreview)
                        .where(FootagePreview.key.in_(keys), FootagePreview.state == "pending")
                        .values(state="failed", error=f"job failed: {error}"[:500], made_at=func.now())
                        .execution_options(synchronize_session=False)).rowcount
    if marked:
        log.warning("footage previews of item %s: %s file(s) marked failed: %s", item_id, marked, error,
                    extra={"item_id": str(item_id)})
        _emit(db, item_id, files)
    return marked


# --- retention -------------------------------------------------------------------------------------------------

def purge(db: Session, at: datetime | None = None) -> int:
    """Clips past preview_expires_at and thumbnails THUMB_KEEP_DAYS after made_at leave Storage, and their keys are
    forgotten (preview_expires_at stays, so the desk sees "expired" and a re-check knows to redo it). Rows holding
    no file that were last queued or made more than THUMB_KEEP_DAYS ago are deleted, pending ones included (a job
    that never finished). Expired is gone: the job makes them again only when the desk re-checks or re-picks the
    footage. One batch of each per call, rows locked with SKIP LOCKED so two purges never race. Returns how many
    files were deleted."""
    at = at or _now()
    keep = timedelta(days=get_settings().thumb_keep_days)
    clips = db.scalars(select(FootagePreview).where(FootagePreview.preview_key.isnot(None),
                                                    FootagePreview.preview_expires_at <= at)
                       .order_by(FootagePreview.preview_expires_at).limit(PURGE_BATCH)
                       .with_for_update(skip_locked=True)).all()
    thumbs = db.scalars(select(FootagePreview).where(FootagePreview.thumb_key.isnot(None),
                                                     FootagePreview.made_at <= at - keep)
                        .order_by(FootagePreview.made_at).limit(PURGE_BATCH)
                        .with_for_update(skip_locked=True)).all()
    keys = [r.preview_key for r in clips] + [r.thumb_key for r in thumbs]
    delete_kept(keys)  # raises on failure: the keys stay, and the next run tries again
    for r in clips:
        r.preview_key = None
    for r in thumbs:
        r.thumb_key = None
    db.flush()
    db.execute(delete(FootagePreview).where(
        FootagePreview.thumb_key.is_(None), FootagePreview.preview_key.is_(None),
        FootagePreview.created_at <= at - keep,
        or_(FootagePreview.made_at.is_(None), FootagePreview.made_at <= at - keep)))
    return len(keys)
