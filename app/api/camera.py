"""Camera ingest on the desk: the videos on the camera drive that belong to a story, suggestions, and the picker. The drive is
only read (app/services/camera.py); a link is all that is saved."""
import uuid
from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.desk import _item
from app.db import get_db
from app.events import item_changed
from app.jobs import now
from app.models import Audit, Item
from app.security import Caller, require
from app.serialize import item_out
from app.services import camera, camera_links, camera_stills, footage_search
from app.services.translit import transliterate

router = APIRouter(prefix="/desk", tags=["camera ingest"])
_view = require("desk.view", ("page.inbox",))
_review = require("desk.review", ("page.inbox",))
MAX_SUGGESTIONS = 6
MAX_RESULTS = 200


def _on() -> None:
    if not camera.enabled():
        raise HTTPException(404, "Camera ingest is not connected.")


def _videos(days, fresh: bool = False) -> list[camera.Video]:
    try:
        return camera.videos(days, fresh)
    except camera.Unreachable:
        raise HTTPException(502, "The camera ingest drive does not answer. Try again in a minute.") from None


def _video(path: str, fresh: bool = False) -> camera.Video:
    _on()
    try:
        video = camera.video_at(path, fresh)
    except camera.Unreachable:
        raise HTTPException(502, "The camera ingest drive does not answer. Try again in a minute.") from None
    if video is None:
        raise HTTPException(404, "This video is not on the camera drive any more.")
    return video


def _out(v: camera.Video, level: str | None, used: dict[str, list[str]]) -> dict:
    return {"path": v.path, "name": v.name, "shown_path": camera.shown_path(v.path), "day": v.day.isoformat(),
            "dir": v.is_dir, "size": v.size, "modified": v.modified.isoformat() if v.modified else None,
            "match": level, "used_by": used.get(v.path, [])}


def _story(db: Session, item_id: uuid.UUID) -> Item:
    _on()
    return _item(db, item_id)


@router.get("/items/{item_id}/camera")
def suggestions(item_id: uuid.UUID, caller: Caller = Depends(_view), db: Session = Depends(get_db)):
    """What the message says about ingest, the linked videos no longer on the drive, and the likely ones not linked."""
    item = _story(db, item_id)
    linked = camera_links.of(db, [item.id]).get(item.id, [])
    days = camera.days_for(item.received_at, item.parsed)
    have = {x.path for x in linked}
    db.rollback()  # no database connection is held while the drive answers
    found = _videos(days)
    missing = []
    for path in have - {v.path for v in found}:
        try:
            if camera.video_at(path) is None:
                missing.append(path)
        except camera.Unreachable:
            pass  # not known: do not call it missing
    said = camera.notes(f"{item.headline}\n{item.body}")
    hits = [h for h in camera_links.hits_for(item, found, camera_links.notes_near(db, item)) if h.video.path not in have]
    good = [h for h in hits if h.level != "maybe"]
    if not good and said and len(hits) == 1 and not have:
        good = hits  # a weak match is worth showing only when the message says ingest and nothing else fits
    hits = good[:MAX_SUGGESTIONS]
    used = camera_links.used_by(db, [h.video.path for h in hits], item.id)
    return {"note": said[0] if said else None, "missing": sorted(missing),
            "suggestions": [_out(h.video, h.level, used) for h in hits]}


@router.get("/items/{item_id}/camera/videos")
def browse(item_id: uuid.UUID, q: str = Query("", max_length=200), day: date | None = None,
           days: Literal["0", "1", "3", "7"] = "0", unused: bool = False, fresh: bool = False,
           caller: Caller = Depends(_review), db: Session = Depends(get_db)):
    """The picker: every video of a day (default the story's own) and `days` around it, the likely ones first, then the
    newest. q: only names holding every word. unused: only videos on no story yet."""
    item = _story(db, item_id)
    return _browse(db, item, day or footage_search.received_day_of(item.received_at), q, int(days), unused, fresh)


@router.get("/camera/videos")
def browse_new(q: str = Query("", max_length=200), day: date | None = None, days: Literal["0", "1", "3", "7"] = "0",
               unused: bool = False, fresh: bool = False, caller: Caller = Depends(_review), db: Session = Depends(get_db)):
    """The same list with no story yet (New story): today's videos unless a day is given, newest first."""
    _on()
    return _browse(db, None, day or footage_search.received_day_of(now()), q, int(days), unused, fresh)


def _browse(db: Session, item: Item | None, centre: date, q: str, n: int, unused: bool, fresh: bool) -> dict:
    if not date(2020, 1, 1) <= centre <= date(2100, 1, 1):
        raise HTTPException(422, "Bad date.")
    db.rollback()  # no database connection is held while the drive answers
    found = _videos({centre + timedelta(days=x) for x in range(-n, n + 1)}, fresh)
    level = {h.video.path: h for h in camera_links.hits_for(item, found)} if item is not None else {}
    wanted = [w for w in (camera.key(w) for w in transliterate(q).split()) if w]
    if wanted or q.strip():
        found = [v for v in found if wanted and all(w in camera.key(v.stem) for w in wanted)]
    used = camera_links.used_by(db, [v.path for v in found], item.id if item is not None else None)
    if unused:
        found = [v for v in found if v.path not in used]
    found.sort(key=lambda v: -(level[v.path].score if v.path in level else 0))  # stable: newest first within a score
    return {"day": centre.isoformat(), "total": len(found),
            "results": [_out(v, level[v.path].level if v.path in level else None, used) for v in found[:MAX_RESULTS]]}


class CameraIn(BaseModel):
    path: str = Field(min_length=1, max_length=1000)


def _answer(db: Session, item: Item, caller: Caller, before: list, action: str) -> dict:
    after = [x.path for x in camera_links.of(db, [item.id]).get(item.id, [])]
    db.add(Audit(actor_id=caller.user.id, action=action, target_type="item", target_id=str(item.id),
                 before={"camera": before}, after={"camera": after}))
    if after != before:
        _tell_octopus(db, item, caller)
    item_changed(db, item, reporter=False, portal=False)
    db.commit()
    return {"item": item_out(item, full=caller.can("page.inbox"), desk=True)}


def _tell_octopus(db: Session, item: Item, caller: Caller) -> None:
    """A video put on (or taken off) a story already sent: Octopus gets the story again with its camera lines, as an
    update under the same slug (owner, 26 Dec 2026). The video itself is never copied: it stays on the camera drive."""
    from app.stories import create_story, latest_story

    if item.review_state != "approved":
        return
    last = latest_story(db, item)
    if last is None or last.kind == "kill":
        return
    story = create_story(db, item, caller.user, "update")
    db.add(Audit(actor_id=caller.user.id, action="story.update", target_type="item", target_id=str(item.id),
                 after={"story_id": str(story.id), "version": story.version, "why": "camera"}))


@router.post("/items/{item_id}/camera")
def add(item_id: uuid.UUID, body: CameraIn, caller: Caller = Depends(_review), db: Session = Depends(get_db)):
    """Put a video on the story. The file stays on the camera drive."""
    video = _video(body.path)  # before the lock: nothing is held while the drive answers
    item = _item(db, item_id, lock=True, caller=caller)
    before = [x.path for x in camera_links.of(db, [item.id]).get(item.id, [])]
    camera_links.add(db, item, video, "desk", caller.user.id)
    return _answer(db, item, caller, before, "item.camera_add")


@router.post("/items/{item_id}/camera/remove")
def remove(item_id: uuid.UUID, body: CameraIn, caller: Caller = Depends(_review), db: Session = Depends(get_db)):
    """Take a video off the story (the file is not touched). The automatic match will not add it again."""
    _on()
    item = _item(db, item_id, lock=True, caller=caller)
    before = [x.path for x in camera_links.of(db, [item.id]).get(item.id, [])]
    if not camera_links.remove(db, item, body.path, caller.user.id):
        raise HTTPException(404, "This video is not on the story.")
    return _answer(db, item, caller, before, "item.camera_remove")


@router.get("/camera/{kind}")
def preview(kind: Literal["still", "clip"], path: str = Query(max_length=1000), caller: Caller = Depends(_view),
            db: Session = Depends(get_db)):
    """A picture, or the first 20 seconds, of one video."""
    db.rollback()  # the connection goes back before ffmpeg works
    video = _video(path)
    try:
        made = camera_stills.make(video, clip=kind == "clip")
    except camera_stills.Busy:
        raise HTTPException(503, "Other previews are being made. Try again in a moment.") from None
    except (camera_stills.NotMade, camera.Unreachable):
        raise HTTPException(404, "No preview could be made of this video.") from None
    return FileResponse(made, media_type="video/mp4" if kind == "clip" else "image/jpeg",
                        headers={"Cache-Control": "private, max-age=3600"})

