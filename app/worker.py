"""Background worker (Render Background Worker, same code as the API).

    python -m app.worker                                     all queues, with the periodic jobs (local)
    python -m app.worker --queues default,media,checks,portal_media   Render vartmaan-worker (intake, FTP, periodic jobs)
    python -m app.worker --queues previews --no-schedule     Render vartmaan-previews (footage previews only)
    python -m app.worker --queues gpu --no-schedule          later, on the GPU box

The loop runs one job at a time, so a queue is only kept apart from another by giving it its own worker process:
footage previews (minutes of ffmpeg) run in vartmaan-previews so they never hold up an intake download or FTP upload.
Exactly one worker schedules the periodic jobs, reset_stale among them; --no-schedule workers only take jobs.
"""
import argparse
import logging
import signal
import threading
from collections.abc import Callable

from app import opslog
from app.config import get_settings
from app.db import session_scope
from app.jobs import ALL_QUEUES, Stop, enqueue, reset_stale, work_forever


def _queue(type_: str):
    def add() -> None:
        with session_scope() as db:
            enqueue(db, type_, {}, dedupe_key=type_)
    add.__name__ = f"queue_{type_}"
    return add


def schedule(no_schedule: bool) -> list[tuple[float, Callable[[], None]]]:
    """The periodic jobs of the one scheduling worker; none for a --no-schedule worker (not even reset_stale)."""
    if no_schedule:
        return []
    s = get_settings()
    periodic: list[tuple[float, Callable[[], None]]] = [
        (60, reset_stale), (600, _queue("purge_storage")), (3600, _queue("cleanup")),
        (3600, _queue("purge_previews"))]  # thumbnails/previews (media and footage) past their keep time
    if s.footage_check_seconds > 0 and s.ftp_host:
        periodic.append((s.footage_check_seconds, _queue("footage_scan")))
    if s.camera_drive_dir and s.camera_auto and s.camera_scan_seconds > 0:
        from app.services import camera_links
        periodic.append((max(30, s.camera_scan_seconds), camera_links.queue_scan))
    if s.mail_enabled:
        periodic.append((s.mail_poll_seconds, _queue("fetch_mail")))
        if s.mail_reconcile_seconds > 0:  # nothing missed: the mailbox against what is stored
            periodic.append((s.mail_reconcile_seconds, _queue("mail_reconcile")))
    periodic.append((300, _queue("retry_intake_failures")))  # kept WhatsApp failures, WhatsApp silence alert
    from app.services import whatsapp_spool
    periodic.append((3, whatsapp_spool.drain))  # deliveries collected from the Cloudflare edge (a folder check)
    if s.whatsapp_edge_url and s.whatsapp_edge_key:  # Meta's webhook on Cloudflare (cloudflare/whatsapp-edge)
        from app.services import whatsapp_edge
        periodic.append((max(5, s.whatsapp_edge_seconds), whatsapp_edge.pull))
    if s.portal_pull_enabled:  # reporters' stories from the cloud portal (portal_cloud/README.md)
        periodic.append((max(10, s.portal_pull_seconds), _queue("portal_pull")))
    if s.media_edge_url and s.media_edge_key:  # reporters' files waiting in Cloudflare R2 (cloudflare/media-edge)
        from app.services import media_edge
        periodic.append((max(5, s.media_edge_seconds), media_edge.collect))
    return periodic


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.worker")
    parser.add_argument("--queues", default=",".join(ALL_QUEUES), help="comma-separated: " + ",".join(ALL_QUEUES))
    parser.add_argument("--no-schedule", action="store_true",
                        help="take jobs only: no periodic jobs and no reset_stale (extra workers)")
    args = parser.parse_args()
    queues = [q.strip() for q in args.queues.split(",") if q.strip()]

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    process = "worker" if sorted(queues) == sorted(ALL_QUEUES) else "worker:" + ",".join(queues)
    opslog.install("samvadia-worker", process, {"queues": queues})
    signal.signal(signal.SIGTERM, lambda *_: setattr(Stop, "requested", True))
    s = get_settings()
    periodic = schedule(args.no_schedule)
    log = logging.getLogger("worker")
    log.info("worker started; queues %s; periodic jobs %s; mail polling %s", queues,
             "off" if args.no_schedule else "on", "on" if s.mail_enabled and not args.no_schedule else "off")
    if "checks" in queues and len(queues) > 1:
        # The duplicate check runs in a loop of its own: one job at a time per loop, so a check never waits behind an
        # FTP upload and an upload never waits behind a check
        threading.Thread(target=work_forever, args=([], ["checks"]), daemon=True, name="checks").start()
        queues = [q for q in queues if q != "checks"]
    if "portal_media" in queues and len(queues) > 1:
        # Portal files (up to 5 GB from Cloudflare R2) download in a loop of their own: WhatsApp, mail and the FTP
        # uploads never wait behind one
        threading.Thread(target=work_forever, args=([], ["portal_media"]), daemon=True, name="portal-media").start()
        queues = [q for q in queues if q != "portal_media"]
    work_forever(periodic, queues)
    log.info("worker stopped cleanly")


if __name__ == "__main__":
    main()
