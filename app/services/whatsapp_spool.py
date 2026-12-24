"""Keeps WhatsApp deliveries in WHATSAPP_SPOOL_DIR and stores them.

spool() writes one raw delivery (the Cloudflare edge puller, app/services/whatsapp_edge.py, calls it for each delivery
it collects, before confirming it to Cloudflare). drain() runs in the worker every few seconds. A delivery is deleted only after it is stored, so nothing is lost when
the database is down or the worker restarts: the file stays and the next run tries it again. A file that is not JSON
goes to bad/ (kept for a person, never retried). Storing is the API's own code (app.api.webhooks), including its
per-message savepoints, duplicate check and kept failures.
"""
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path

from app.config import get_settings

log = logging.getLogger("whatsapp_spool")

_MAX_PER_RUN = 200
_MAX_TRIES = 20  # a delivery that fails this many runs in a row is set aside in bad/, so it cannot block the ones behind it
_tries: dict[str, int] = {}
_name_lock = threading.Lock()
_last_ns = 0


def _next_ns() -> int:
    """The time in ns, always later than the last one given: the Windows clock stands still for up to 15 ms, and
    deliveries of one such moment would be stored in any order."""
    global _last_ns
    with _name_lock:
        _last_ns = max(time.time_ns(), _last_ns + 1)
        return _last_ns


def spool(raw: bytes) -> Path:
    """Write one delivery so that a reader never sees half of it: a temp name first, then an atomic rename. The name
    sorts by arrival time, so deliveries are stored in the order they came."""
    folder = Path(get_settings().whatsapp_spool_dir)
    folder.mkdir(parents=True, exist_ok=True)
    # the uuid tail: it never shares a name with a file another process wrote
    name = f"{_next_ns()}_{hashlib.sha256(raw).hexdigest()[:10]}_{uuid.uuid4().hex[:6]}.json"
    tmp = folder / f".{name}.{uuid.uuid4().hex}.tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    final = folder / name
    os.replace(tmp, final)
    return final


def drain() -> int:
    """Store the spooled deliveries, oldest first. Returns how many were stored. A delivery that cannot be stored stays
    for the next run; three failures before any success mean the database is down, so it stops."""
    folder = Path(get_settings().whatsapp_spool_dir)
    if not folder.is_dir():
        return 0
    files = sorted(p for p in folder.glob("*.json") if p.is_file())[:_MAX_PER_RUN]
    if not files:
        return 0
    from app.api.webhooks import _store  # late: a worker without WhatsApp never loads it

    stored = 0
    failed: list[Path] = []
    for path in files:
        try:
            payload = json.loads(path.read_bytes())
        except ValueError:
            bad = folder / "bad"
            bad.mkdir(exist_ok=True)
            path.replace(bad / path.name)
            log.error("spooled delivery %s is not JSON: moved to bad/", path.name)
            continue
        except FileNotFoundError:  # another worker took it
            continue
        try:
            _store(payload)
        except Exception:
            log.exception("could not store spooled delivery %s; it stays for the next run", path.name)
            failed.append(path)
            if not stored and len(failed) >= 3:
                failed = []  # three in a row and nothing stored: the database is down, not the deliveries
                break
            continue
        _tries.pop(path.name, None)
        path.unlink(missing_ok=True)
        stored += 1
    # A failure only counts against a delivery when others were stored in the same run (so it is the delivery, not the DB).
    for path in failed if stored else []:
        _tries[path.name] = _tries.get(path.name, 0) + 1
        if _tries[path.name] >= _MAX_TRIES:
            bad = folder / "bad"
            bad.mkdir(exist_ok=True)
            path.replace(bad / path.name)
            _tries.pop(path.name, None)
            log.error("spooled delivery %s failed %s runs in a row: moved to bad/", path.name, _MAX_TRIES)
    if stored:
        log.info("stored %s spooled WhatsApp deliveries", stored)
    return stored


def waiting() -> int:
    """How many deliveries are spooled and not stored yet."""
    folder = Path(get_settings().whatsapp_spool_dir)
    return sum(1 for p in folder.glob("*.json")) if folder.is_dir() else 0


def oldest_age_seconds() -> float | None:
    folder = Path(get_settings().whatsapp_spool_dir)
    ages = [time.time() - p.stat().st_mtime for p in folder.glob("*.json")] if folder.is_dir() else []
    return max(ages) if ages else None
