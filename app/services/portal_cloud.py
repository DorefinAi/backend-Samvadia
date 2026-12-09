"""The reporter portal in the cloud (portal_cloud/README.md): reporters' stories wait in a Supabase table; this office
pulls them in and pushes their status back. The office only connects out, with the service-role key
(PORTAL_SUPABASE_URL, PORTAL_SERVICE_KEY). Off unless PORTAL_PULL_ENABLED.

pull()    every PORTAL_PULL_SECONDS (job portal_pull): each new submission becomes a story through the same intake as
          the portal API (app.intake.new_report), with item.conversation_key "portal:<submission id>", so a submission
          is never made twice, even when marking it pulled failed. Marked pulled after the office commit. A submission
          that cannot be read is refused with a note; one that hits another error is left for the next pull. Neither
          holds up the others.
push()    on every change to a portal story (job portal_status, from events.item_changed): its status, the desk's
          note, the slug and the FTP folder go back to the reporter.

Cloud errors: a network error, a timeout, 408, 429 or a 5xx is CloudError (the job tries again later). Any other
4xx is CloudRefused (wrong key, missing table, bad request): the job fails, visibly, on the ops page.
"""
import logging
import uuid
from datetime import datetime

import httpx
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.jobs import heartbeat, now
from app.models import STORY_TYPES, Item, Job, Location, RejectReason, Reporter

log = logging.getLogger("portal_cloud")

BATCH = 50
KEY_PREFIX = "portal:"
TIMEOUT = 20
RETRYABLE = {408, 429}


class CloudError(Exception):
    """Supabase could not be reached, or was busy: try again later."""


class CloudRefused(Exception):
    """Supabase refused the call (4xx): trying again will not help. Wrong key, missing table, bad request."""


def enabled() -> bool:
    s = get_settings()
    return bool(s.portal_pull_enabled and s.portal_supabase_url and s.portal_service_key)


def _client(part: str = "rest/v1") -> httpx.Client:
    s = get_settings()
    key = s.portal_service_key
    return httpx.Client(base_url=f"{s.portal_supabase_url.rstrip('/')}/{part}", timeout=TIMEOUT,
                        headers={"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"})


def _call(client: httpx.Client, method: str, path: str, **kw) -> httpx.Response:
    where = f"{method} {path.split('?')[0]}"
    try:
        r = client.request(method, path, **kw)
    except httpx.HTTPError as e:
        raise CloudError(f"{where}: {type(e).__name__}") from e
    if r.status_code >= 500 or r.status_code in RETRYABLE:
        raise CloudError(f"{where}: HTTP {r.status_code}")
    if r.status_code >= 400:
        raise CloudRefused(f"{where}: HTTP {r.status_code}")
    return r


def new_submissions(client: httpx.Client) -> list[dict]:
    """Submissions not pulled yet, oldest first, each with its reporter link (portal_reporters)."""
    return _call(client, "GET", "/submissions", params={
        "select": "*,portal_reporters(office_reporter_id,active)", "pulled_at": "is.null",
        "order": "created_at.asc", "limit": str(BATCH)}).json()


def update_submission(client: httpx.Client, sub_id: str, fields: dict) -> None:
    _call(client, "PATCH", "/submissions", params={"id": f"eq.{sub_id}"}, json=fields,
          headers={"Prefer": "return=minimal"})


def _story_type(value: str | None) -> str | None:
    from app.services.reporter_slug import normalise_type
    if not value:
        return None
    kind = normalise_type(value) or value.strip().upper()
    return kind if kind in STORY_TYPES else None


def _received(sub: dict) -> datetime:
    when = datetime.fromisoformat(str(sub["created_at"]).replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError("created_at has no time zone")
    return when


def _refused(note: str) -> dict:
    return {"pulled_at": now().isoformat(), "status": "refused", "status_at": now().isoformat(), "status_note": note}


def take(db: Session, sub: dict) -> tuple[Item | None, dict]:
    """One submission into the office: (the story, or None when refused; the fields to write back on it). Raises
    KeyError / ValueError / TypeError for a submission that cannot be read."""
    from app.events import item_changed
    from app.intake import new_report, schedule_finalize

    key = f"{KEY_PREFIX}{uuid.UUID(str(sub['id']))}"
    # one pull at a time per submission: a pull handed to a second worker (reset_stale) never makes a second story
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": key})
    item = db.scalar(select(Item).where(Item.source == "portal", Item.conversation_key == key))
    if item is not None:  # pulled before; only marking it failed
        return item, {"pulled_at": now().isoformat(), "office_item_id": str(item.id), **status_fields(db, item)}
    link = sub.get("portal_reporters") or {}
    reporter = db.get(Reporter, uuid.UUID(str(link["office_reporter_id"]))) if link.get("office_reporter_id") else None
    if reporter is None or not reporter.active or not link.get("active", False):
        log.warning("portal submission %s refused: the login is not linked to an active reporter", sub["id"])
        return None, _refused("This login is not linked to a reporter. Call the desk.")
    headline, body = str(sub["headline"]).strip(), str(sub["body"]).strip()
    if not headline or not body:
        raise ValueError("empty headline or story")
    tags = ["Breaking News"] if sub.get("urgent") else []
    item = new_report(db, reporter, headline=headline, body=body, notes=sub.get("notes"),
                      subject=sub.get("slug_subject"), story_type=_story_type(sub.get("story_type")), tags=tags,
                      received_at=_received(sub), conversation_key=key)
    schedule_finalize(db, item)
    item_changed(db, item, "item.created", portal=False)  # the pull writes the status itself
    log.info("portal submission %s -> item %s", sub["id"], item.id, extra={"item_id": str(item.id)})
    return item, {"pulled_at": now().isoformat(), "office_item_id": str(item.id), **status_fields(db, item)}


def pull(db: Session) -> int:
    """New submissions into the office. Each is committed here before it is marked pulled in the cloud, so a crash
    in between only repeats the mark (take() finds the story by its key). Returns how many were handled."""
    if not enabled():
        return 0
    handled = 0
    with _client() as client:
        for sub in new_submissions(client):
            heartbeat()  # a long batch is still alive: reset_stale never hands it to a second worker
            try:
                _, fields = take(db, sub)
                db.commit()
            except (KeyError, ValueError, TypeError) as e:  # this submission cannot be read: refuse it, go on
                db.rollback()
                log.error("portal submission %s refused, unreadable: %s: %s", sub.get("id"), type(e).__name__, e)
                fields = _refused("The office could not read this story. Call the desk.")
            except Exception:  # noqa: BLE001  a database error on this one: left for the next pull, the rest go on
                db.rollback()
                log.exception("portal submission %s not taken this time", sub.get("id"))
                continue
            if sub.get("id"):
                update_submission(client, str(sub["id"]), fields)
            handled += 1
    return handled


STATUS_OF = {"approved": "approved", "rejected": "rejected", "duplicate": "rejected", "held": "held",
             "sent_back": "sent_back"}


MERGED_NOTE = "The desk joined this with your other story."


def _shown(db: Session, item: Item) -> Item:
    """The story whose status the reporter sees: a merged story's target (it is reviewed, approved or rejected as part
    of that one; app/services/merge.py), read fresh; else the story itself."""
    if item.review_state == "merged" and item.merged_into is not None:
        target = db.get(Item, item.merged_into, populate_existing=True)
        if target is not None:
            return target
    return item


def status_fields(db: Session, item: Item) -> dict:
    """What the reporter sees of a story: status, the desk's note, the slug and the district's FTP folder. A merged
    story shows its target's (with a note saying so when the desk left none)."""
    shown = _shown(db, item)
    if shown is not item:
        fields = status_fields(db, shown)
        return {**fields, "status_note": fields["status_note"] or MERGED_NOTE}
    status = STATUS_OF.get(item.review_state)
    note = None
    if status is None:  # pending: received until the slug is built, then with the desk
        status = "with_desk" if item.slug or item.intake_state == "needs_desk" else "received"
        if not item.slug and item.intake_state == "needs_desk":
            note = "The desk is setting the slug."
    elif item.review_state == "duplicate":
        note = "Already sent: the desk used your earlier story."
    elif status in ("rejected", "sent_back"):
        reason = db.get(RejectReason, item.reject_reason) if item.reject_reason else None
        note = " — ".join(x for x in ((reason.label_hi or reason.label_en) if reason else None, item.reject_note) if x)
    folder = item.district.ftp_folder if item.district is not None and item.district.ftp_folder else None
    return {"status": status, "status_note": note or None, "slug": item.slug, "ftp_folder": folder,
            "status_at": now().isoformat()}


def _own_fingerprint(item: Item) -> tuple:
    return item.review_state, item.intake_state, item.slug, item.reject_reason, item.reject_note, item.district_code


def _fingerprint(db: Session, item: Item) -> tuple:
    """What the pushed status is made of: the story's fields, and for a merged story its target's too, so a decision
    on the target pushes again."""
    shown = _shown(db, item)
    return (*_own_fingerprint(item), item.merged_into, _own_fingerprint(shown) if shown is not item else None)


def _is_cloud_story(item: Item) -> bool:
    return item.source == "portal" and (item.conversation_key or "").startswith(KEY_PREFIX)


def push(db: Session, item: Item) -> None:
    """The story's status to its submission. Checks again when the story changed during the call."""
    if not enabled() or not _is_cloud_story(item):
        return
    sub_id = item.conversation_key[len(KEY_PREFIX):]
    with _client() as client:
        for _ in range(3):
            seen = _fingerprint(db, item)
            update_submission(client, sub_id, status_fields(db, item))
            db.commit()
            db.refresh(item)
            if _fingerprint(db, item) == seen:
                break


def _queue_one(db: Session, item_id: uuid.UUID) -> None:
    from app.jobs import enqueue
    key = f"portal_status:{item_id}"
    running = db.scalar(select(Job.id).where(Job.dedupe_key == key, Job.status == "running").limit(1))
    enqueue(db, "portal_status", {"item_id": str(item_id)}, dedupe_key=f"{key}:again" if running else key,
            delay=5 if running else 2)


def queue_push(db: Session, item: Item) -> None:
    """Called on every change to a story (any source), only when the portal is switched on: the story's own push if it
    is a cloud-portal story, and one for each cloud-portal story merged into it, whose reporter sees this story's
    status (a decision on the target reaches them). While a push for a story is running, a second key queues one more,
    so a change made during that push is not lost (the queue skips a key that is pending or running)."""
    if not enabled():
        return
    if _is_cloud_story(item):
        _queue_one(db, item.id)
    for member_id in db.scalars(select(Item.id).where(Item.merged_into == item.id, Item.source == "portal",
                                                      Item.conversation_key.startswith(KEY_PREFIX)).order_by(Item.id)):
        _queue_one(db, member_id)


# --- logins (python -m app.cli portal-login) ---------------------------------------------------------------------

LOGIN_DOMAIN = "reporters.vartamaanai.com"  # Supabase logs in by e-mail; no mail is ever sent to these addresses
PASSWORD_LENGTH = 12
_PASSWORD_LETTERS = "abcdefghjkmnpqrstuvwxyzACDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/l/I: read out on the phone


def login_email(username: str) -> str:
    return f"{username.strip().lower()}@{LOGIN_DOMAIN}"


def new_password(length: int = PASSWORD_LENGTH) -> str:
    import secrets
    return "".join(secrets.choice(_PASSWORD_LETTERS) for _ in range(length))


def _profile(client: httpx.Client, username: str) -> dict | None:
    rows = _call(client, "GET", "/portal_reporters",
                 params={"select": "user_id,active", "username": f"eq.{username}"}).json()
    return rows[0] if rows else None


def _the_reporter(db: Session, username: str) -> Reporter:
    reporters = db.scalars(select(Reporter).where(Reporter.slug_code == username, Reporter.active)).all()
    if len(reporters) != 1:
        raise ValueError(f"{username}: {'no active reporter' if not reporters else 'more than one reporter'} has this "
                         "slug code.")
    return reporters[0]


def set_login(db: Session, code: str, *, reset: bool = False, disable: bool = False) -> str | None:
    """Create the portal login of the reporter with this slug code, reset its password (reset) or switch it off
    (disable). Returns the new password (to hand out), or None when disabling. Raises ValueError for a bad code, a
    reporter without a district FTP folder (their footage could never be found), or a login that is not there."""
    s = get_settings()
    if not (s.portal_supabase_url and s.portal_service_key):
        raise ValueError("Set PORTAL_SUPABASE_URL and PORTAL_SERVICE_KEY first.")
    username = code.strip().upper()
    with _client() as client, _client("auth/v1") as admin:
        found = _profile(client, username)
        if disable:
            if not found:
                raise ValueError(f"{username} has no portal login.")
            # sending stops at once (the insert rule checks active); then the login itself is blocked. A session
            # already open can still read its own stories until its token runs out (an hour at most).
            _call(client, "PATCH", "/portal_reporters", params={"username": f"eq.{username}"},
                  json={"active": False}, headers={"Prefer": "return=minimal"})
            _call(admin, "PUT", f"/admin/users/{found['user_id']}", json={"ban_duration": "876000h"})
            return None
        reporter = _the_reporter(db, username)
        loc = db.get(Location, reporter.district_code) if reporter.district_code else None
        if loc is None or not loc.ftp_folder:
            raise ValueError(f"{username}: set the reporter's district (with an FTP folder) first; without it the "
                             "footage they upload can never be found.")
        password = new_password()
        created = False
        if found:
            if not reset:
                raise ValueError(f"{username} already has a portal login; use --reset for a new password.")
            _call(admin, "PUT", f"/admin/users/{found['user_id']}", json={"password": password, "ban_duration": "none"})
            user_id = found["user_id"]
        else:
            user = _call(admin, "POST", "/admin/users", json={
                "email": login_email(username), "password": password, "email_confirm": True,
                "user_metadata": {"username": username}}).json()
            user_id, created = user.get("id") or (user.get("user") or {}).get("id"), True
        try:
            _call(client, "POST", "/portal_reporters", params={"on_conflict": "user_id"}, json={
                "user_id": user_id, "office_reporter_id": str(reporter.id), "username": username,
                "name": reporter.name, "name_hi": reporter.name_hi, "district": loc.name, "ftp_folder": loc.ftp_folder,
                "active": True}, headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
        except (CloudError, CloudRefused):
            if created:  # no half-made login left behind: the next run starts clean
                try:
                    _call(admin, "DELETE", f"/admin/users/{user_id}")
                except (CloudError, CloudRefused):
                    log.error("portal login %s: delete the Supabase user %s by hand", username, user_id)
            raise
    return password
