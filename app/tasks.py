"""Background jobs. Each handler gets its own DB session and the job payload.

finalize_item          build the slug (or park for the desk), queue ftp_upload
ftp_upload             Storage -> FTP <base>/<slug>/<original name>, size check, delete from Storage
ftp_rename             the desk changed the slug of an item already on FTP
fetch_whatsapp_media   Meta -> Storage
fetch_portal_media     a reporter's portal file, Cloudflare R2 -> Storage (services/media_edge.py)
fetch_mail             Outlook inbox delta -> items, messages, attachment jobs
fetch_mail_attachment  Graph -> Storage
purge_storage          retry Storage deletes that failed after a good FTP upload
purge_previews         delete thumbnails/previews past their keep time (services/previews.py, footage_previews.py)
footage_scan           look for reporters' own footage on the newsroom FTP (read-only), see services/footage.py
footage_previews       thumbnails and 480p clips of one item's FTP footage (RETR only), see footage_previews.py
desk_media_previews    thumbnail/preview of a file the desk attached from the PC (services/desk_uploads.py)
"""
import logging
import os
import posixpath
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import engine
from app.events import emit, item_changed
from app.intake import (WAITING_STATES, add_media, add_message, find_reporter, finalize, moves_on_approve, record_fetch,
                        schedule_finalize, start_move)
from app.jobs import GiveUp, RetryLater, enqueue, now
from app.models import KV, Event, FeedLog, Item, Job, Location, LoginEvent, Media, Message, OpsHeartbeat, OpsLog
from app.services import footage, footage_previews, ftp, mail, missed, previews, storage, whatsapp
from app.services.filenames import generated_name, safe_name, unique_name
from app.services.reporter_slug import folder_slug
from app.services.slug import IST, dated, renamed_folder, slug_day
from app.stories import release_waiting

log = logging.getLogger("tasks")
LOGIN_EVENT_KEEP_DAYS = 90


def _item(db: Session, payload: dict) -> Item | None:
    return db.get(Item, payload["item_id"], with_for_update=True)


# --- finalize ---------------------------------------------------------------------------------

def finalize_item(db: Session, payload: dict) -> None:
    item = _item(db, payload)
    if item is None or item.intake_state not in ("collecting", "needs_desk") or item.merged_into is not None:
        return  # a merged story's files went to the story it was merged into (app/services/merge.py)
    after = payload.get("after")
    if after and item.last_message_at > datetime.fromisoformat(after):
        return  # a newer message arrived; its own finalize job will run later
    finalize(db, item)


# --- FTP --------------------------------------------------------------------------------------

# Names one story file may try in one upload (a name taken meanwhile, one broken copy) before it waits for a retry
_NAME_TRIES = 3


def ftp_upload(db: Session, payload: dict) -> None:
    # FTP_UPLOAD_DIR (testing): to that local folder instead of the FTP. The story's own district folder is opened
    # later, once its folder is known (_ftp_upload).
    with ftp.story_writes():
        _ftp_upload(db, payload)


def _district_top(db: Session, folder: str | None) -> str | None:
    """The district top folder a story's FTP folder sits in: the folder's first part, when it is some district's
    Location.ftp_folder (any letter case, as on the Windows FTP) and a valid write root. The folder's own spelling is
    returned, so the root always equals what the path starts with: a district changed after the folder was placed, or
    a Location's letter case edited since, never blocks the upload. No matching Location: None (no district root).
    The one district folder the upload may write in; None for FTP_BASE_DIR or any other folder."""
    first = ftp.clean_path(folder).strip("/").split("/")[0]
    if not first or ftp._write_root_for(first) is None:
        return None
    for name in db.scalars(select(Location.ftp_folder).where(Location.ftp_folder.is_not(None))):
        root = ftp._write_root_for(name)
        if root and root[1:].casefold() == first.casefold():
            return first
    return None


def _ftp_upload(db: Session, payload: dict) -> None:
    item = _item(db, payload)
    if item is None or not item.slug:
        return
    if not get_settings().ftp_host and not ftp.upload_dir():  # not set up yet: wait for FTP_HOST
        raise RetryLater(300, "FTP_HOST is not set")
    if not item.ftp_folder:
        if item.arrival_save and not get_settings().save_in_districts_only:
            _where_to_save_arrival(db, item)
        elif get_settings().ftp_upload_on == "approve" or get_settings().save_in_districts_only:
            if not _where_to_save(db, item):
                return  # the reporter's footage is on the FTP: nothing saved, the story is in the feed
        else:
            item.ftp_folder = ftp.folder_for(item.slug)  # one slug, one folder: a slug sent again joins it
        if _park_long_path(db, item):
            return
        db.commit()
    elif _park_long_path(db, item):
        return
    folder = ftp.clean_path(item.ftp_folder)  # exactly the path the write check sees goes on the wire
    # Other stories with this slug may be writing to the same folder: one writer at a time. Writes go only into this
    # story's folder (and the month/day folders above it, inside its own district's folder).
    with _folder_lock(folder), ftp.story_writes(_district_top(db, folder), story_folder=folder):
        db.refresh(item)
        if ftp.clean_path(item.ftp_folder) != folder:
            raise RetryLater(5, "the FTP folder was renamed while this upload waited")
        files = db.scalars(select(Media).where(Media.item_id == item.id, Media.state == "in_storage", Media.left_out_at.is_(None))
                           .order_by(Media.received_at, Media.created_at)).all()
        remote = _connect_upload(db, item)
        workdir = tempfile.mkdtemp(prefix="vai-")
        try:
            remote.makedirs(folder)
            listed = set(remote.listdir(folder))
            # Names other stories in this folder have recorded are taken too, written or not (a slug sent again shares
            # the folder): a file is never written under, appended to or blamed on another story's name.
            others = db.scalars(select(Media.file_name).join(Item, Item.id == Media.item_id).where(
                func.lower(Item.ftp_folder) == folder.lower(), Media.item_id != item.id,
                Media.file_name.is_not(None))).all()
            taken = listed | set(others)
            on_server = {n.lower() for n in listed}  # the Windows FTP: Photo.jpg and photo.jpg are one file
            for index, media in enumerate(files, start=1):
                local = storage.download(media.storage_key, os.path.join(workdir, str(media.id)))
                if not media.file_name:
                    base = safe_name(media.original_name) or generated_name(media.received_at, index, media.content_type)
                    media.file_name = unique_name(base, taken)
                    db.commit()
                # A file on the server is ours only when this media began writing it at this very path (ftp_write_path
                # is recorded right before the first byte): it is finished, not started again. A recorded name for
                # another folder, or one whose write never began, may be someone else's file there: a new name. (One
                # tiny window stays: see ftp.write_once; it cannot be closed without RETR, which the newsroom refuses.)
                present = media.file_name.lower() in on_server
                began = (media.ftp_write_path or "").lower() == posixpath.join(folder, media.file_name).lower()
                if present and not began:
                    left = posixpath.join(folder, media.file_name)
                    if media.ftp_write_path is None:  # recorded before 0018 kept write paths: perhaps our cut copy
                        _desk_note(db, item, f"Remove by hand on the FTP if it is a broken copy: {left}")
                    media.file_name = unique_name(media.file_name, taken)
                    db.commit()
                    present = False
                taken.add(media.file_name)
                target = _save_file(db, item, folder, remote, media, local, taken, present=present)
                os.remove(local.path)
                media.state, media.ftp_path, media.size_bytes, media.error = "on_ftp", target, local.size, None
                media.sha256 = media.sha256 or local.sha256
                emit(db, "desk", "media.on_ftp", {"item_id": str(item.id), "media_id": str(media.id), "ftp_path": target})
                db.commit()  # each finished file is recorded even if a later one fails
                try:
                    storage.delete([media.storage_key])
                    media.storage_deleted_at = now()
                    db.commit()
                except Exception as e:  # the file is safe on FTP; purge_storage retries the delete
                    log.warning("storage delete failed for %s: %s", media.id, e,
                                extra={"slug": item.slug, "item_id": str(item.id)})
                    db.rollback()
            if item.arrival_save and get_settings().portal_save_text_file:
                _write_story_text(db, item, remote, folder, taken, workdir)
        except OSError as e:
            if _drive_gone():  # the share went away during the save: wait for it, as before the save began
                db.rollback()
                _drive_wait(db, item, ftp.DriveUnreachable(f"The newsroom drive went away during the save ({e})."))
            raise
        finally:
            remote.close()
            shutil.rmtree(workdir, ignore_errors=True)
    item = _item(db, payload)
    pending = db.scalar(select(func.count()).select_from(Media).where(
        Media.item_id == item.id, Media.left_out_at.is_(None), Media.state.in_(("in_storage", *WAITING_STATES))))
    if pending:
        raise RetryLater(15, f"{pending} more file(s) arrived during the upload")
    _drive_back(db, item)  # the files are saved: no longer waiting for the drive
    if item.review_state == "approved" and moves_on_approve(item):
        start_move(db, item)  # an approved portal story: its folder moves to the district's real place first
        return
    item.intake_state = "on_ftp"
    log.info("slug %s: files on FTP in %s", item.slug, item.ftp_folder,
             extra={"slug": item.slug, "item_id": str(item.id)})
    release_waiting(db, item)  # approved stories enter the feed only once their files are on FTP
    item_changed(db, item)


def _park_long_path(db: Session, item: Item) -> bool:
    """A folder whose files' full path would pass FTP_PATH_MAX (a long slug in a deep district folder): the story goes
    to the desk (needs_desk) with a note saying so, instead of failing at every upload try, and the folder is
    forgotten, so the shorter slug the desk types picks its place again. True when parked.
    Files already written in that folder (by this story or another with the same slug) show that paths there work:
    the story is not parked, the desk only gets the note (once) and the upload goes on."""
    note = ftp.path_too_long(item.ftp_folder, frozen=item.review_state == "approved")
    if note is None:
        return False
    folder = ftp.clean_path(item.ftp_folder).lower()
    written = db.scalar(select(func.count()).select_from(Media).where(
        func.lower(Media.ftp_path).like(folder.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%")))
    if written:
        warning = f"Warning: {note.replace(' Nothing was saved.', '')}"
        if warning not in (item.intake_note or ""):
            _desk_note(db, item, warning)
        return False
    item.ftp_folder = None
    item.intake_state, item.intake_note = "needs_desk", note
    log.warning("slug %s: %s", item.slug, note, extra={"slug": item.slug, "item_id": str(item.id)})
    item_changed(db, item)
    db.commit()
    return True


def _save_file(db: Session, item: Item, folder: str, remote: ftp.Remote, media: Media, local: storage.LocalCopy,
               taken: set[str], present: bool) -> str:
    """Write one story file into the item's folder (ftp.write_once); returns its path. A name someone else took in the
    meantime: the next free name. A broken copy (wrong size, and the newsroom FTP allows no delete): it stays, the desk
    is told, one fresh copy goes under another name; a second broken copy fails the upload for the desk to look at,
    so a retry loop never leaves a trail of files nobody can remove."""
    broken = False
    for _ in range(_NAME_TRIES):
        target = ftp.clean_path(posixpath.join(folder, media.file_name))  # what is checked is what is sent
        if media.ftp_write_path != target:  # recorded before the first byte: a retry knows this file is ours
            media.ftp_write_path = target
            db.commit()
        try:
            ftp.write_once(remote, local.path, target, local.size, present=present)
            return target
        except ftp.NameTaken:
            log.info("slug %s: %s appeared on the FTP before our write; taking another name", item.slug, target,
                     extra={"slug": item.slug, "item_id": str(item.id)})
        except ftp.BrokenCopy as e:
            _broken_copy(db, item, e)
            if broken:
                raise GiveUp(f"Two broken copies of {media.file_name} on the FTP; the upload stopped.") from e
            broken = True
        media.file_name = unique_name(media.file_name, taken)
        taken.add(media.file_name)
        db.commit()
        present = False
    raise RetryLater(60, f"no free name for {media.file_name} in {folder}")


def _broken_copy(db: Session, item: Item, e: ftp.BrokenCopy) -> None:
    """A file Samvadia wrote is the wrong size and may not be deleted (the newsroom FTP allows no delete): the desk sees
    which one to remove by hand. The newest note comes first, so a long note never loses its path."""
    _desk_note(db, item, f"Remove by hand on the FTP (a broken copy, Samvadia may not delete it): {e.path}")


def _desk_note(db: Session, item: Item, note: str) -> None:
    """A file left on the FTP that only a person can remove: the desk sees it in the intake note, newest first."""
    item.intake_note = (f"{note}\n{item.intake_note}" if item.intake_note else note)[:500]
    log.warning("slug %s: %s", item.slug, note, extra={"slug": item.slug, "item_id": str(item.id)})
    item_changed(db, item)
    db.commit()


@contextmanager
def _folder_lock(*folders: str) -> Iterator[None]:
    """One writer per FTP folder at a time, across workers, so two stories never pick the same file name.
    Held on its own connection: the job's session commits after every file. Busy: try again shortly."""
    keys = sorted({f.lower() for f in folders})  # the newsroom FTP runs on Windows; sorted, so no deadlock
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:  # not idle in transaction
        held = []
        try:
            for key in keys:
                if not conn.scalar(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": key}):
                    raise RetryLater(20, f"Another story is writing to {key}")
                held.append(key)
            yield
        finally:
            try:
                for key in held:
                    conn.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": key})
            except Exception as e:  # never hand a connection that may still hold a lock back to the pool
                log.warning("folder unlock failed, dropping the connection: %s", e)
                conn.invalidate()


def ftp_rename_failed(db: Session, payload: dict, error: str) -> None:
    """The folder kept its old name: say so on the item, where the desk sees it."""
    item = _item(db, payload)
    if item:
        item.intake_note = f"FTP folder not renamed (some files may already be in the new folder): {error}"[:500]
        item_changed(db, item)


def ftp_upload_failed(db: Session, payload: dict, error: str) -> None:
    item = _item(db, payload)
    if item:
        item.intake_state, item.intake_note = "ftp_failed", error[:500]
        item_changed(db, item)
        log.error("slug %s: FTP upload failed: %s", item.slug, error[:300],
                  extra={"slug": item.slug, "item_id": str(item.id)})


# A date typed in a slug is trusted only this close to the day the story came in (SLUG_DATE_BEFORE_DAYS / _AFTER_DAYS).
# A reporter's typo (09012026 on 9 Dec, 041026 on 4 Dec) would otherwise make a bogus JAN_2026 or OCT folder on the FTP.
def _story_day(item: Item):
    """The day a story is filed under: the date in its slug when it is near the day the story came in (a story sent
    late keeps its own day), else the day it came in (IST). A slug made at the desk carries the day it was made (owner,
    25 Dec 2026), so its date counts up to today, however long the story waited."""
    came = item.received_at.astimezone(IST).date()
    made = slug_day(item.slug) if item.slug and item.slug.lower() != (folder_slug(item.reporter_slug) or "").lower() else None
    if made and came - timedelta(days=get_settings().slug_date_before_days) <= made <= now().astimezone(IST).date():
        return made
    parsed = (item.parsed or {}).get("date")
    if parsed:
        try:
            typed = datetime.fromisoformat(parsed).date()
        except ValueError:
            return came
        cfg = get_settings()
        if -cfg.slug_date_after_days <= (came - typed).days <= cfg.slug_date_before_days:
            return typed
        log.warning("slug %s: its date %s is far from the day it came in (%s); filed under %s", item.slug, typed, came,
                    came, extra={"slug": item.slug, "item_id": str(item.id)})
    return came


DRIVE_WAIT_NOTE = "Waiting for the newsroom drive:"


def _drive_gone() -> bool:
    """Saving on the newsroom share (SAVE_ON_NEWSROOM_DRIVE) and the share is not there now."""
    s = get_settings()
    return s.save_on_newsroom_drive and not ftp._is_dir(s.newsroom_drive_dir.strip())


def _drive_wait(db: Session, item: Item, why: Exception):
    """The newsroom share is not there: the desk sees one waiting line above the story's other notes (kept, never
    repeated), and the job tries again in two minutes. Nothing is written anywhere else meanwhile. Always raises."""
    line = f"{DRIVE_WAIT_NOTE} {why} The files are saved as soon as it is back."
    rest = _without_drive_wait(item.intake_note)
    note = (f"{line}\n{rest}" if rest else line)[:500]
    if item.intake_note != note:
        item.intake_note = note
        item_changed(db, item)
        db.commit()
    log.warning("slug %s: %s", item.slug, why, extra={"slug": item.slug, "item_id": str(item.id)})
    raise RetryLater(120, str(why)) from why


def _without_drive_wait(note: str | None) -> str | None:
    """The note without the drive-waiting line (the desk's other notes stay)."""
    kept = [x for x in (note or "").split("\n") if x and not x.startswith(DRIVE_WAIT_NOTE)]
    return "\n".join(kept) or None


def _drive_back(db: Session, item: Item) -> None:
    """The save got through: the waiting line goes, the other notes stay."""
    if item.intake_note and DRIVE_WAIT_NOTE in item.intake_note:
        item.intake_note = _without_drive_wait(item.intake_note)
        item_changed(db, item)


def _connect_upload(db: Session, item: Item):
    """ftp.connect_upload, or wait for the newsroom share (_drive_wait)."""
    try:
        return ftp.connect_upload()
    except ftp.DriveUnreachable as e:
        _drive_wait(db, item, e)


def _test_suffix(db: Session, item: Item) -> str:
    """SAVE_FOLDER_SUFFIX when the story was approved by one of SAVE_FOLDER_SUFFIX_USERS (a live save test), else ""."""
    from app.models import Decision, User

    s = get_settings()
    users = s.save_folder_suffix_user_list
    if not s.save_folder_suffix or not users:
        return ""
    approver = db.scalar(select(User.username).join(Decision, Decision.user_id == User.id).where(
        Decision.item_id == item.id, Decision.action == "approve").order_by(Decision.created_at.desc()).limit(1))
    return s.save_folder_suffix if approver and approver.casefold() in users else ""


def _where_to_save(db: Session, item: Item) -> bool:
    """At approve (FTP_UPLOAD_ON=approve). Owner, 3 Dec 2026, and 7 Dec 2026 ("the WhatsApp files are always saved"):
    set item.ftp_folder to the district's folder for the story's day, in the district's own naming (save_place), or
    FTP_BASE_DIR/<slug> when the district is unknown (or district folders may not be written); returns True.
    The reporter's own footage on the FTP (found by the search, picked by hand, or found by one more look now): the
    story enters the feed at once with its FTP line on that folder, and the story's own files are saved as well; only
    a story with no files of its own saves nothing (returns False)."""
    from app.services import save_place

    lister = None
    if get_settings().ftp_host or get_settings().save_on_newsroom_drive:  # the drive is read for its district folders
        try:
            lister = footage.Lister(ftp.connect(), ttl=0)
        except ftp.DriveUnreachable as e:
            if get_settings().save_on_newsroom_drive:
                _drive_wait(db, item, e)  # tells the desk and waits, the same as the save itself
            raise RetryLater(300, f"FTP not reachable to look for the footage: {type(e).__name__}: {e}") from e
        except Exception as e:
            raise RetryLater(300, f"FTP not reachable to look for the footage: {type(e).__name__}: {e}") from e
    try:
        if lister is not None and item.footage_status not in ("found", "manual", "none") and footage.eligible(item):
            footage.apply(item, footage.compute(lister, item), now())  # one more look before saving anything
        if item.footage_status in ("found", "manual") and item.footage_path:
            release_waiting(db, item)  # the footage is there already: the story goes into the feed now
            own = db.scalar(select(func.count()).select_from(Media).where(
                Media.item_id == item.id, Media.left_out_at.is_(None), Media.state.in_(("in_storage", *WAITING_STATES))))
            if not own:
                item.intake_state, item.intake_note = "on_ftp", None
                log.info("slug %s: the reporter's footage is on the FTP (%s); no files of its own to save", item.slug,
                         item.footage_path, extra={"slug": item.slug, "item_id": str(item.id)})
                item_changed(db, item)
                return False
            log.info("slug %s: the reporter's footage is on the FTP (%s); saving the story's own %s file(s) too",
                     item.slug, item.footage_path, own, extra={"slug": item.slug, "item_id": str(item.id)})
        district = item.district.ftp_folder if item.district is not None and lister is not None \
            and ftp.district_writes_allowed() else None
        if district and ftp._write_root_for(district) is None:  # the upload could never write there: Vartamaan_DND
            log.warning("slug %s: district folder %r is not one plain folder name; saving in %s", item.slug, district,
                        get_settings().ftp_base_dir, extra={"slug": item.slug, "item_id": str(item.id)})
            district = None
        elif district:  # the very spelling the upload's write root will have (_district_top)
            district = ftp._write_root_for(district)[1:]
        words = " ".join(x for x in (item.reporter_slug, item.slug, (item.parsed or {}).get("city_token")) if x)
        spot = save_place.place(lister, district, _story_day(item), item.slug, slug_words=words,
                                fallback_root=get_settings().ftp_base_dir, sub=item.place_folder if district else None)
        if get_settings().save_in_districts_only and spot.how == "fallback":
            raise GiveUp("No district folder for this story, so its files were not saved. Pick its district and try again.")
        item.ftp_folder = spot.folder + _test_suffix(db, item)
        log.info("slug %s: saving in %s (%s)", item.slug, spot.folder, spot.how,
                 extra={"slug": item.slug, "item_id": str(item.id)})
        return True
    finally:
        if lister is not None:
            lister.remote.close()


def _where_to_save_arrival(db: Session, item: Item) -> None:
    """A portal v2 story, on arrival (owner, 15 Dec 2026): its folder is Vartamaan_DND/<District>/..., laid out the way that
    district names its own folders on the newsroom FTP (save_place reads them), but inside FTP_WRITE_ROOT, so it
    needs no write permission in the district's own folders. No district, or one the FTP does not have: Vartamaan_DND/<slug>.
    Approving the story later leaves the files where they are."""
    from app.services import save_place

    fallback = get_settings().ftp_base_dir
    district = item.district.ftp_folder if item.district is not None else None
    top = ftp._write_root_for(district) if district else None
    folder = posixpath.join(fallback, dated(item.slug, _story_day(item).strftime("%d%m%y")))
    how = "fallback"
    if top and (get_settings().ftp_host or get_settings().newsroom_drive_dir):
        try:
            lister = footage.Lister(ftp.connect(), ttl=0)
        except Exception as e:
            raise RetryLater(300, f"FTP not reachable to read the district's folders: {type(e).__name__}: {e}") from e
        try:
            words = " ".join(x for x in (item.slug, item.sub_location, (item.parsed or {}).get("city_token")) if x)
            spot = save_place.place(lister, top[1:], _story_day(item), item.slug, slug_words=words, fallback_root=fallback)
        finally:
            lister.remote.close()
        if spot.how != "fallback" and spot.folder.startswith(top + "/"):
            # the district's layout, moved under the write root: /Jaipur/DEC/121226/SLUG -> /Vartamaan_DND/Jaipur/DEC/121226/SLUG
            folder, how = posixpath.join(fallback, spot.folder[1:]), spot.how
    item.ftp_folder = ftp.clean_path(folder)
    ftp.check_writable(item.ftp_folder)
    log.info("slug %s: saving on arrival in %s (%s)", item.slug, item.ftp_folder, how,
             extra={"slug": item.slug, "item_id": str(item.id)})


def _write_story_text(db: Session, item: Item, remote: ftp.Remote, folder: str, taken: set[str], workdir: str) -> None:
    """The story's own text (headline, then the story) as <SLUG>.txt in its folder. Written once: a retry finds a file of
    the same size under the name it wrote and leaves it; a name someone else took gets the next free one. A later upload
    (a file sent after the story was saved) finds <SLUG>.txt there already and leaves it, even when the desk has edited
    the text since (it is not written a second time as <SLUG>_2.txt), unless another story shares the folder."""
    body = f"{item.headline}\n\n{item.body}\n".encode("utf-8-sig")
    base = f"{item.slug}.txt"
    if base.lower() in {n.lower() for n in taken}:
        shared = db.scalar(select(func.count()).select_from(Item).where(
            func.lower(Item.ftp_folder) == folder.lower(), Item.id != item.id))
        if not shared:
            return  # this story's text, written by its first upload
    local = os.path.join(workdir, "story.txt")
    with open(local, "wb") as f:
        f.write(body)
    name = base
    for _ in range(_NAME_TRIES):
        target = ftp.clean_path(posixpath.join(folder, name))
        have = remote.size(target) if name.lower() in {n.lower() for n in taken} else None
        if have == len(body):
            return  # written by an earlier try
        if have is None:
            try:
                ftp.write_once(remote, local, target, len(body), present=False)
                taken.add(name)
                return
            except ftp.NameTaken:
                pass
        taken.add(name)
        name = unique_name(base, taken)
    raise RetryLater(60, f"no free name for {base} in {folder}")


def _drive_path(rel: str) -> "Path":
    """The newsroom drive's (A:\\) path of an FTP path ("/JAIPUR/DEC/..."), refused when it would leave the drive.
    Saving on the drive with SAVE_TEST_FOLDER: inside that test folder, where the files were saved."""
    from pathlib import Path
    root = Path(ftp.upload_dir() if get_settings().save_on_newsroom_drive else get_settings().newsroom_drive_dir).resolve()
    path = (root / rel.lstrip("/\\")).resolve()
    if root != path and root not in path.parents:
        raise GiveUp(f"{rel} is outside the newsroom drive")
    return path


def _safe_move(src: str, dst: str) -> None:
    """Move one file to a name that is not there: a rename (which fails on Windows when the name exists) and, only when a
    rename is impossible (another drive), a copy to the missing name and then removing the source. Never over a file."""
    if os.path.lexists(dst):
        raise FileExistsError(dst)
    try:
        os.rename(src, dst)
    except FileExistsError:
        raise
    except OSError:
        shutil.copy2(src, dst)
        os.unlink(src)


def _merge_move(src, dst) -> None:
    """Move every file of src into the existing folder dst, never over a file or folder already there (a clash, in any
    letter case, gets the next free name), then remove the emptied source folders (one that cannot be removed stays)."""
    for root, _dirs, files in os.walk(src):
        target = dst / os.path.relpath(root, src)
        target.mkdir(parents=True, exist_ok=True)
        taken = set(os.listdir(target))
        for name in files:
            new = unique_name(name, taken)  # case-insensitive
            _safe_move(os.path.join(root, name), str(target / new))
            taken.add(new)
    for root, _dirs, _files in os.walk(src, topdown=False):
        try:
            os.rmdir(root)
        except OSError:
            pass


def _like_prefix(path: str) -> str:
    return path.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"


def portal_move(db: Session, payload: dict) -> None:
    """Approved portal v2 story (PORTAL_MOVE_ON_APPROVE): its folder in Vartamaan_DND moves, on the newsroom drive, to the
    district's real folder in that district's own style (save_place), and only then does the story enter the feed. Moves
    nothing when the story has no district or the drive has no such district folder (it stays in Vartamaan_DND and the
    desk is told). When another story that is not decided yet shares the folder, the story goes to the feed at once and
    the move is tried again every 15 minutes for a day. Safe to run again; gives up, visibly, an hour after it was asked
    for if the drive stays busy."""
    from app.services import save_place
    from app.stories import release_waiting

    item = _item(db, payload)
    s = get_settings()
    quiet = bool(payload.get("quiet"))
    if item is None or not item.ftp_folder or not item.arrival_save:
        return
    if item.review_state != "approved":
        if item.intake_state == "uploading" and not quiet:
            item.intake_state = "on_ftp"  # un-approved or killed meanwhile: nothing to move
            item_changed(db, item)
        return
    keep = ftp.write_root()  # /Vartamaan_DND
    old = ftp.clean_path(item.ftp_folder)
    if not old.lower().startswith(keep.lower() + "/"):
        return  # already in its real place (a later check, or another story moved the shared folder)
    since = payload.get("since")
    waited = (now() - datetime.fromisoformat(since)).total_seconds() if since else 0
    if not s.newsroom_drive_dir:
        raise RetryLater(300, "NEWSROOM_DRIVE_DIR is not set")
    if waited > (86400 if quiet else 3600):
        raise GiveUp("the folder could not be moved within " + ("a day" if quiet else "an hour"))
    district = item.district.ftp_folder if item.district is not None else None
    top = ftp._write_root_for(district) if district else None
    new = None
    if top:
        try:
            lister = footage.Lister(ftp.connect(), ttl=0)
        except Exception as e:
            raise RetryLater(120, f"the newsroom drive is not reachable: {type(e).__name__}: {e}") from e
        try:
            words = " ".join(x for x in (item.slug, item.sub_location, (item.parsed or {}).get("city_token")) if x)
            spot = save_place.place(lister, top[1:], _story_day(item), item.slug, slug_words=words, fallback_root=keep,
                                    sub=item.place_folder)
        finally:
            lister.remote.close()
        candidate = ftp.clean_path(spot.folder)
        if spot.how != "fallback" and candidate.startswith(top + "/") and not candidate.lower().startswith(keep.lower() + "/"):
            new = candidate
    same = db.scalars(select(Item).where(func.lower(Item.ftp_folder) == old.lower())).all()
    undecided = bool(new) and any(o.id != item.id and o.review_state in ("pending", "held", "sent_back") for o in same)
    if new and not undecided:
        vroot, src, dst = _drive_path(keep), _drive_path(old), _drive_path(new)
        drive = _drive_path("/")
        if vroot not in src.parents:
            raise GiveUp(f"{old} is not inside {keep}")
        if dst == vroot or vroot in dst.parents or dst.relative_to(drive).parts[0].casefold() != top[1:].casefold():
            raise GiveUp(f"{new} is not inside the district folder {top}")
        with _folder_lock(old, new):
            if src.exists():
                if dst.exists():
                    _merge_move(src, dst)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(src, dst)
            elif not dst.exists():
                raise GiveUp(f"neither {old} nor {new} is on the drive")
        ids = [o.id for o in same]
        for o in same:
            o.ftp_folder = new
            if o.id != item.id and o.review_state in ("rejected", "duplicate"):
                _desk_note(db, o, f"Its folder was moved together with the approved story that shares its slug: now {new}")
        like = _like_prefix(old)
        for media in db.scalars(select(Media).where(Media.item_id.in_(ids), func.lower(Media.ftp_path).like(like, escape="\\"))):
            media.ftp_path = new + media.ftp_path[len(old):]
        for media in db.scalars(select(Media).where(Media.item_id.in_(ids), func.lower(Media.ftp_write_path).like(like, escape="\\"))):
            media.ftp_write_path = new + media.ftp_write_path[len(old):]
        log.info("slug %s: moved %s -> %s", item.slug, old, new, extra={"slug": item.slug, "item_id": str(item.id)})
    elif undecided:
        if not quiet:
            _desk_note(db, item, f"Not moved yet: another story with this slug is not decided; tried again every 15 minutes. Files in {old}")
        start_move(db, item, delay=900, since=payload.get("since"), quiet=True)
    elif not quiet:
        why = "no district folder on the drive" if district else "the story has no district"
        _desk_note(db, item, f"Not moved ({why}): the files stay in {old}")
    if not quiet:
        item.intake_state = "on_ftp"
        _drive_back(db, item)
        item_changed(db, item)
        release_waiting(db, item)
    db.commit()


def portal_move_failed(db: Session, payload: dict, error: str) -> None:
    item = _item(db, payload)
    if item:
        item.intake_state, item.intake_note = "ftp_failed", f"The folder could not be moved: {error}"[:500]
        item_changed(db, item)


def ftp_rename(db: Session, payload: dict) -> None:
    with ftp.story_writes():
        _ftp_rename(db, payload)


def _ftp_rename(db: Session, payload: dict) -> None:
    item = _item(db, payload)
    old = payload["old_folder"]
    if item is None or not item.slug or item.ftp_folder != old:
        return
    # The story's folder keeps its place (a district day folder, or FTP_BASE_DIR); only its own name changes
    new = renamed_folder(old, item.slug, _story_day(item).strftime("%d%m%y"))
    ftp.check_writable(new)
    if new.lower() == old.lower():
        return  # only the letter case changed: the newsroom FTP (Windows) sees the same folder, so keep it
    if not get_settings().ftp_host and not ftp.upload_dir():
        raise RetryLater(300, "FTP_HOST is not set")
    with _folder_lock(old, new):
        media_rows = db.scalars(select(Media).where(Media.item_id == item.id, Media.ftp_path.isnot(None))).all()
        shared = db.scalar(select(Item.id).where(func.lower(Item.ftp_folder) == old.lower(), Item.id != item.id)
                           .limit(1)) is not None
        remote = _connect_upload(db, item)
        try:
            if not shared and remote.exists(old) and not remote.exists(new):
                remote.rename(old, new)
                for media in media_rows:
                    media.ftp_path = posixpath.join(new, posixpath.basename(media.ftp_path))
            else:
                # The new slug's folder is already there (join it), or other stories still use the old one:
                # move only this story's files, one at a time, so a retry picks up where this one stopped.
                remote.makedirs(new)
                taken = set(remote.listdir(new))
                for media in media_rows:
                    if posixpath.dirname(media.ftp_path).lower() == new.lower():
                        continue  # moved by an earlier attempt
                    current = posixpath.basename(media.ftp_path)
                    if remote.exists(media.ftp_path):
                        name = unique_name(current, taken)
                        remote.rename(media.ftp_path, posixpath.join(new, name))
                    elif remote.exists(posixpath.join(new, current)) and not _ftp_path_taken(db, item, new, current):
                        name = current  # an earlier attempt moved it (or the whole folder), then stopped
                    else:
                        raise GiveUp(f"{media.ftp_path} is missing on the FTP server, so it can't move to {new}.")
                    taken.add(name)
                    media.file_name, media.ftp_path = name, posixpath.join(new, name)
                    db.commit()
        except OSError as e:
            if _drive_gone():
                db.rollback()
                _drive_wait(db, item, ftp.DriveUnreachable(f"The newsroom drive went away during the rename ({e})."))
            raise
        finally:
            remote.close()
        item.ftp_folder = new  # committed before the lock is released, so a waiting upload sees the new folder
        _drive_back(db, item)
        item_changed(db, item)
        db.commit()


def _ftp_path_taken(db: Session, item: Item, folder: str, name: str) -> bool:
    """Another story's file already recorded at folder/name: never adopt it as this story's."""
    path = posixpath.join(folder, name).lower()
    return db.scalar(select(Media.id).where(func.lower(Media.ftp_path) == path, Media.item_id != item.id)
                     .limit(1)) is not None


# --- WhatsApp ---------------------------------------------------------------------------------

def fetch_whatsapp_media(db: Session, payload: dict) -> None:
    media = db.get(Media, payload["media_id"])
    if media is None or media.state != "downloading":
        return
    info = whatsapp.media_info(media.external_ref)  # fresh URL each attempt; they expire after 5 minutes
    if _too_big(info.get("file_size")):
        raise GiveUp(_too_big_note())
    _to_storage(db, media, whatsapp.stream_media(info["url"]), info.get("mime_type") or media.content_type)


def _limit_bytes() -> int:
    return get_settings().max_upload_mb * 1024 * 1024


def _too_big(size: int | str | None) -> bool:
    try:
        return int(size or 0) > _limit_bytes()
    except (TypeError, ValueError):
        return False


def _too_big_note() -> str:
    return f"Over {get_settings().max_upload_mb} MB. Ask the reporter to send it by FTP."


def _capped(chunks, limit: int | None = None):
    """Stop a download that runs past the size limit, for files whose declared size was missing or wrong."""
    limit = limit or _limit_bytes()
    total = 0
    for chunk in chunks:
        total += len(chunk)
        if total > limit:
            raise GiveUp(_too_big_note() if limit == _limit_bytes() else f"Over {limit // (1024 * 1024)} MB.")
        yield chunk


def _to_storage(db: Session, media: Media, chunks, content_type: str | None, limit: int | None = None) -> None:
    workdir = tempfile.mkdtemp(prefix="vai-")
    try:
        local = storage.upload_chunks(media.storage_key, _capped(chunks, limit), content_type, os.path.join(workdir, "f"))
        media.state, media.size_bytes, media.sha256, media.content_type, media.error = (
            "in_storage", local.size, local.sha256, content_type, None)
        emit(db, "desk", "media.in_storage", {"item_id": str(media.item_id), "media_id": str(media.id)})
        # Committed before the previews: the file is safe in Storage and the desk sees it even if a preview fails.
        # The local copy is the only one previews can read: ftp_upload deletes the Storage object once on FTP.
        # Runs inline: with one worker (render.yaml), every other job waits while a video is transcoded (bounded
        # by PREVIEW_VIDEO_TIMEOUT_SECONDS and PREVIEW_VIDEO_MAX_MB). A second worker for previews would lift that.
        db.commit()
        previews.attach(db, media, local.path)  # logs and swallows its own failures
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


DISK_MARGIN = 1024 ** 3  # kept free on every disk a download writes to


def _disk_short(size: int) -> str | None:
    """None when the temp folder (and local Storage, when on this PC) have room for a file of this size plus
    DISK_MARGIN; else what is missing. Both on one disk: the file is counted twice there."""
    need: dict[int, list] = {}
    places = [tempfile.gettempdir()]
    if storage.is_local():
        places.append(get_settings().local_storage_dir)
    for place in places:
        path = os.path.abspath(place)
        while not os.path.exists(path) and os.path.dirname(path) != path:
            path = os.path.dirname(path)
        need.setdefault(os.stat(path).st_dev, [path, 0])[1] += size
    for path, wanted in need.values():
        free = shutil.disk_usage(path).free
        if free < wanted + DISK_MARGIN:
            return f"{free / 1024 ** 3:.1f} GB free on {path}, {(wanted + DISK_MARGIN) / 1024 ** 3:.1f} GB needed"
    return None


def fetch_portal_media(db: Session, payload: dict) -> None:
    """A reporter's file from Cloudflare R2 (app/services/media_edge.py) -> Storage; ftp_upload then saves it in the
    story's folder. R2 keeps its copy until the file is on the drive (media_edge.collect confirms it then)."""
    from app.services import media_edge
    media = db.get(Media, payload["media_id"])
    if media is None or media.state != "downloading" or not (media.external_ref or "").startswith(media_edge.REF_PREFIX):
        return
    limit = get_settings().portal_media_max_mb * 1024 * 1024
    if (media.size_bytes or 0) > limit:
        raise GiveUp(f"Over {get_settings().portal_media_max_mb} MB.")
    short = _disk_short(media.size_bytes or 0)
    if short:
        log.warning("portal file %s waits: %s", media.id, short, extra={"item_id": str(media.item_id)})
        raise RetryLater(600, f"Not enough disk space: {short}")
    upload_id = media.external_ref[len(media_edge.REF_PREFIX):]
    db.commit()  # no transaction stays open through a download of many minutes
    chunks = media_edge.stream(upload_id, media.size_bytes)
    try:
        _to_storage(db, media, chunks, media.content_type, limit)
    finally:
        chunks.close()  # a download stopped part way (size limit, Storage error) closes its connection now
    item = db.get(Item, media.item_id, with_for_update=True)
    if item is not None and item.intake_state in ("on_ftp", "ftp_failed"):
        media_edge.reopen(db, item)  # its other files were saved meanwhile (a move ended): this one goes too
        db.commit()


def media_download_failed(db: Session, payload: dict, error: str) -> None:
    """Give up on one file; the rest of the item still goes to FTP. The desk can retry it."""
    media = db.get(Media, payload["media_id"])
    if media is None:
        return
    media.state, media.error = "failed", error[:500]
    emit(db, "desk", "media.failed", {"item_id": str(media.item_id), "media_id": str(media.id)})
    item = db.get(Item, media.item_id)
    if item and item.intake_state == "collecting":
        schedule_finalize(db, item)


# --- Outlook ----------------------------------------------------------------------------------

MAIL_MAX_ATTEMPTS = 3
MAIL_GIVE_UP_AFTER = timedelta(hours=24)  # throttling and outages do not count as attempts, but not forever
MAIL_DEAD_KEEP = 200


def mail_fetch_since(db: Session) -> datetime:
    """MAIL_FETCH_SINCE, or the time of the first fetch (stored in kv.mail_fetch_since and kept)."""
    raw = get_settings().mail_fetch_since.strip()
    if raw:
        since = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return since if since.tzinfo else since.replace(tzinfo=timezone.utc)
    row = db.get(KV, "mail_fetch_since")
    if row:
        return datetime.fromisoformat(row.value["at"])
    since = now()
    db.merge(KV(key="mail_fetch_since", value={"at": since.isoformat()}))
    log.info("first mail fetch: only mail received from %s on is taken", since.isoformat())
    return since


def _parse_time(value: str | None) -> datetime | None:
    try:
        at = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _received(m: dict) -> datetime | None:
    return _parse_time(m.get("receivedDateTime"))


def fetch_mail(db: Session, payload: dict) -> None:
    """The delta cursor always moves on. A message that fails goes on a retry list and is fetched
    again by id on the next poll, so one bad email never holds up the rest of the inbox. After
    MAIL_MAX_ATTEMPTS it is logged in kv.mail_dead and becomes a warning story on the desk (app/services/missed.py).
    Reads the Inbox and MAIL_EXTRA_FOLDERS; a forgotten delta link restarts that folder's sync (_pull_folder).
    Only mail received at or after mail_fetch_since() is taken; older mail is skipped without a trace."""
    since = mail_fetch_since(db)
    retry_row = db.get(KV, "mail_retry")
    retry = _retry_list(retry_row)
    messages: list[dict] = []
    links: dict[str, str] = {}
    for folder in mail_folders():
        try:
            got, links[folder] = _pull_folder(db, folder, since)
        except Exception as e:
            if folder == "inbox":
                raise
            log.warning("mail folder %s not read this time: %s: %s", folder, type(e).__name__, e)
            continue
        messages += got
    seen: set[str] = set()  # an email moved between folders between two polls comes twice
    messages = [m for m in messages if not (m["id"] in seen or seen.add(m["id"]))]
    in_delta = {m["id"] for m in messages}
    for message_id, entry in list(retry.items()):  # the cut-off applies to retries too: no fetch, no ingest
        received = _parse_time(entry.get("received"))
        if received is not None and received < since:
            retry.pop(message_id)
    for message_id in [i for i in retry if i not in in_delta]:
        try:
            messages.append(mail.get_message(message_id))
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:  # deleted from the inbox since
                retry.pop(message_id)
            else:
                _mail_failed(db, retry, message_id, e)
        except Exception as e:
            _mail_failed(db, retry, message_id, e)

    new_titles: list[str] = []
    old = [m for m in messages if (_received(m) or since) < since]
    if old:
        log.info("skipped %s email(s) received before %s", len(old), since.isoformat())
        for m in old:
            retry.pop(m.get("id"), None)
    messages = [m for m in messages if (_received(m) or since) >= since]
    db.commit()  # keep what came before the loop (mail_fetch_since, mail_dead) whatever a message does
    for m in messages:
        # One transaction per message: the row locks it takes (a sent-back item it reopens) are released at once,
        # not held for the whole poll. A crash mid-batch is safe: the delta link is stored only after the loop,
        # so the next poll sees these messages again and add_message skips the ones already stored.
        try:
            title = _ingest_mail(db, m)
            db.commit()
        except Exception as e:
            db.rollback()  # undoes only this message
            log.warning("mail %s failed: %s: %s", m.get("id"), type(e).__name__, e)
            _mail_failed(db, retry, m["id"], e, received=_received(m), about=m)
            continue
        retry.pop(m["id"], None)
        if title:
            new_titles.append(title)
    for folder, link in links.items():
        db.merge(KV(key=_delta_key(folder), value={"link": link}))
    db.merge(KV(key="mail_retry", value=retry))
    record_fetch(db, "outlook", new_titles, always=bool(payload.get("manual")))


def _retry_list(row: KV | None) -> dict[str, dict]:
    """A copy of kv.mail_retry, entries too: changing the loaded JSON in place would leave the row looking unchanged,
    so db.merge() would not save it (attempts never counted up and a bad email was retried for 24 h)."""
    return {k: dict(v) for k, v in (row.value if row else {}).items()}


def mail_folders() -> list[str]:
    """The Inbox and MAIL_EXTRA_FOLDERS (Junk by default): mail a rule or the spam filter moved is read too."""
    extra = [f.strip() for f in get_settings().mail_extra_folders.split(",") if f.strip()]
    return ["inbox", *[f for f in extra if f.lower() != "inbox"]]


def _delta_key(folder: str) -> str:
    return "mail_delta" if folder == "inbox" else f"mail_delta:{folder}"


def _pull_folder(db: Session, folder: str, since: datetime) -> tuple[list[dict], str]:
    """New mail in one folder. When Graph has forgotten the stored delta link (a long outage), the sync starts again
    from two hours before the last email stored, so nothing in the gap is skipped; emails already stored are skipped
    by add_message."""
    state = db.get(KV, _delta_key(folder))
    link = state.value["link"] if state else None

    def pull(delta_link, start):
        if folder == "inbox":
            return mail.inbox_delta(delta_link, since=start)
        return mail.folder_delta(folder, delta_link, since=start)

    try:
        return pull(link, since)
    except mail.SyncExpired as e:
        last = db.scalar(select(func.max(Message.received_at)).where(Message.source == "outlook"))
        restart = max(since, last - timedelta(hours=2)) if last else since
        log.error("mail sync of %s had to start again (%s); reading from %s", folder, e, restart.isoformat())
        return pull(None, restart)


def _inline_photo(a: dict) -> bool:
    """A photo pasted into the email body (kept), not a logo or icon (left out)."""
    return ((a.get("contentType") or "").lower().startswith("image/")
            and (a.get("size") or 0) >= get_settings().mail_inline_min_kb * 1024)


def _ingest_mail(db: Session, m: dict) -> str | None:
    """One email -> item, message and attachment jobs. Returns the headline when it started a new item."""
    sender = ((m.get("from") or {}).get("emailAddress") or {})
    address = (sender.get("address") or "").lower()
    received = _received(m)
    if received is None:
        raise ValueError(f"receivedDateTime missing or not a date: {m.get('receivedDateTime')!r}")
    # Ask Graph before add_message: no network call while this transaction may hold an item's row lock
    attachments = mail.list_attachments(m["id"]) if m.get("hasAttachments") else []
    result = add_message(
        db, source="outlook", external_id=m["id"], sender_contact=address, sender_name=sender.get("name"),
        text=mail.clean_body((m.get("body") or {}).get("content", "")), received_at=received,
        raw={k: m.get(k) for k in ("subject", "internetMessageId", "conversationId", "body")},
        conversation_key=m.get("conversationId") or m["id"], reporter=find_reporter(db, email=address),
        subject=m.get("subject"),
    )
    if result is None:
        return None
    item, message, created = result
    if attachments:
        for a in attachments:
            kind = a.get("@odata.type", "")
            if a.get("isInline") and not _inline_photo(a):
                continue  # signature logos and icons; a pasted photo (MAIL_INLINE_MIN_KB or bigger) is kept
            if kind.endswith("referenceAttachment"):  # OneDrive/SharePoint link, not a file
                add_media(db, item, source="outlook", state="link_only", message=message,
                          original_name=a.get("name"), received_at=received)
                continue
            if _too_big(a.get("size")):
                media = add_media(db, item, source="outlook", state="failed", message=message,
                                  original_name=a.get("name"), content_type=a.get("contentType"),
                                  external_ref=f"{m['id']}/{a['id']}", size_bytes=a.get("size"), received_at=received)
                media.error = _too_big_note()
                continue
            media = add_media(db, item, source="outlook", state="downloading", message=message,
                              original_name=a.get("name"), content_type=a.get("contentType"),
                              external_ref=f"{m['id']}/{a['id']}", size_bytes=a.get("size"), received_at=received)
            enqueue(db, "fetch_mail_attachment", {"media_id": str(media.id)})
    item_changed(db, item, "item.created" if created else "item.updated")
    schedule_finalize(db, item, delay=5)
    return item.headline if created else None


def _mail_failed(db: Session, retry: dict[str, dict], message_id: str, error: Exception,
                 received: datetime | None = None, about: dict | None = None) -> None:
    entry = retry.get(message_id) or {"attempts": 0, "first_failed_at": now().isoformat()}
    if received is not None:
        entry["received"] = received.isoformat()  # so a later cut-off drops it without fetching it again
    if about:  # what the desk is told if it is given up
        sender = ((about.get("from") or {}).get("emailAddress") or {})
        entry["subject"] = (about.get("subject") or "")[:200]
        entry["from"], entry["name"] = (sender.get("address") or "").lower(), sender.get("name")
    if not mail.is_transient(error):
        entry["attempts"] += 1
    entry["error"] = f"{type(error).__name__}: {error}"[:300]
    expired = now() - datetime.fromisoformat(entry["first_failed_at"]) > MAIL_GIVE_UP_AFTER
    if entry["attempts"] < MAIL_MAX_ATTEMPTS and not expired:
        retry[message_id] = entry
        return
    retry.pop(message_id, None)
    log.error("mail %s could not be stored after %s attempts: %s", message_id, entry["attempts"], entry["error"])
    try:  # the desk sees it as a warning story instead of it vanishing (owner, 2 Dec 2026)
        with db.begin_nested():
            missed.warning_story(db, source="outlook", external_id=message_id, sender_contact=entry.get("from"),
                                 sender_name=entry.get("name"), received_at=_parse_time(entry.get("received")),
                                 title=entry.get("subject") or entry.get("from") or "an email",
                                 text=f"Subject: {entry.get('subject') or '-'}\nFrom: {entry.get('from') or '-'}",
                                 error=entry["error"])
    except Exception:
        log.exception("warning story for mail %s failed; it stays in kv mail_dead", message_id)
    dead = db.get(KV, "mail_dead")
    entries = list(dead.value.get("messages", [])) if dead else []
    entries.append({"id": message_id, **entry, "dropped_at": now().isoformat()})
    db.merge(KV(key="mail_dead", value={"messages": entries[-MAIL_DEAD_KEEP:]}))


def fetch_mail_attachment(db: Session, payload: dict) -> None:
    media = db.get(Media, payload["media_id"])
    if media is None or media.state != "downloading":
        return
    message_id, attachment_id = media.external_ref.split("/", 1)
    try:
        _to_storage(db, media, mail.stream_attachment(message_id, attachment_id), media.content_type)
    except httpx.HTTPStatusError as e:
        if e.response.status_code not in (405, 415):
            raise
        # A OneDrive/SharePoint link or a forwarded item that Graph cannot hand over as a file
        media.state, media.error = "link_only", "A link, not a file. Open the email in Outlook to get it."
        item = db.get(Item, media.item_id)
        if item:
            item_changed(db, item)


# --- housekeeping -----------------------------------------------------------------------------

def purge_storage(db: Session, payload: dict) -> None:
    rows = db.scalars(select(Media).where(Media.state == "on_ftp", Media.storage_deleted_at.is_(None)).limit(200)).all()
    if rows:
        storage.delete([m.storage_key for m in rows])
        for m in rows:
            m.storage_deleted_at = now()


def purge_previews(db: Session, payload: dict) -> None:
    """Thumbnails and previews past their keep time (THUMB_KEEP_DAYS, PREVIEW_KEEP_DAYS) leave Storage."""
    deleted = previews.purge(db)
    deleted += footage_previews.purge(db)
    footage_previews._prune_cache()  # local copies past FOOTAGE_PREVIEW_CACHE_DAYS (where this worker serves too)
    if deleted:
        log.info("purged %s expired thumbnail/preview file(s)", deleted)


# --- FTP footage ------------------------------------------------------------------------------------

def footage_scan(db: Session, payload: dict) -> None:
    """Check every item that is due (waiting, or found and still inside its wait window). FTP work happens
    with no row locked; each result is written under a short FOR UPDATE, so a desk edit in between wins."""
    at = now()
    ids = footage.due_ids(db, at)
    if not ids:
        return
    db.commit()  # nothing held while we talk to the FTP server
    remote = ftp.connect()
    try:
        lister = footage.Lister(remote)
        for item_id in ids:
            item = db.get(Item, item_id)
            if item is None:
                continue
            try:
                match = footage.compute(lister, item)
            except Exception as e:  # one odd folder must not stop the scan
                log.warning("footage check for %s failed: %s: %s", item_id, type(e).__name__, e,
                            extra={"slug": item.slug, "item_id": str(item_id)})
                db.rollback()
                # Counts as a check, or an unreadable folder would be tried again on every scan
                db.execute(update(Item).where(Item.id == item_id).values(footage_checked_at=now()))
                db.commit()
                continue
            db.rollback()  # drop the unlocked copy; re-read under a lock
            item = db.get(Item, item_id, with_for_update=True, populate_existing=True)
            if item is None or item.footage_status not in ("waiting", "found"):
                db.rollback()
                continue
            if footage.apply(item, match, now()):
                item_changed(db, item)
            footage_previews.queue(db, item)  # new or changed files only; an unchanged list queues nothing
            db.commit()
    finally:
        remote.close()


def desk_media_previews(db: Session, payload: dict) -> None:
    """The thumbnail and preview of a file the desk attached from the PC (app/api/desk.py complete_upload), read back
    from Storage: the API stores the file, this worker makes what a WhatsApp file gets right after its download
    (_to_storage). On the previews queue, so a long transcode never delays an intake download or an FTP upload.
    A file already gone to the FTP (approved and saved first) gets none: nothing is read from the newsroom drive."""
    media = db.get(Media, payload["media_id"])
    if media is None or media.state != "in_storage" or media.storage_deleted_at is not None or media.thumb_key:
        return
    workdir = tempfile.mkdtemp(prefix="vai-")
    try:
        try:
            local = storage.download(media.storage_key, os.path.join(workdir, "f"))
        except (OSError, httpx.HTTPError) as e:  # moved to the FTP meanwhile: the file is safe there, only no preview
            log.info("no preview for desk file %s: %s", media.id, e, extra={"item_id": str(media.item_id)})
            return
        previews.attach(db, media, local.path)  # logs and swallows its own failures
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _picked(payload: dict) -> footage_previews.Picked | None:
    """A folder picked in New story, before there is an item."""
    return footage_previews.Picked(payload["path"], payload["files"]) if "path" in payload else None


def make_footage_previews(db: Session, payload: dict) -> None:
    """Thumbnails and 480p clips of one item's FTP footage, one file at a time (queue "previews")."""
    footage_previews.run(db, payload.get("item_id"), _picked(payload))


def footage_previews_failed(db: Session, payload: dict, error: str) -> None:
    """The job gave up (last attempt, or the FTP stayed down): its files still pending are marked failed."""
    footage_previews.failed(db, payload.get("item_id"), error, _picked(payload))


def cleanup(db: Session, payload: dict) -> None:
    db.execute(delete(Event).where(Event.created_at < now() - timedelta(hours=24)))
    db.execute(delete(Job).where(Job.status == "done", Job.updated_at < now() - timedelta(days=7)))
    db.execute(delete(FeedLog).where(FeedLog.at < now() - timedelta(days=90)))
    # Ops log (dev-docs/ops-logs-contract.md): lines OPS_LOG_KEEP_DAYS, processes not heard from in 7 days
    db.execute(delete(OpsLog).where(OpsLog.at < now() - timedelta(days=max(1, get_settings().ops_log_keep_days))))
    db.execute(delete(OpsHeartbeat).where(OpsHeartbeat.beat_at < now() - timedelta(days=7)))
    # Sign-ins (dev-docs/ops-status-contract.md section 5): 90 days
    db.execute(delete(LoginEvent).where(LoginEvent.at < now() - timedelta(days=LOGIN_EVENT_KEEP_DAYS)))
    # WhatsApp ticks that came before their reply, whose reply never came (no story for it): app/api/webhooks.py
    from app.api.webhooks import PENDING_TICK_HOURS, PENDING_TICK_PREFIX
    db.execute(delete(KV).where(KV.key.startswith(PENDING_TICK_PREFIX, autoescape=True),
                                KV.updated_at < now() - timedelta(hours=PENDING_TICK_HOURS)))
    from app.services import message_edits
    for prefix in (message_edits.FIRST_PREFIX, message_edits.DELETED_PREFIX):
        db.execute(delete(KV).where(KV.key.startswith(prefix, autoescape=True),
                                    KV.updated_at < now() - timedelta(days=message_edits.KEEP_DAYS)))
    # The desk's file uploads left unfinished for a day: their parts leave the disk (app/services/desk_uploads.py)
    from app.services import desk_uploads
    desk_uploads.purge_stale(db, now())


def mail_reconcile(db: Session, payload: dict) -> None:
    """The hourly mailbox check: every email the mailbox holds from the last MAIL_RECONCILE_HOURS (not before
    MAIL_FETCH_SINCE) that is not stored goes on the retry list, so the next fetch_mail reads it by id. Catches what
    the delta sync skipped for any reason. Emails already turned into a warning story are left alone."""
    s = get_settings()
    end = now() - timedelta(minutes=10)  # the newest ones are the regular poll's
    start = max(mail_fetch_since(db), end - timedelta(hours=s.mail_reconcile_hours))
    if start >= end:
        return
    found: dict[str, str] = {}
    for folder in mail_folders():
        try:
            found.update(mail.message_ids(folder, start, end))
        except Exception as e:
            if folder == "inbox":
                raise
            log.warning("mailbox check skipped folder %s: %s: %s", folder, type(e).__name__, e)
    ids = list(found)
    stored = set(db.scalars(select(Message.external_id).where(Message.source == "outlook",
                                                              Message.external_id.in_(ids)))) if ids else set()
    warned = set(db.scalars(select(Item.conversation_key).where(
        Item.conversation_key.in_([f"unread:outlook:{i}"[:300] for i in ids])))) if ids else set()
    retry_row = db.get(KV, "mail_retry")
    retry = _retry_list(retry_row)
    missing = [i for i in ids if i not in stored and i not in retry and f"unread:outlook:{i}"[:300] not in warned]
    for i in missing:
        retry[i] = {"attempts": 0, "first_failed_at": now().isoformat(), "received": found[i],
                    "error": "not stored: found by the hourly mailbox check"}
    db.merge(KV(key="mail_retry", value=retry))
    db.merge(KV(key="mail_reconcile", value={"at": now().isoformat(), "checked": len(ids), "missing": len(missing)}))
    if missing:
        log.error("mailbox check: %s of %s email(s) since %s were not stored; queued to fetch again", len(missing),
                  len(ids), start.isoformat())


def retry_intake_failures(db: Session, payload: dict) -> None:
    """Every few minutes: WhatsApp messages that failed to store are stored again (a warning story after
    INTAKE_RETRY_HOURS), and a long WhatsApp silence in the daytime is logged as an error."""
    from app.api.webhooks import store_one

    done = missed.retry_whatsapp(db, store_one)
    if done["stored"] or done["warned"]:
        log.info("kept WhatsApp messages: %s stored now, %s turned into warning stories", done["stored"], done["warned"])
    if get_settings().whatsapp_app_secret:
        missed.silence_check(db)


def duplicate_check(db: Session, payload: dict) -> None:
    from app.services import duplicates

    duplicates.run(db, payload["item_id"])
    if get_settings().brain_dedup_enabled:  # stage B's exact check needs no embedding
        from app.brain import dedup
        item = db.get(Item, payload["item_id"])
        if item is not None:
            dedup.suggest(db, item)


def brain_embed(db: Session, payload: dict) -> None:
    """gpu queue: the story's bge-m3 embedding, then stage B with it (BRAIN_EMBEDDINGS_ENABLED / BRAIN_DEDUP_ENABLED)."""
    from app.brain import dedup, embedder
    from app.services.duplicates import RECHECKS
    item = db.get(Item, payload["item_id"])
    if item is None or not get_settings().brain_embeddings_enabled:
        return
    # A desk edit made while the model works is skipped by the queue (this job's dedupe key), so the job checks
    # itself: it embeds again when the text changed meanwhile (review R1)
    for _ in range(RECHECKS):
        text_seen = (item.headline, item.body)
        vector = embedder.embed(f"{item.headline or ''}\n{item.body or ''}")
        db.refresh(item)  # read committed: an edit saved while the model ran is seen here
        if (item.headline, item.body) == text_seen:
            break
    else:
        # still being edited: keep no vector of old text; try again once the typing has settled
        log.warning("item %s: text kept changing during %s embeddings; trying again shortly", item.id, RECHECKS,
                    extra={"item_id": str(item.id)})
        enqueue(db, "brain_embed", {"item_id": str(item.id)}, dedupe_key=f"brain_embed_again:{item.id}", delay=60)
        return
    item.embedding = vector
    db.flush()
    if get_settings().brain_dedup_enabled:
        dedup.suggest(db, item)


def portal_pull(db: Session, payload: dict) -> None:
    """Reporters' stories from the cloud portal (PORTAL_PULL_ENABLED); see app/services/portal_cloud.py."""
    from app.services import portal_cloud
    try:
        portal_cloud.pull(db)
    except portal_cloud.CloudError as e:
        raise RetryLater(60, f"portal cloud: {e}") from e
    except portal_cloud.CloudRefused as e:  # wrong key, missing table: fails, visibly, on the ops page
        raise GiveUp(f"portal cloud refused: {e}") from e


def camera_scan(db: Session, payload: dict) -> None:
    """Attach the camera ingest videos new stories name exactly (app/services/camera_links.py)."""
    from app.services import camera, camera_links
    try:
        added = camera_links.scan(db)
    except camera.Unreachable as e:
        log.warning("camera ingest not checked: %s", e)  # the next scan tries again
        return
    if added:
        log.info("attached %s camera video(s)", added)


def portal_status(db: Session, payload: dict) -> None:
    """A portal story's status, slug and FTP folder back to the reporter."""
    from app.services import portal_cloud
    item = db.get(Item, payload["item_id"])
    if item is None:
        return
    try:
        portal_cloud.push(db, item)
    except portal_cloud.CloudError as e:
        raise RetryLater(60, f"portal cloud: {e}") from e
    except portal_cloud.CloudRefused as e:
        raise GiveUp(f"portal cloud refused: {e}") from e


HANDLERS = {
    "finalize_item": (finalize_item, None),
    "ftp_upload": (ftp_upload, ftp_upload_failed),
    "ftp_rename": (ftp_rename, ftp_rename_failed),
    "portal_move": (portal_move, portal_move_failed),
    "fetch_whatsapp_media": (fetch_whatsapp_media, media_download_failed),
    "fetch_portal_media": (fetch_portal_media, media_download_failed),
    "fetch_mail": (fetch_mail, None),
    "fetch_mail_attachment": (fetch_mail_attachment, media_download_failed),
    "purge_storage": (purge_storage, None),
    "purge_previews": (purge_previews, None),
    "footage_scan": (footage_scan, None),
    "camera_scan": (camera_scan, None),
    "footage_previews": (make_footage_previews, footage_previews_failed),
    "desk_media_previews": (desk_media_previews, None),
    "cleanup": (cleanup, None),
    "duplicate_check": (duplicate_check, None),
    "brain_embed": (brain_embed, None),
    "portal_pull": (portal_pull, None),
    "portal_status": (portal_status, None),
    "mail_reconcile": (mail_reconcile, None),
    "retry_intake_failures": (retry_intake_failures, None),
}
