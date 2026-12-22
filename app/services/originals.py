"""The original of a document a story holds (PDF, Word, Excel...), for the desk to read: GET /media/{id}/file.

Photos, videos and voice notes have their own previews (app/services/previews.py). A document has none, so the original
itself is served, read only: from Storage until it is saved, and from the newsroom drive after that. Nothing is made,
copied or changed.
"""
import re
from pathlib import Path

from app.config import get_settings
from app.models import Media
from app.services import desk_uploads, ftp

PDF = "application/pdf"
# What the desk gets a link for: the documents it may attach itself. Mail brings any file, and a program a stranger sent
# must not become one click on the newsroom's own desk.
READABLE = frozenset(e for e, kind in desk_uploads.TYPES.items() if kind.split("/")[0] in ("application", "text"))
_DIRECTION = re.compile("[\u200e\u200f\u202a-\u202e\u2066-\u2069]")  # can make "fdp.exe" read as "exe.pdf"


def name_of(media: Media) -> str:
    return _DIRECTION.sub("", media.original_name or media.file_name or "") or "document"


def is_pdf(media: Media) -> bool:
    """By type or by name: mail and WhatsApp often call a PDF application/octet-stream."""
    return (media.content_type or "").split(";")[0].strip().lower() == PDF or name_of(media).lower().endswith(".pdf")


def in_storage(media: Media) -> bool:
    return bool(media.storage_key and media.storage_deleted_at is None and media.state in ("in_storage", "on_ftp"))


def on_drive(media: Media) -> bool:
    """Saved in a folder this API can read (the newsroom drive, or FTP_UPLOAD_DIR); not one only on the FTP server."""
    s = get_settings()
    return bool(media.state == "on_ftp" and media.ftp_path and (s.save_on_newsroom_drive or s.ftp_upload_dir.strip()))


def readable(media: Media) -> bool:
    """The desk gets a link: a document we hold. Reads the row only, no disk (it runs for every file in a list)."""
    known = is_pdf(media) or desk_uploads.extension(name_of(media)) in READABLE
    return media.kind == "document" and known and (in_storage(media) or on_drive(media))


def drive_file(media: Media) -> Path | None:
    """The saved file on the drive, or None when it is not there or its path would leave the folder we save in."""
    root = Path(ftp.upload_dir()).resolve()
    path = (root / (media.ftp_path or "").lstrip("/\\")).resolve()
    return path if root in path.parents and path.is_file() else None
