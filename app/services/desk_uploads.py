"""Files the desk attaches to a story from the PC, sent in parts (owner, 19 Dec 2026).

The desk reaches this API through the Cloudflare tunnel, which takes at most 100 MB in one request, and WhatsApp-group
videos are often bigger. So the browser sends a file in PART_SIZE pieces:

    POST start              a desk_uploads row (state uploading); parts = ceil(size / PART_SIZE)
    PUT part n              PartWriter: part n on disk (exactly PART_SIZE bytes, the last one may be smaller); again = fine
    POST complete           state joining (committed), the parts joined into Storage with no row lock and no database
                            connection held, then state done with the media row
    DELETE / purge_stale    the parts deleted

The parts wait in LOCAL_STORAGE_DIR/desk-uploads/<upload id>/<n>.part, beside the local Storage folder and never inside
a Storage key (keys are items/<uuid>/<uuid>). A part is written under a temporary name and renamed, so a half-written
part (a dropped connection) is never taken for a whole one.

Disk (review, 19 Dec 2026): at most MAX_OPEN_PER_USER / MAX_OPEN open uploads and DESK_UPLOAD_OPEN_GB announced bytes
at once (429), and free space of max(2 GB, 3x the file) checked at start and at complete (507). In local Storage the
parts are joined straight into the stored file, so a file never takes more than twice its size on disk.

The hourly clean-up (app/tasks.py cleanup, purge_stale): an upload untouched for STALE_AFTER, or older than MAX_AGE
whatever it does, is cancelled and its parts deleted; a join that died (state joining for JOIN_STALE) goes back to
uploading, its half-stored file deleted, so Complete can be sent again.
"""
import logging
import math
import os
import shutil
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import DeskUpload
from app.services import storage

log = logging.getLogger("desk_uploads")

PART_SIZE = 50 * 1024 * 1024  # 50 MiB: well under the tunnel's 100 MB per request, few requests per file
STALE_AFTER = timedelta(days=1)  # since the last part
MAX_AGE = timedelta(days=2)  # since the start, whatever happened since
JOIN_STALE = timedelta(minutes=30)  # a join still "joining" this long after it began has died with its process
MAX_OPEN_PER_USER = 5
MAX_OPEN = 20
OPEN_STATES = ("uploading", "joining")
DISK_KEEP_MIN = 2 * 1024 ** 3  # always this much free, or 3x the file when that is more
CONTENT_TYPE_MAX = 100
# Photos, videos and audio, as WhatsApp groups send them (owner, 19 Dec 2026), documents, and the type each ending is stored
# with: the kind of a file decides its preview, and a browser sends "" or application/octet-stream for .mts, .amr,
# .heic. The browser's own type is used only for an ending missing here (none today).
TYPES = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif",
    "heic": "image/heic", "heif": "image/heif",
    "mp4": "video/mp4", "mov": "video/quicktime", "m4v": "video/x-m4v", "3gp": "video/3gpp",
    "mkv": "video/x-matroska", "avi": "video/x-msvideo", "webm": "video/webm", "mts": "video/mp2t",
    "mp3": "audio/mpeg", "m4a": "audio/mp4", "aac": "audio/aac", "wav": "audio/wav", "ogg": "audio/ogg",
    "opus": "audio/opus", "amr": "audio/amr",
    # Documents (owner, 22 Dec 2026): press notes and orders go out with the story like any other file. The macro types
    # (docm, xlsm, pptm), html and svg stay out; the old doc, xls and ppt can hold macros too, but press notes use them.
    "pdf": "application/pdf", "doc": "application/msword", "xls": "application/vnd.ms-excel",
    "ppt": "application/vnd.ms-powerpoint", "txt": "text/plain",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
EXTENSIONS = frozenset(TYPES)


def extension(filename: str) -> str:
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def content_type_for(filename: str, sent: str | None) -> str:
    """The type from the file's ending (TYPES). The browser's value only for an ending with no type there, and only a
    photo, video or audio type, at most CONTENT_TYPE_MAX characters."""
    known = TYPES.get(extension(filename))
    if known:
        return known
    sent = (sent or "").split(";")[0].strip().lower()[:CONTENT_TYPE_MAX]
    if sent.split("/")[0] in ("image", "video", "audio") and "/" in sent:
        return sent
    return "application/octet-stream"


def part_count(size: int) -> int:
    return max(1, math.ceil(size / PART_SIZE))


def part_length(upload: DeskUpload, n: int) -> int:
    """How many bytes part n (1-based) must have: PART_SIZE, the last one what is left."""
    return upload.part_size if n < upload.parts else upload.size_bytes - upload.part_size * (upload.parts - 1)


def root() -> Path:
    return Path(get_settings().local_storage_dir).resolve() / "desk-uploads"


def folder(upload_id: uuid.UUID | str) -> Path:
    return root() / str(uuid.UUID(str(upload_id)))  # a uuid only: never a path a client chose


def part_path(upload_id: uuid.UUID | str, n: int) -> Path:
    return folder(upload_id) / f"{int(n)}.part"


class WrongSize(Exception):
    """A part with more or fewer bytes than it must have: nothing kept."""


class PartWriter:
    """Part n of an upload, written as the request body arrives: exactly part_length bytes or WrongSize (nothing kept).
    The part goes under a temporary name and is renamed by finish(), so a dropped connection never leaves a part that
    looks whole. Sending a part again replaces it (the browser retries a part whose answer it never got)."""

    def __init__(self, upload: DeskUpload, n: int):
        self.n, self.want, self.size = n, part_length(upload, n), 0
        self.target = part_path(upload.id, n)
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.tmp = self.target.with_name(f"{n}.{uuid.uuid4().hex[:8]}.tmp")  # two retries never share a temp file
        self._f = open(self.tmp, "wb")

    def write(self, data: bytes) -> None:
        self.size += len(data)
        if self.size > self.want:
            raise WrongSize(f"Part {self.n} has more than {self.want} bytes.")
        self._f.write(data)

    def finish(self) -> None:
        if self.size != self.want:
            raise WrongSize(f"Part {self.n} has {self.size} bytes; it must have {self.want}.")
        self._f.close()
        os.replace(self.tmp, self.target)

    def close(self) -> None:
        """Always called: closes the file and drops the temporary one (after finish() it is gone already)."""
        self._f.close()
        self.tmp.unlink(missing_ok=True)


def mark_done(db: Session, upload_id: uuid.UUID, n: int) -> None:
    """Add n to parts_done in one statement: parts sent side by side never overwrite each other's number."""
    db.execute(text("UPDATE desk_uploads SET parts_done = array_append(parts_done, :n), updated_at = now() "
                    "WHERE id = :id AND NOT (:n = ANY(parts_done))"), {"id": upload_id, "n": n})


def on_disk(upload: DeskUpload) -> list[int]:
    return [n for n in range(1, upload.parts + 1) if part_path(upload.id, n).is_file()]


def missing(upload: DeskUpload) -> list[int]:
    """Parts not received, or received but gone from disk (a clean-up, a disk swap)."""
    done = set(upload.parts_done or [])
    return [n for n in range(1, upload.parts + 1) if n not in done or not part_path(upload.id, n).is_file()]


# --- limits ----------------------------------------------------------------------------------------------------

def too_many(db: Session, user_id: uuid.UUID | None, size: int) -> str | None:
    """Why a new upload of this size must wait (429), or None. The caller holds LIMIT_LOCK, so two starts at once
    cannot both take the last place."""
    open_q = select(func.count(), func.coalesce(func.sum(DeskUpload.size_bytes), 0)).where(
        DeskUpload.state.in_(OPEN_STATES))
    count, announced = db.execute(open_q).one()
    mine = db.scalar(select(func.count()).select_from(DeskUpload).where(
        DeskUpload.state.in_(OPEN_STATES), DeskUpload.created_by == user_id)) if user_id else 0
    if mine >= MAX_OPEN_PER_USER:
        return f"You are already sending {mine} files. Wait for one to finish, or cancel one."
    if count >= MAX_OPEN:
        return f"{count} files are being sent to the desk right now. Try again in a few minutes."
    cap = int(get_settings().desk_upload_open_gb * 1024 ** 3)
    if announced + size > cap:
        return (f"Files being sent now already take {announced / 1024 ** 3:.1f} GB of the "
                f"{get_settings().desk_upload_open_gb:g} GB allowed at once. Try again when they are done.")
    return None


LIMIT_LOCK = text("SELECT pg_advisory_xact_lock(hashtext('desk_uploads.start'))")


def _existing(path: Path) -> Path:
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def disk_short(size: int) -> str | None:
    """None when the parts' disk (and local Storage's, when another) keeps max(2 GB, 3x size) free; else a sentence
    for a 507."""
    keep = max(DISK_KEEP_MIN, 3 * size)
    places = {root()}
    if storage.is_local():
        places.add(Path(get_settings().local_storage_dir).resolve())
    for place in places:
        free = shutil.disk_usage(_existing(place)).free
        if free < keep:
            return (f"Not enough disk space on the desk's computer: {free / 1024 ** 3:.1f} GB free, "
                    f"{keep / 1024 ** 3:.1f} GB needed for this file. Ask an admin to free some space.")
    return None


# --- join ------------------------------------------------------------------------------------------------------

def _read_parts(upload: DeskUpload) -> Iterator[bytes]:
    for n in range(1, upload.parts + 1):
        with open(part_path(upload.id, n), "rb") as f:
            while chunk := f.read(1024 * 1024):
                yield chunk


def join(upload: DeskUpload, key: str, content_type: str) -> storage.LocalCopy:
    """The parts, in order, into Storage under key, with no database work. Returns the stored copy's size and sha256.
    Local Storage: written straight to the stored file (parts + file = twice the size, never three times). Supabase:
    through a temp file beside the parts, deleted in every case. A failure deletes what was stored. WrongSize when the
    joined file is not the size the desk announced."""
    tmp = folder(upload.id) / f"joined.{uuid.uuid4().hex[:8]}"
    try:
        if storage.is_local():
            local = _join_local(upload, key)
        else:
            local = storage.upload_chunks(key, _read_parts(upload), content_type, str(tmp))
        if local.size != upload.size_bytes:
            raise WrongSize(f"The file has {local.size} bytes; {upload.size_bytes} were announced.")
        return local
    except BaseException:
        drop_stored(key)
        raise
    finally:
        tmp.unlink(missing_ok=True)


def _join_local(upload: DeskUpload, key: str) -> storage.LocalCopy:
    import hashlib
    target = storage.local_path(key)
    target.parent.mkdir(parents=True, exist_ok=True)
    digest, size = hashlib.sha256(), 0
    with open(target, "wb") as f:
        for chunk in _read_parts(upload):
            digest.update(chunk)
            size += len(chunk)
            f.write(chunk)
    return storage.LocalCopy(str(target), size, digest.hexdigest())


def drop_stored(key: str | None) -> None:
    """Delete a half-stored or unwanted joined file; a failure is logged (the clean-up of Storage is not critical)."""
    if not key:
        return
    try:
        storage.delete([key])
    except Exception as e:  # noqa: BLE001
        log.warning("could not delete joined desk file %s: %s", key, e)


def remove_parts(upload_id: uuid.UUID | str) -> None:
    shutil.rmtree(folder(upload_id), ignore_errors=True)


# --- clean-up --------------------------------------------------------------------------------------------------

def purge_stale(db: Session, now) -> int:
    """Called by the hourly clean-up. Returns how many uploads were cancelled.
    - uploading untouched for STALE_AFTER, or started more than MAX_AGE ago (uploading or joining): cancelled, parts
      and any half-stored file deleted
    - joining for JOIN_STALE (the process doing it died): back to uploading, parts_done = the parts still on disk
    - folders no open row knows (a story deleted, a removal that failed), once as old as STALE_AFTER: deleted"""
    rows = db.scalars(select(DeskUpload).where(
        ((DeskUpload.state == "uploading") & (DeskUpload.updated_at < now - STALE_AFTER))
        | (DeskUpload.state.in_(OPEN_STATES) & (DeskUpload.created_at < now - MAX_AGE))).limit(500)).all()
    for upload in rows:
        drop_stored(upload.storage_key if upload.state == "joining" else None)
        upload.state, upload.storage_key = "cancelled", None
        remove_parts(upload.id)
    dead = db.scalars(select(DeskUpload).where(DeskUpload.state == "joining",
                                               DeskUpload.updated_at < now - JOIN_STALE).limit(500)).all()
    for upload in dead:
        drop_stored(upload.storage_key)
        upload.state, upload.storage_key, upload.parts_done = "uploading", None, on_disk(upload)
        log.warning("desk upload %s: its join died; back to uploading", upload.id)
    base = root()
    if base.is_dir():
        cutoff = (now - STALE_AFTER).timestamp()
        for entry in base.iterdir():
            try:
                upload_id = uuid.UUID(entry.name)
            except ValueError:
                continue
            row = db.get(DeskUpload, upload_id)
            if entry.stat().st_mtime < cutoff and (row is None or row.state not in OPEN_STATES):
                shutil.rmtree(entry, ignore_errors=True)
    if rows:
        log.info("cancelled %s unfinished desk upload(s)", len(rows))
    return len(rows)
