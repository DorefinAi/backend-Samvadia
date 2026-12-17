"""Collects the deliveries the Cloudflare Worker (cloudflare/whatsapp-edge) kept for Meta's webhook.

Meta never calls this PC: the Worker takes Meta's calls, and pull() fetches what it kept, every WHATSAPP_EDGE_SECONDS,
outbound only. Each delivery is written to WHATSAPP_SPOOL_DIR first (whatsapp_spool.spool) and confirmed to Cloudflare
only afterwards, so a crash or a network drop never loses one. A delivery whose confirmation fails is fetched again and
spooled once more; the API's own duplicate check (app.api.webhooks._store) stores it once.
"""
import logging
import time

import httpx

from app.config import get_settings
from app.services.whatsapp_spool import spool

log = logging.getLogger("whatsapp_edge")

# The worker loop waits for this call, so every run has a hard time budget, whatever the network does.
TIMEOUT = httpx.Timeout(5.0, connect=3.0)
BUDGET_SECONDS = 15.0  # no new round starts after this; the rest wait for the next run
PAGE = 50
MAX_ROUNDS = 10  # at most 500 deliveries per run
WARN_EVERY = 3600.0  # a failure that lasts is warned again every hour, not only once
_failing = False
_last_warn = 0.0


def _client() -> httpx.Client:
    s = get_settings()
    return httpx.Client(base_url=s.whatsapp_edge_url.rstrip("/"), timeout=TIMEOUT,
                        headers={"Authorization": f"Bearer {s.whatsapp_edge_key}"})


def _fail(what: str) -> None:
    global _failing, _last_warn
    if not _failing or time.monotonic() - _last_warn >= WARN_EVERY:
        hint = " (check WHATSAPP_EDGE_KEY against the Worker's PULL_KEY)" if "401" in what else ""
        log.warning("WhatsApp edge: %s%s; deliveries wait on Cloudflare (kept 7 days) and are fetched when it works "
                    "again", what, hint)
        _last_warn = time.monotonic()
    _failing = True


def pull() -> int:
    """Fetch, spool and confirm the kept deliveries, oldest first. Returns how many were spooled."""
    global _failing
    s = get_settings()
    if not (s.whatsapp_edge_url and s.whatsapp_edge_key):
        return 0
    if not s.whatsapp_edge_url.lower().startswith("https://"):
        _fail("WHATSAPP_EDGE_URL must start with https:// (the key is never sent in clear)")
        return 0
    total = 0
    started = time.monotonic()
    try:
        with _client() as client:
            for _ in range(MAX_ROUNDS):
                if time.monotonic() - started > BUDGET_SECONDS:
                    break
                r = client.get("/pull", params={"limit": PAGE})
                if r.status_code != 200:
                    _fail(f"/pull answered HTTP {r.status_code}")
                    return total
                items = r.json()["items"]
                if not items:
                    break
                done: list[int] = []
                for item in items:
                    try:
                        spool(item["body"].encode("utf-8"))
                    except OSError:
                        log.exception("WhatsApp edge: could not spool delivery %s; it stays on Cloudflare", item.get("id"))
                        break
                    done.append(item["id"])
                if done:
                    a = client.post("/ack", json={"ids": done})
                    if a.status_code != 200:
                        _fail(f"/ack answered HTTP {a.status_code}")
                        return total + len(done)
                    total += len(done)
                if len(done) < len(items) or len(items) < PAGE:
                    break
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        _fail(type(e).__name__)
        return total
    if _failing:
        log.info("WhatsApp edge: Cloudflare is reachable again")
    _failing = False
    if total:
        log.info("collected %s WhatsApp deliveries from Cloudflare", total)
    return total
