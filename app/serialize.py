"""JSON shapes the frontends read."""
from sqlalchemy.orm import object_session

from app.models import Decision, Item, Location, Media, Message, Reporter, Story, User
from app.services import camera, camera_links, footage_previews, message_edits, originals
from app.services.footage import footage_out
from app.services.previews import preview_live
from app.services.quoting import strip_quoted
from app.services.reporter_slug import parsed_out
from app.services.whatsapp import is_label

# What the reporter portal shows for an item (news-portal Report.status).
# The portal knows only these four; it can read review_state (and reject_note) for held / sent_back / duplicate.
# merged: the story is part of another one the desk is reviewing (app/services/merge.py)
REPORT_STATUS = {"pending": "reviewing", "approved": "published", "rejected": "rejected", "held": "reviewing",
                 "sent_back": "reviewing", "duplicate": "rejected", "merged": "reviewing"}


def reporter_out(r: Reporter | None) -> dict | None:
    if r is None:
        return None
    emails = r.email_list
    return {"id": str(r.id), "name": r.name, "name_hi": r.name_hi, "slug_code": r.slug_code, "city_code": r.city_code,
            "district": r.district, "district_code": r.district_code, "sub_district": r.sub_district, "phone": r.phone,
            "phones": r.phone_list,
            "email": emails[0] if emails else None, "emails": emails, "active": r.active,
            "has_login": r.user_id is not None}


def places_of(loc: Location | None) -> dict[str, str]:
    """{folder: name} of the places that have a folder of their own inside this district's."""
    found = (loc.folder_rules or {}).get("places") if loc is not None else None
    return {str(k): str(v) for k, v in found.items()} if isinstance(found, dict) else {}


def district_out(loc: Location | None, *, folder: bool = False) -> dict | None:
    if loc is None:
        return None
    out = {"code": loc.code, "name": loc.name, "name_hi": loc.name_hi}
    if folder:
        out["ftp_folder"] = loc.ftp_folder
        out["places"] = [{"folder": k, "name": v} for k, v in sorted(places_of(loc).items(), key=lambda p: p[1])]
    return out


def user_out(u: User) -> dict:
    return {"id": str(u.id), "name": u.name, "username": u.username, "email": u.email, "role": u.role, "active": u.active}


def media_out(m: Media) -> dict:
    # thumb_url / preview_url are paths on this API (the desk prefixes its API_URL); null when there is none, or when
    # the preview has passed its keep time. message_id groups files under the email/WhatsApp message they came with.
    return {"id": str(m.id), "kind": m.kind, "original_name": m.original_name, "file_name": m.file_name,
            "content_type": m.content_type, "size_bytes": m.size_bytes, "state": m.state, "ftp_path": m.ftp_path,
            "error": m.error, "left_out": m.left_out_at is not None, "received_at": m.received_at.isoformat(),
            "message_id": str(m.message_id) if m.message_id else None,
            # set when a merge moved the file here: the story it came with (app/services/merge.py)
            "origin_item_id": str(m.origin_item_id) if m.origin_item_id else None,
            "width": m.width, "height": m.height, "duration_seconds": m.duration_seconds,
            "thumb_url": f"/media/{m.id}/thumb" if m.thumb_key else None,
            "preview_url": f"/media/{m.id}/preview" if preview_live(m) else None,
            # a document's original, to read or download (app/services/originals.py); null for photos, videos and audio
            "file_url": f"/media/{m.id}/file" if originals.readable(m) else None}


def _answers(m: Message) -> str | None:
    """The WhatsApp id of the message this one is a reply to."""
    context = (m.raw or {}).get("context") if m.source == "whatsapp" else None
    found = context.get("id") if isinstance(context, dict) else None
    return found if isinstance(found, str) and found else None


def quoted_of(db, items: list[Item]) -> dict[str, dict]:
    """The messages the replies in these stories answer, by WhatsApp id: shown above the reply, nothing is joined."""
    from sqlalchemy import select  # as in merged_from_of

    ids = {q for i in items for m in i.messages if (q := _answers(m))}
    if not ids or db is None:
        return {}
    found = db.scalars(select(Message).where(Message.source == "whatsapp", Message.external_id.in_(ids))).all()
    kinds = {}
    for message_id, kind in db.execute(select(Media.message_id, Media.kind).where(
            Media.item_id.in_({m.item_id for m in found}), Media.message_id.in_([m.id for m in found]))):
        kinds.setdefault(message_id, kind)
    return {m.external_id: {"text": (m.text or "")[:300], "kind": kinds.get(m.id), "direction": m.direction,
                            "sender_contact": m.sender_contact, "received_at": m.received_at.isoformat(),
                            "item_id": str(m.item_id)} for m in found}


def message_out(m: Message, item: Item | None = None, desk: bool = False, quoted: dict | None = None) -> dict:
    # text: the message as stored; body_text: only what this email added (quoted history cut), for the chat bubble
    return {"id": str(m.id), "source": m.source, "text": m.text, "sender_contact": m.sender_contact,
            "subject": (m.raw or {}).get("subject"), "received_at": m.received_at.isoformat(),
            "body_text": strip_quoted(m.text) if m.source == "outlook" else m.text,
            "direction": m.direction,  # out: the newsroom's own reply, shown in the conversation only
            # in: when Samvadia took it in (received_at is when the reporter sent it)
            "taken_in_at": m.created_at.isoformat() if m.created_at else None,
            # Edited or deleted by its sender: text is the new one, edits the earlier ones
            "edited_at": m.edited_at.isoformat() if m.edited_at else None,
            "deleted_at": m.deleted_at.isoformat() if m.deleted_at else None,
            # The earlier wording and what the desk is told about it: never for the reporter app
            **({"edits": [{"at": e.get("at"), "text": e.get("text") or ""} for e in m.edits or []],
                "changed_at": m.changed_at.isoformat() if m.changed_at else None,
                "edit_left_out": item is not None and message_edits.left_out_of_story(m, item),
                # the message it answers; {} when it is a reply to one Samvadia does not have, null when no reply
                "reply_to": (quoted or {}).get(answers, {}) if (answers := _answers(m)) else None} if desk else {}),
            # out: its WhatsApp ticks (sent, delivered, read, failed) and when
            "delivery_status": m.delivery_status,
            "delivery_status_at": m.delivery_status_at.isoformat() if m.delivery_status_at else None,
            "origin_item_id": str(m.origin_item_id) if m.origin_item_id else None}  # moved here by a merge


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


def merged_from_of(db, item_ids: list) -> dict:
    """The stories merged into each of these items (oldest first), by item id: one query for a page of items."""
    from sqlalchemy import select  # here: serialize otherwise needs no query building

    if not item_ids or db is None:
        return {}
    out: dict = {}
    for target, member in db.execute(select(Item.merged_into, Item.id).where(Item.merged_into.in_(item_ids))
                                      .order_by(Item.received_at, Item.id)):
        out.setdefault(target, []).append(str(member))
    return out


def report_status(item: Item) -> str:
    """The reporter portal's status. A merged story is reviewed, approved or rejected as part of its target
    (app/services/merge.py), so it shows the target's status."""
    shown = item
    if item.review_state == "merged" and item.merged_into is not None:
        db = object_session(item)
        shown = (db.get(Item, item.merged_into) if db is not None else None) or item
    return "submitted" if shown.intake_state == "collecting" else REPORT_STATUS[shown.review_state]


def camera_out(links: list) -> list[dict]:
    """The story's videos on the camera ingest drive."""
    return [{"path": x.path, "name": x.path.rsplit("/", 1)[-1], "shown_path": camera.shown_path(x.path), "dir": x.is_dir,
             "size": x.size_bytes, "modified": x.modified_at.isoformat() if x.modified_at else None, "how": x.how}
            for x in links]


def item_out(item: Item, *, full: bool = False, desk: bool = False, footage_rows: dict | None = None,
             merged_from: dict | None = None, inbox: bool | None = None,
             cameras: dict | None = None, quoted: dict | None = None) -> dict:
    """desk=True adds who decided last and when; with full, also every decision (desk_events) for the chat and the
    FTP footage's thumbnails/previews. footage_rows: footage_previews.rows_for() of a whole page, fetched once by a
    list caller; a single item fetches its own. merged_from: merged_from_of() of a whole page, likewise.
    inbox: the caller may open the inbox (page.inbox), so sees which stories were merged (merged_into, merged_from,
    merged_count), as it sees text and files; default: full (callers pass full=caller.can("page.inbox")).
    cameras: camera_links.of() of a whole page, likewise. quoted: quoted_of() of a whole page, likewise.
    list_at: where the desk list places the story (received_at, or its newest merged piece); page with it."""
    out = {
        "id": str(item.id), "source": item.source, "headline": item.headline, "slug": item.slug,
        "slug_subject": item.slug_subject, "story_type": item.story_type, "slug_edited": item.slug_edited,
        "category": item.category, "priority": item.priority, "tags": list(item.tags or []),
        "city_code": item.city_code,
        "location_code": item.city_code or item.district_code or (item.reporter.city_code if item.reporter else None),
        "sender_name": item.sender_name, "sender_contact": item.sender_contact,
        "reporter": reporter_out(item.reporter), "intake_state": item.intake_state, "intake_note": item.intake_note,
        "review_state": item.review_state, "reject_reason": item.reject_reason, "reject_note": item.reject_note,
        "ftp_folder": item.ftp_folder, "place_folder": item.place_folder, "received_at": item.received_at.isoformat(),
        "list_at": (item.last_piece_at or item.received_at).isoformat(),
        "last_message_at": item.last_message_at.isoformat(), "version": item.version, "blind": item.blind,
        "status": report_status(item),
        "reporter_slug": item.reporter_slug, "slug_key": item.slug_key if item.reporter_slug else None,
        "parsed": parsed_out(item.parsed), "district": district_out(item.district), "kind": item.kind,
        "footage": footage_out(item, _footage_rows(item, footage_rows) if full and desk else None),
        "duplicate_of": str(item.duplicate_of) if item.duplicate_of else None, "event_key": item.event_key,
    }
    if full:
        out["body"] = item.body
        out["media"] = [media_out(m) for m in item.media]
        if desk and quoted is None:
            quoted = quoted_of(object_session(item), [item])
        out["messages"] = [message_out(m, item, desk, quoted) for m in item.messages if not is_label(m)]
    if desk:  # desk names and internal notes: never for the reporter portal, nor a decision's snapshot
        out["reviewed_by"] = item.reviewer.name if item.reviewer else None
        out["reviewed_at"] = item.reviewed_at.isoformat() if item.reviewed_at else None
        out["brain_tags"] = brain_tags_out(item)
        from app.services import district_suggest  # here, like brain_tags_out: no brain import at load
        out["district_suggestion"] = district_suggest.shown(item)  # null unless DISTRICT_SUGGEST_ENABLED
        out["district_decided"] = district_suggest.decided(item)  # the desk picked a district, or "No district"
        # Merge (app/services/merge.py): the story this one was merged into, and the stories merged into this one
        if full if inbox is None else inbox:
            absorbed = (merged_from if merged_from is not None else merged_from_of(object_session(item), [item.id]))
            out["merged_into"] = str(item.merged_into) if item.merged_into else None
            out["merged_from"] = absorbed.get(item.id, [])
            out["merged_count"] = len(out["merged_from"])
        if full:
            if desk and camera.enabled():
                links = cameras if cameras is not None else camera_links.of(object_session(item), [item.id])
                out["camera"] = camera_out(links.get(item.id, []))
                out["camera_note"] = bool(camera.notes(f"{item.headline or ''}\n{item.body or ''}"))  # it says "ingest"
            out["desk_events"] = [decision_out(d) for d in item.decisions]
    return out
