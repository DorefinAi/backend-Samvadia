"""Live updates. emit() writes a row in the caller's transaction; /events streams new rows."""
from sqlalchemy.orm import Session

from app.models import Event, Item


def emit(db: Session, app: str, type_: str, payload: dict) -> None:
    db.add(Event(app=app, type=type_, payload=payload))


def item_changed(db: Session, item: Item, type_: str = "item.updated", *, reporter: bool = True,
                 portal: bool = True) -> None:
    """Tell the desk, (reporter=True) the reporter who filed it, and (portal=True) the cloud portal, that an item
    moved."""
    payload = {
        "item_id": str(item.id), "intake_state": item.intake_state, "review_state": item.review_state,
        "slug": item.slug, "reporter_id": str(item.reporter_id) if item.reporter_id else None,
    }
    emit(db, "desk", type_, payload)
    if reporter and item.reporter_id:
        emit(db, "reporter", "report.status", payload)
    if portal:
        from app.services import portal_cloud  # late: keeps this module free of the portal's imports
        # a cloud-portal story, or a story cloud-portal stories were merged into (any source): the status back to
        # the reporter (when switched on)
        portal_cloud.queue_push(db, item)
