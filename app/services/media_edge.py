"""Collects reporters' photos, videos and audio that the portal sent to Cloudflare R2 (cloudflare/media-edge).

A reporter can send a file while this PC is off: it waits in R2. Nothing on this PC takes a call from outside; the
worker asks, outbound only:

collect()        every MEDIA_EDGE_SECONDS (periodic): each finished upload becomes a file (Media, state "downloading",
                 external_ref "r2:<upload id>") on the story its portal submission became, and a fetch_portal_media job
                 (queue portal_media, a loop of its own, so a long video never holds up WhatsApp or the FTP uploads).
                 New files are claimed at the Worker (the reporter can no longer remove them). An upload whose story is
                 not in the office yet waits for a later round; the Worker pages past it, so it never hides newer ones,
                 and deletes it after 7 days. An entry that can never be read is rejected (deleted there). Uploads whose
                 file is on the newsroom drive (Media "on_ftp") are confirmed (/office/done), and only then deleted from
                 R2. So a file leaves Cloudflare only once it is saved.
stream()         the file's bytes, for the fetch_portal_media job (app/tasks.py), which stores it like a WhatsApp file;
                 the usual ftp_upload then writes it into the story's folder.

The Worker's queue is checked once an hour: a warning when more than MEDIA_EDGE_ALERT_GB waits there (R2's free 10 GB
is shared by all buckets) or a file has waited six hours.
"""
import logging
import time
import uuid
from collections.abc import Iterator

import httpx
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope
from app.jobs import GiveUp, RetryLater, enqueue, heartbeat, now
from app.models import Item, Media

log = logging.getLogger("media_edge")

REF_PREFIX = "r2:"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
PAGE = 50
MAX_PAGES = 10  # 500 files a round at most
WARN_EVERY = 3600.0
STATS_EVERY = 3600.0
OLD_READY_SECONDS = 6 * 3600
HEARTBEAT_SECONDS = 60.0  # a long download says it is alive (jobs.STALE_AFTER is 30 minutes), however slow the line
LOCK_WAIT = "3s"  # a story the desk holds is tried again next round instead of holding up the worker loop
MAX_MERGE_STEPS = 5
_failing = False
_last_warn = 0.0
_last_stats = 0.0
_last_waiting_warn = 0.0


class Unreadable(ValueError):
    """An entry from the Worker that can never be taken (bad id, story id or size): rejected, so it leaves R2."""


def enabled() -> bool:
    s = get_settings()
    return bool(s.media_edge_url and s.media_edge_key)


def _https() -> bool:
    return get_settings().media_edge_url.lower().startswith("https://")


def _client(timeout: httpx.Timeout = TIMEOUT) -> httpx.Client:
    s = get_settings()
    return httpx.Client(base_url=s.media_edge_url.rstrip("/"), timeout=timeout,
                        headers={"Authorization": f"Bearer {s.media_edge_key}"})


def _fail(what: str) -> None:
    global _failing, _last_warn
    if not _failing or time.monotonic() - _last_warn >= WARN_EVERY:
        hint = " (check MEDIA_EDGE_KEY against the Worker's OFFICE_KEY)" if "401" in what else ""
        log.warning("media edge: %s%s; reporters' files wait in Cloudflare and are collected when it works again",
                    what, hint)
        _last_warn = time.monotonic()
    _failing = True


def ref_for(upload_id: str) -> str:
    return f"{REF_PREFIX}{upload_id}"


def _upload_id(upload: object) -> str | None:
    """The entry's id when it is one the Worker could have made (32 hex), else None."""
    upload_id = upload.get("id") if isinstance(upload, dict) else None
    if isinstance(upload_id, str) and len(upload_id) == 32 and all(c in "0123456789abcdef" for c in upload_id):
        return upload_id
    return None


def _check(upload: object) -> tuple[str, uuid.UUID, int, str, str]:
    """(upload id, submission id, size, file name, content type), or Unreadable."""
    upload_id = _upload_id(upload)
    if upload_id is None:
        raise Unreadable("bad upload id")
    try:
        submission = uuid.UUID(str(upload["submission_id"]))
        size = int(upload["size"])
        name, content_type = str(upload["filename"])[:200], str(upload["content_type"])[:100]
    except (KeyError, TypeError, ValueError) as e:
        raise Unreadable(f"{type(e).__name__}: {e}") from e
    if size < 1:
        raise Unreadable("bad size")
    return upload_id, submission, size, name or "file", content_type


def _story(db: Session, submission_id: uuid.UUID) -> Item | None:
    """The story a portal submission became (portal_cloud: conversation_key "portal:<id>"), or the story it was merged
    into (a merged story's files go to the one it joined), locked. None while the submission is not in the office, or
    when the merges go deeper than MAX_MERGE_STEPS (logged; the file waits)."""
    from app.services.portal_cloud import KEY_PREFIX
    key = f"{KEY_PREFIX}{submission_id}"
    item = db.scalar(select(Item).where(Item.source == "portal", Item.conversation_key == key).with_for_update())
    for _ in range(MAX_MERGE_STEPS):  # a merge target merged again: follow it, a few steps at most
        if item is None or item.merged_into is None:
            return item
        item = db.get(Item, item.merged_into, with_for_update=True, populate_existing=True)
    if item is not None and item.merged_into is not None:
        log.warning("media edge: story %s is merged more than %s deep; its portal file waits", item.id, MAX_MERGE_STEPS)
        return None
    return item


def reopen(db: Session, item: Item) -> None:
    """A file arrived for a story whose files are already saved: back to collecting, so finalize uploads it too."""
    from app.intake import schedule_finalize
    if item.intake_state in ("on_ftp", "ftp_failed"):
        item.intake_state, item.intake_note = "collecting", None
    schedule_finalize(db, item, delay=5)


def take(db: Session, upload: dict) -> str:
    """One finished upload into the office. Returns "added", "known" (already a file here, not yet on the drive),
    "saved" (on the drive: R2 may delete it) or "waiting" (its story is not in the office yet). Raises Unreadable for
    an entry that can never be taken, OperationalError when a lock is not free within LOCK_WAIT."""
    from app.events import item_changed
    from app.intake import add_media

    upload_id, submission, size, name, content_type = _check(upload)
    ref = ref_for(upload_id)
    db.execute(text(f"SET LOCAL lock_timeout = '{LOCK_WAIT}'"))
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": ref})
    media = db.scalar(select(Media).where(Media.external_ref == ref))
    if media is not None:
        return "saved" if media.state == "on_ftp" else "known"
    item = _story(db, submission)
    if item is None:
        return "waiting"
    media = add_media(db, item, source="portal", state="downloading", original_name=name, content_type=content_type,
                      external_ref=ref, size_bytes=size, received_at=now())
    enqueue(db, "fetch_portal_media", {"media_id": str(media.id)}, max_attempts=6)
    reopen(db, item)
    item_changed(db, item)
    log.info("portal file %s (%s bytes) -> story %s", name, size, item.id, extra={"item_id": str(item.id)})
    return "added"


def _lock_timeout(e: OperationalError) -> bool:
    return getattr(getattr(e, "orig", None), "sqlstate", None) == "55P03"  # lock_not_available


def _warn_waiting(count: int) -> None:
    global _last_waiting_warn
    if count and time.monotonic() - _last_waiting_warn >= WARN_EVERY:
        log.warning("media edge: %s reporter file(s) wait in Cloudflare for stories not in the office yet "
                    "(is the portal pull on? PORTAL_PULL_ENABLED); Cloudflare deletes them after 7 days", count)
        _last_waiting_warn = time.monotonic()


def _check_stats(client: httpx.Client) -> None:
    global _last_stats
    if time.monotonic() - _last_stats < STATS_EVERY:
        return
    _last_stats = time.monotonic()
    r = client.get("/office/stats")
    if r.status_code != 200:
        return
    st = r.json()
    held_gb = int(st.get("bytes_held") or 0) / 1024 ** 3
    if held_gb > get_settings().media_edge_alert_gb:
        log.warning("media edge: %.1f GB of reporters' files wait in Cloudflare R2 (alert above %.1f GB; the free plan "
                    "holds 10 GB)", held_gb, get_settings().media_edge_alert_gb)
    oldest = st.get("oldest_ready_age_seconds")
    if oldest and oldest > OLD_READY_SECONDS:
        log.warning("media edge: a reporter's file has waited %.1f hours in Cloudflare without reaching the drive",
                    oldest / 3600)


def _post_ids(client: httpx.Client, path: str, ids: list[str]) -> bool:
    for i in range(0, len(ids), PAGE):
        r = client.post(path, json={"ids": ids[i:i + PAGE]})
        if r.status_code != 200:
            _fail(f"{path} answered HTTP {r.status_code}")
            return False
    return True


def collect() -> int:
    """Take the finished uploads onto their stories, claim the new ones, reject the unreadable ones and confirm the
    saved ones. Returns how many were added."""
    global _failing
    if not enabled():
        return 0
    if not _https():
        _fail("MEDIA_EDGE_URL must start with https:// (the key is never sent in clear)")
        return 0
    added, waiting = 0, 0
    claim: list[str] = []
    saved: list[str] = []
    reject: list[str] = []
    try:
        with _client() as client:
            cursor: dict = {}
            for _ in range(MAX_PAGES):
                r = client.get("/office/ready", params={"limit": PAGE, **cursor})
                if r.status_code != 200:
                    _fail(f"/office/ready answered HTTP {r.status_code}")
                    return 0
                page = r.json()
                db_down = False
                for upload in page["items"]:
                    try:
                        with session_scope() as db:
                            outcome = take(db, upload)
                    except Unreadable as e:
                        upload_id = _upload_id(upload)
                        log.error("media edge: upload %s cannot be read (%s); %s", upload_id or "?", e,
                                  "Cloudflare deletes it" if upload_id else "it stays in Cloudflare")
                        if upload_id:
                            reject.append(upload_id)
                        continue
                    except OperationalError as e:
                        if _lock_timeout(e):  # the desk holds this story: next round
                            log.info("media edge: upload %s waits for a busy story", _upload_id(upload))
                            continue
                        log.warning("media edge: the database is not reachable (%s); collecting stops until the "
                                    "next round", type(getattr(e, "orig", e)).__name__)
                        db_down = True
                        break
                    except Exception:  # noqa: BLE001  any other error on this one: the next round tries it again
                        log.exception("media edge: upload %s not taken this time", _upload_id(upload))
                        continue
                    upload_id = _upload_id(upload)
                    added += outcome == "added"
                    waiting += outcome == "waiting"
                    if outcome == "saved":
                        saved.append(upload_id)
                    elif outcome in ("added", "known") and upload.get("state", "ready") == "ready":
                        claim.append(upload_id)
                nxt = page.get("next")
                if db_down or not isinstance(nxt, dict):
                    break
                cursor = {"after_t": nxt.get("after_t"), "after_id": nxt.get("after_id")}
            for path, ids in (("/office/claim", claim), ("/office/done", saved), ("/office/reject", reject)):
                if ids and not _post_ids(client, path, ids):
                    return added
            _check_stats(client)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as e:
        _fail(type(e).__name__)
        return added
    if _failing:
        log.info("media edge: Cloudflare is reachable again")
    _failing = False
    _warn_waiting(waiting)
    return added


def stream(upload_id: str, expected_size: int | None) -> Iterator[bytes]:
    """The file's bytes from the Worker. Not set up (or not https): RetryLater, the file waits. A file that is gone
    (404: the reporter removed it, or nobody collected it in 7 days) can never come: GiveUp. A download that ends short
    or long raises ValueError, so the job tries again. Close the generator when stopping early (the connection with it)."""
    if not enabled():
        raise RetryLater(300, "MEDIA_EDGE_URL / MEDIA_EDGE_KEY are not set: the portal file waits in Cloudflare")
    if not _https():
        raise RetryLater(300, "MEDIA_EDGE_URL must start with https://: the portal file waits in Cloudflare")
    total, last_beat = 0, time.monotonic()
    with _client(httpx.Timeout(120.0, connect=10.0)) as client, client.stream("GET", f"/office/file/{upload_id}") as r:
        if r.status_code == 404:
            raise GiveUp("The file is no longer in Cloudflare: the reporter removed it, or it was not collected "
                         "within 7 days.")
        r.raise_for_status()
        for chunk in r.iter_bytes(1024 * 1024):
            total += len(chunk)
            if time.monotonic() - last_beat >= HEARTBEAT_SECONDS:
                heartbeat()
                last_beat = time.monotonic()
            yield chunk
    if expected_size is not None and total != expected_size:
        raise ValueError(f"download ended at {total} of {expected_size} bytes")
