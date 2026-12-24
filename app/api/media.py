"""Thumbnails and previews for the desk's chat view (made by app/services/previews.py).

    GET /media/{id}/thumb     image/jpeg, ~320px
    GET /media/{id}/preview   image/jpeg (~1600px) or video/mp4 (480p); Range requests answered (206) for seeking
    GET /media/{id}/file      a document's original (app/services/originals.py): a PDF opens in the browser, any other
                              type is only ever a download, so nothing a sender wrote runs on this address

The reporter's own footage on the newsroom FTP (app/services/footage_previews.py), the same two files:

    GET /items/{item_id}/footage/{key}/thumb
    GET /items/{item_id}/footage/{key}/preview     only a key that is one of that item's current footage files

Session cookie, same check as GET /desk/items/{id}, so a plain <img>/<video> tag works. 404 when the file was never
made or has passed its keep time. Local storage is served from disk (Starlette's FileResponse answers Range itself);
Supabase is a 302 to a short-lived signed link, and Supabase answers the Range requests. Footage previews kept on the
FTP ("ftp:" keys) are served from the API's local copy, fetched from the FTP on the first view (502 while the FTP
cannot be reached).
"""
import logging
import uuid
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import FootagePreview, Item, Media
from app.security import Caller, require
from app.services import footage_previews, originals, storage
from app.services.previews import preview_content_type, preview_live

router = APIRouter(prefix="/media", tags=["media previews"])
footage_router = APIRouter(prefix="/items", tags=["media previews"])
log = logging.getLogger("media")

THUMB_CACHE = "private, max-age=86400"  # not immutable: a retried download rewrites the file under the same key
PREVIEW_CACHE = "private, max-age=3600"
# Signed links: long enough for a video to be watched and seeked through, short enough to be useless when shared
THUMB_LINK_SECONDS = 600
PREVIEW_LINK_SECONDS = 3600
_desk_view = require("desk.view", ("page.inbox",))
_desk_review = require("desk.review", ("page.inbox",))


def _media(db: Session, media_id: uuid.UUID) -> Media:
    media = db.get(Media, media_id)
    if media is None:
        raise HTTPException(404, "File not found.")
    return media


def _serve(key: str, content_type: str, cache: str, link_seconds: int):
    if key.startswith(footage_previews.FTP_PREFIX):
        try:
            path = footage_previews.local_copy(key)
        except footage_previews.NotKept:
            raise HTTPException(404, "Not found.") from None
        except footage_previews.NoConnection as e:
            log.warning("serving %s: %s", key, e)
            raise HTTPException(502, "The FTP did not answer. Try again.") from None
        return FileResponse(path, media_type=content_type, headers={"Cache-Control": cache})
    if storage.is_local():
        try:
            path = storage.local_path(key)
        except ValueError:
            raise HTTPException(404, "Not found.") from None
        if not path.is_file():
            raise HTTPException(404, "Not found.")
        return FileResponse(path, media_type=content_type, headers={"Cache-Control": cache})
    try:
        url = storage.signed_download_url(key, link_seconds)
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (400, 404):  # Supabase says 400 for an object that is not there
            raise HTTPException(404, "Not found.") from None
        log.warning("signing %s failed: %s", key, e)
        raise HTTPException(502, "Storage did not answer. Try again.") from None
    except httpx.HTTPError as e:
        log.warning("signing %s failed: %s", key, e)
        raise HTTPException(502, "Storage did not answer. Try again.") from None
    # The redirect itself is not cached: the signed link expires long before a cached 302 would
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "private, no-store"})


@router.get("/{media_id}/thumb")
def thumb(media_id: uuid.UUID, caller: Caller = Depends(_desk_view), db: Session = Depends(get_db)):
    media = _media(db, media_id)
    if not media.thumb_key:
        raise HTTPException(404, "No thumbnail for this file.")
    return _serve(media.thumb_key, "image/jpeg", THUMB_CACHE, THUMB_LINK_SECONDS)


@router.get("/{media_id}/preview")
def preview(media_id: uuid.UUID, caller: Caller = Depends(_desk_view), db: Session = Depends(get_db)):
    media = _media(db, media_id)
    if not preview_live(media):
        raise HTTPException(404, "No preview for this file, or it has expired.")
    return _serve(media.preview_key, preview_content_type(media.preview_key), PREVIEW_CACHE, PREVIEW_LINK_SECONDS)


@router.get("/{media_id}/file")
def original(media_id: uuid.UUID, caller: Caller = Depends(_desk_view), db: Session = Depends(get_db)):
    media = _media(db, media_id)
    if not originals.readable(media):
        raise HTTPException(404, "This file cannot be opened here.")
    db.close()  # the drive may be slow: no database connection held meanwhile (as footage_thumb)
    pdf, name = originals.is_pdf(media), originals.name_of(media)
    path = None
    try:
        if originals.in_storage(media):
            if not storage.is_local():
                link = _serve(media.storage_key, "", PREVIEW_CACHE, THUMB_LINK_SECONDS)
                if not pdf:
                    link.headers["location"] += f"&download={quote(name)}"
                return link
            path = storage.original_path(media.storage_key)  # in place: a big PDF is asked for in many pieces
        if path is None and originals.on_drive(media):
            path = originals.drive_file(media)
    except ValueError:  # a key outside the storage folder
        path = None
    except OSError as e:
        log.warning("opening the document %s: %s", media_id, e)
        raise HTTPException(502, "The file could not be read. Try again.") from None
    if path is None:
        raise HTTPException(404, "The file is not there any more.")
    return FileResponse(path, media_type=originals.PDF if pdf else "application/octet-stream", filename=name,
                        content_disposition_type="inline" if pdf else "attachment",
                        headers={"Cache-Control": PREVIEW_CACHE, "X-Content-Type-Options": "nosniff"})


# --- a folder picked in New story, before there is an item ---------------------------------------------------

def _picked_row(db: Session, key: str) -> FootagePreview:
    row = db.get(FootagePreview, key) if footage_previews.KEY_RE.fullmatch(key) else None
    if row is None:
        raise HTTPException(404, "File not found.")
    return row


@router.get("/footage/{key}/thumb")
def picked_thumb(key: str, caller: Caller = Depends(_desk_review), db: Session = Depends(get_db)):
    """Any footage file's still, by its key: only for who may browse every district folder anyway (GET /desk/ftp/browse)."""
    stored = _picked_row(db, key).thumb_key
    db.close()  # as footage_thumb: no database connection held while the FTP answers
    if not stored:
        raise HTTPException(404, "No thumbnail for this file.")
    return _serve(stored, "image/jpeg", THUMB_CACHE, THUMB_LINK_SECONDS)


@router.get("/footage/{key}/preview")
def picked_preview(key: str, caller: Caller = Depends(_desk_review), db: Session = Depends(get_db)):
    row = _picked_row(db, key)
    if not footage_previews.preview_live(row):
        raise HTTPException(404, "No preview for this file, or it has expired.")
    stored = row.preview_key
    db.close()
    return _serve(stored, preview_content_type(stored), PREVIEW_CACHE, PREVIEW_LINK_SECONDS)


# --- FTP footage ------------------------------------------------------------------------------------

def _footage_row(db: Session, item_id: uuid.UUID, key: str) -> FootagePreview:
    """The preview row of one of the item's current footage files; 404 for a key the item does not hold now."""
    item = db.get(Item, item_id)
    if item is None or not footage_previews.owns(item, key):
        raise HTTPException(404, "File not found.")
    row = db.get(FootagePreview, key)
    if row is None:
        raise HTTPException(404, "No thumbnail for this file yet.")
    return row


@footage_router.get("/{item_id}/footage/{key}/thumb")
def footage_thumb(item_id: uuid.UUID, key: str, caller: Caller = Depends(_desk_view), db: Session = Depends(get_db)):
    row = _footage_row(db, item_id, key)
    if not row.thumb_key:
        raise HTTPException(404, "No thumbnail for this file.")
    stored = row.thumb_key
    db.close()  # the FTP may take seconds: never hold a database connection meanwhile (review, 2 Dec 2026)
    return _serve(stored, "image/jpeg", THUMB_CACHE, THUMB_LINK_SECONDS)


@footage_router.get("/{item_id}/footage/{key}/preview")
def footage_preview(item_id: uuid.UUID, key: str, caller: Caller = Depends(_desk_view),
                    db: Session = Depends(get_db)):
    row = _footage_row(db, item_id, key)
    if not footage_previews.preview_live(row):
        raise HTTPException(404, "No preview for this file, or it has expired.")
    stored = row.preview_key
    db.close()  # as footage_thumb: no database connection held while the FTP answers
    return _serve(stored, preview_content_type(stored), PREVIEW_CACHE, PREVIEW_LINK_SECONDS)
