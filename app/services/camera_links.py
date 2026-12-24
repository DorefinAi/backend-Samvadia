"""The videos on the camera ingest drive that belong to a story (camera_links, 0028): added by the automatic match or by the
desk. Only links are kept; nothing on the drive is copied or changed. Finding the videos: app/services/camera.py."""
import logging
import uuid
from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope
from app.events import item_changed
from app.jobs import enqueue, now
from app.models import CameraLink, Item
from app.services import camera

log = logging.getLogger("camera")
SCAN_DAYS = 2  # the automatic match looks at stories this new: the card may be saved hours after the message
NOTE_NEAR = timedelta(hours=3)
NOTE_ONLY_CHARS = 400  # longer: a story of its own
NO_AUTO = ("rejected", "merged", "duplicate")


def _with_merged(ids):
    """These stories and the ones merged into them, as a subquery on items (indexed), never a walk over every link."""
    return select(Item.id).where(or_(Item.id.in_(ids), Item.merged_into.in_(ids)))


def of(db: Session, item_ids: list) -> dict:
    """{story id: its links, oldest first}, one query for a page. A merged story's links show on the story it is in."""
    if not item_ids:
        return {}
    out: dict = {}
    ids = set(item_ids)
    rows = db.execute(select(CameraLink, Item.merged_into).join(Item, Item.id == CameraLink.item_id)
                      .where(CameraLink.removed_at.is_(None), CameraLink.item_id.in_(_with_merged(ids)))
                      .order_by(CameraLink.created_at, CameraLink.path))
    for link, merged_into in rows:
        for owner in {link.item_id, merged_into} & ids:
            if link.path not in {x.path for x in out.get(owner, [])}:
                out.setdefault(owner, []).append(link)
    return out


def paths_for(db: Session, item: Item) -> list[str]:
    """The addresses the story text names for Octopus."""
    if not camera.enabled():
        return []
    return [camera.shown_path(x.path) for x in of(db, [item.id]).get(item.id, [])]


def add(db: Session, item: Item, video: camera.Video, how: str, user_id: uuid.UUID | None) -> bool:
    """Link one video; True when it is new. The desk can put back one it took off; the automatic match cannot."""
    values = dict(item_id=item.id, path=video.path, is_dir=video.is_dir, size_bytes=video.size,
                  modified_at=video.modified, how=how, added_by=user_id)
    stmt = insert(CameraLink).values(**values)
    if user_id is None:
        stmt = stmt.on_conflict_do_nothing(constraint="camera_links_once")
    else:
        stmt = stmt.on_conflict_do_update(
            constraint="camera_links_once", where=CameraLink.removed_at.is_not(None),
            set_={**{k: values[k] for k in ("size_bytes", "modified_at", "how", "added_by")},
                  "removed_at": None, "removed_by": None})
    return db.scalar(stmt.returning(CameraLink.id)) is not None


def remove(db: Session, item: Item, path: str, user_id: uuid.UUID) -> bool:
    """Take a video off the story, and off the stories merged into it, where the link may have come from."""
    rows = db.scalars(select(CameraLink).join(Item, Item.id == CameraLink.item_id)
                      .where(CameraLink.path == path, CameraLink.removed_at.is_(None),
                             or_(Item.id == item.id, Item.merged_into == item.id)).with_for_update(of=CameraLink)).all()
    for link in rows:
        link.removed_at, link.removed_by = now(), user_id
    return bool(rows)


def used_by(db: Session, paths: list[str], but: uuid.UUID | None) -> dict[str, list[str]]:
    """{path: the slugs (or headlines) of the other stories it is already on}."""
    out: dict[str, list[str]] = {}
    if paths:
        for path, slug, headline in db.execute(
                select(CameraLink.path, Item.slug, Item.headline).join(Item, Item.id == CameraLink.item_id)
                .where(CameraLink.path.in_(paths), CameraLink.removed_at.is_(None),
                       *(() if but is None else (Item.id != but, or_(Item.merged_into.is_(None), Item.merged_into != but))))
                .order_by(CameraLink.created_at)):
            out.setdefault(path, []).append(slug or (headline or "")[:80] or "a story without a slug")
    return out


def notes_near(db: Session, item: Item) -> str:
    """Ingest notes the same reporter sent as a message of their own around this story ("PTC camera ingest mein hai"):
    they became a short story apart. Only used for suggestions, the desk confirms."""
    if item.reporter_id is None:
        return ""
    rows = db.execute(select(Item.headline, Item.body).where(
        Item.reporter_id == item.reporter_id, Item.id != item.id, func.length(Item.body) < NOTE_ONLY_CHARS,
        Item.received_at.between(item.received_at - NOTE_NEAR, item.received_at + NOTE_NEAR)).limit(20))
    return "\n".join(f"{headline or ''}\n{body or ''}" for headline, body in rows if camera.notes(body or headline or ""))


def hits_for(item: Item, found: list[camera.Video], extra: str = "") -> list[camera.Hit]:
    return camera.match(found, text=f"{item.body or ''}\n{extra}", headline=item.headline, slugs=(item.slug, item.reporter_slug),
                        reporter=item.reporter.name if item.reporter else item.sender_name)


def queue_scan() -> None:
    """The periodic job, on the "checks" queue: a slow drive never holds up mail, WhatsApp or uploads."""
    with session_scope() as db:
        enqueue(db, "camera_scan", {}, dedupe_key="camera_scan", queue="checks", max_attempts=1)


def scan(db: Session) -> int:
    """Attach the videos named exactly in new stories. Returns how many were added. Reads no story's text from the camera
    drive and holds no row while it lists it."""
    if not camera.enabled() or not get_settings().camera_auto:
        return 0
    rows = db.execute(
        select(Item.id, Item.received_at, Item.parsed, Item.headline, Item.body, Item.slug, Item.reporter_slug)
        .where(Item.received_at >= now() - timedelta(days=SCAN_DAYS), Item.kind == "story",
               Item.review_state.not_in(NO_AUTO))).all()
    known: dict = {}
    # Removed ones too, and those of merged pieces: the desk took a video off the story, whichever piece it came with
    for item_id, merged_into, path in db.execute(
            select(CameraLink.item_id, Item.merged_into, CameraLink.path).join(Item, Item.id == CameraLink.item_id)
            .where(CameraLink.item_id.in_(_with_merged([r.id for r in rows])))):
        known.setdefault(item_id, set()).add(path)
        known.setdefault(merged_into, set()).add(path)
    db.commit()  # nothing held while the drive answers
    added = 0
    for r in rows:
        found = camera.videos(camera.days_for(r.received_at, r.parsed))  # listings are cached for the whole scan
        hits = camera.sure(camera.exact(found, text=r.body, headline=r.headline, slugs=(r.slug, r.reporter_slug)))
        hits = [h for h in hits if h.video.path not in known.get(r.id, ())]
        if not hits:
            continue
        item = db.get(Item, r.id, with_for_update=True, populate_existing=True)
        if item is None or item.review_state in NO_AUTO:  # decided meanwhile
            db.rollback()
            continue
        new = [h for h in hits if add(db, item, h.video, h.level, None)]
        for h in new:
            log.info("slug %s: camera video attached (%s): %s", item.slug, h.level, h.video.path,
                     extra={"slug": item.slug, "item_id": str(item.id)})
        if new:
            item_changed(db, item, reporter=False, portal=False)
        db.commit()
        added += len(new)
    return added
