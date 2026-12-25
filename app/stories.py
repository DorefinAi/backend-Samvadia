"""Stories: what the desk publishes to Octopus. Approve creates version 1; Update and Kill add versions.

A story waits until the item's files are on FTP, then enters the feed (state ready, published_at set),
so Octopus never gets a story whose FTP folder is still empty.
"""
import logging
import posixpath
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.events import emit
from app.jobs import now
from app.models import FeedLog, Item, Location, Story, User
from app.services import camera_links
from app.services.rss import description_for, guid_for, read_seconds, title_for

log = logging.getLogger("stories")


def _slug_city(slug: str | None) -> str:
    """The city part of DDMMYY_CITY_SUBJECT_TYPE_REPORTER, for a hand-typed slug on a story with no reporter."""
    parts = (slug or "").split("_")
    return parts[1] if len(parts) > 2 else ""


def location_for(db: Session, item: Item) -> tuple[str, str, str]:
    """(code, English name, Hindi name) of the place Octopus is given: the district whose folder the story is saved in
    (owner, 25 Dec 2026). A location that shares that folder (Salumbar in Udaipur) is kept; without a district, the story's
    location, else its reporter's."""
    code = item.city_code or item.district_code or (item.reporter.city_code if item.reporter else "") or ""
    if item.district is not None and code != item.district_code:
        city = db.get(Location, code)
        if city is None or not city.ftp_folder or city.ftp_folder.casefold() != (item.district.ftp_folder or "").casefold():
            code = item.district_code
    if not code and db.get(Location, _slug_city(item.slug) or "-") is not None:
        code = _slug_city(item.slug)
    loc = db.get(Location, code) if code else None
    if loc is None:
        return code, code, code
    return code, loc.name, loc.name_hi or loc.name


def ftp_path_for(item: Item) -> str | None:
    """The folder the FTP line names: the reporter's own footage when it was found or picked on the FTP, else the
    folder the story's files go to (FTP_BASE_DIR/<slug>)."""
    if item.footage_status in ("found", "manual") and item.footage_path:
        return item.footage_path
    if item.ftp_folder:
        return item.ftp_folder
    if get_settings().save_in_districts_only:
        return None  # nothing is ever saved in FTP_BASE_DIR: no folder yet, no line
    return posixpath.join(get_settings().ftp_base_dir, item.slug) if item.slug else None


def latest_story(db: Session, item: Item) -> Story | None:
    return db.scalar(select(Story).where(Story.item_id == item.id).order_by(Story.version.desc()).limit(1))


UNKNOWN_REPORTER = "अज्ञात"  # Hindi: unknown


def story_text(db: Session, item: Item, kind: str, replaces_slug: str | None) -> str:
    _, _, city_hi = location_for(db, item)
    reporter = item.reporter
    # Only a reporter from the list is named; a sender's WhatsApp profile name never reaches the feed (5 Dec 2026)
    reporter_name = (reporter.name_hi or reporter.name) if reporter else UNKNOWN_REPORTER
    return description_for(kind=kind, city_hi=city_hi, body=item.body, reporter=reporter_name,
                           replaces_slug=replaces_slug, ftp_path=ftp_path_for(item), priority=item.priority or "normal",
                           camera=camera_links.paths_for(db, item))


def create_story(db: Session, item: Item, user: User, kind: str) -> Story:
    previous = latest_story(db, item)
    version = (previous.version if previous else 0) + 1
    _, district, _ = location_for(db, item)
    description = story_text(db, item, kind, previous.slug if previous else None)
    story_id = uuid.uuid4()  # the GUID is built from it
    story = Story(
        id=story_id, org_id=get_settings().org_id, item_id=item.id, version=version, kind=kind,
        replaces_id=previous.id if previous else None, slug=item.slug,
        title=title_for(item.slug, kind, item.priority), description=description, district=district,
        guid=guid_for(story_id, version), read_seconds=read_seconds(description),
        state="waiting", created_by=user.id,
    )
    db.add(story)
    db.flush()
    # A kill carries no files; anything else waits for the FTP upload to finish.
    if kind == "kill" or item.intake_state == "on_ftp":
        publish(db, story)
    return story


def publish(db: Session, story: Story) -> None:
    story.state, story.published_at = "ready", now()
    log.info("slug %s: %s v%s in the RSS feed", story.slug, story.kind, story.version,
             extra={"slug": story.slug, "item_id": str(story.item_id)})
    emit(db, "desk", "story.ready", {"item_id": str(story.item_id), "story_id": str(story.id),
                                     "guid": story.guid, "title": story.title})


def release_waiting(db: Session, item: Item) -> None:
    """Called when an item's files reach FTP (or its footage was found there): its waiting stories enter the feed. Their
    text is written again first, so the FTP line names the folder the files are really in."""
    for story in db.scalars(select(Story).where(Story.item_id == item.id, Story.state == "waiting")
                            .order_by(Story.version)):
        if story.kind != "kill":
            replaced = db.get(Story, story.replaces_id) if story.replaces_id else None
            story.description = story_text(db, item, story.kind, replaced.slug if replaced else None)
            story.read_seconds = read_seconds(story.description)
        publish(db, story)


def collected_at_subquery():
    """First successful feed fetch at or after the story went live: our proof Octopus has it."""
    return (select(func.min(FeedLog.at))
            .where(FeedLog.status.in_((200, 304)), FeedLog.at >= Story.published_at)
            .correlate(Story).scalar_subquery())
