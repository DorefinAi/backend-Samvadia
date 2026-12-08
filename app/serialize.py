"""JSON shapes the frontends read."""
from sqlalchemy.orm import object_session

from app.models import Decision, Item, Location, Media, Message, Reporter, Story, User
from app.services import footage_previews
from app.services.footage import footage_out
from app.services.previews import preview_live
from app.services.quoting import strip_quoted
from app.services.reporter_slug import parsed_out

# What the reporter portal shows for an item (news-portal Report.status).
# The portal knows only these four; it can read review_state (and reject_note) for held / sent_back / duplicate.
REPORT_STATUS = {"pending": "reviewing", "approved": "published", "rejected": "rejected", "held": "reviewing",
                 "sent_back": "reviewing", "duplicate": "rejected"}


def reporter_out(r: Reporter | None) -> dict | None:
    if r is None:
        return None
    emails = r.email_list
    return {"id": str(r.id), "name": r.name, "name_hi": r.name_hi, "slug_code": r.slug_code, "city_code": r.city_code,
            "district": r.district, "district_code": r.district_code, "phone": r.phone,
            "phones": r.phone_list,
            "email": emails[0] if emails else None, "emails": emails, "active": r.active,
            "has_login": r.user_id is not None}


def district_out(loc: Location | None, *, folder: bool = False) -> dict | None:
    if loc is None:
        return None
    out = {"code": loc.code, "name": loc.name, "name_hi": loc.name_hi}
    if folder:
        out["ftp_folder"] = loc.ftp_folder
    return out


def user_out(u: User) -> dict:
    return {"id": str(u.id), "name": u.name, "username": u.username, "email": u.email, "role": u.role, "active": u.active}


def media_out(m: Media) -> dict:
    # thumb_url / preview_url are paths on this API (the desk prefixes its API_URL); null when there is none, or when
    # the preview has passed its keep time. message_id groups files under the email/WhatsApp message they came with.
    return {"id": str(m.id), "kind": m.kind, "original_name": m.original_name, "file_name": m.file_name,
            "content_type": m.content_type, "size_bytes": m.size_bytes, "state": m.state, "ftp_path": m.ftp_path,
            "error": m.error, "received_at": m.received_at.isoformat(),
            "message_id": str(m.message_id) if m.message_id else None,
            "width": m.width, "height": m.height, "duration_seconds": m.duration_seconds,
            "thumb_url": f"/media/{m.id}/thumb" if m.thumb_key else None,
            "preview_url": f"/media/{m.id}/preview" if preview_live(m) else None}


def message_out(m: Message) -> dict:
    # text: the message as stored; body_text: only what this email added (quoted history cut), for the chat bubble
    return {"id": str(m.id), "source": m.source, "text": m.text, "sender_contact": m.sender_contact,
            "subject": (m.raw or {}).get("subject"), "received_at": m.received_at.isoformat(),
            "body_text": strip_quoted(m.text) if m.source == "outlook" else m.text}


def story_out(s: Story, collected_at=None) -> dict:
    return {"id": str(s.id), "item_id": str(s.item_id), "version": s.version, "kind": s.kind, "slug": s.slug,
            "title": s.title, "description": s.description, "district": s.district, "guid": s.guid,
            "read_seconds": s.read_seconds, "state": s.state,
            "published_at": s.published_at.isoformat() if s.published_at else None,
            "collected_at": collected_at.isoformat() if collected_at else None}


def decision_out(d: Decision) -> dict:
    """One desk decision for the chat thread: what was done, when, by whom, and why."""
    return {"id": str(d.id), "action": d.action, "at": d.created_at.isoformat(), "by": d.user.name if d.user else None,
            "reject_reason": d.reject_reason, "note": d.note,
            "duplicate_of": str(d.duplicate_of) if d.duplicate_of else None}


def _footage_rows(item: Item, rows: dict | None) -> dict:
    if rows is not None:
        return rows
    db = object_session(item)
    return footage_previews.rows_for(db, [item]) if db is not None else {}


def brain_tags_out(item: Item) -> dict:
    from app.brain.tags import tags_out  # here, so serialize does not load the brain package at import
    return tags_out(item)


def item_out(item: Item, *, full: bool = False, desk: bool = False, footage_rows: dict | None = None) -> dict:
    """desk=True adds who decided last and when; with full, also every decision (desk_events) for the chat and the
    FTP footage's thumbnails/previews. footage_rows: footage_previews.rows_for() of a whole page, fetched once by a
    list caller; a single item fetches its own."""
    out = {
        "id": str(item.id), "source": item.source, "headline": item.headline, "slug": item.slug,
        "slug_subject": item.slug_subject, "story_type": item.story_type, "slug_edited": item.slug_edited,
        "category": item.category, "priority": item.priority, "tags": list(item.tags or []),
        "city_code": item.city_code,
        "location_code": item.city_code or (item.reporter.city_code if item.reporter else None),
        "sender_name": item.sender_name, "sender_contact": item.sender_contact,
        "reporter": reporter_out(item.reporter), "intake_state": item.intake_state, "intake_note": item.intake_note,
        "review_state": item.review_state, "reject_reason": item.reject_reason, "reject_note": item.reject_note,
        "ftp_folder": item.ftp_folder, "received_at": item.received_at.isoformat(),
        "last_message_at": item.last_message_at.isoformat(), "version": item.version, "blind": item.blind,
        "status": "submitted" if item.intake_state == "collecting" else REPORT_STATUS[item.review_state],
        "reporter_slug": item.reporter_slug, "slug_key": item.slug_key if item.reporter_slug else None,
        "parsed": parsed_out(item.parsed), "district": district_out(item.district), "kind": item.kind,
        "footage": footage_out(item, _footage_rows(item, footage_rows) if full and desk else None),
        "duplicate_of": str(item.duplicate_of) if item.duplicate_of else None, "event_key": item.event_key,
    }
    if full:
        out["body"] = item.body
        out["media"] = [media_out(m) for m in item.media]
        out["messages"] = [message_out(m) for m in item.messages]
    if desk:  # desk names and internal notes: never for the reporter portal, nor a decision's snapshot
        out["reviewed_by"] = item.reviewer.name if item.reviewer else None
        out["reviewed_at"] = item.reviewed_at.isoformat() if item.reviewed_at else None
        out["brain_tags"] = brain_tags_out(item)
        from app.services import district_suggest  # here, like brain_tags_out: no brain import at load
        out["district_suggestion"] = district_suggest.shown(item)  # null unless DISTRICT_SUGGEST_ENABLED
        out["district_decided"] = district_suggest.decided(item)  # the desk picked a district, or "No district"
        if full:
            out["desk_events"] = [decision_out(d) for d in item.decisions]
    return out
