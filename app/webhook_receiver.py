"""The WhatsApp webhook as a service of its own (owner, 10 Dec 2026): restarting or breaking the API, the worker or the
database never stops Meta's messages being accepted.

    python -m uvicorn app.webhook_receiver:app --port 8002

It checks Meta's signature, writes the raw delivery to WHATSAPP_SPOOL_DIR and answers 200. It never imports the
database: the worker (app/services/whatsapp_spool.py) stores the spooled deliveries, the same way /webhooks/whatsapp
on the API does, and keeps any it cannot store yet. Meta's verify handshake (GET) is answered here too.
"""
import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from app.config import get_settings
from app.services import whatsapp

MAX_BODY = 5 * 1024 * 1024  # Meta deliveries are a few KB; a signed body this large is not one

app = FastAPI(title="Samvadia WhatsApp receiver", docs_url=None, redoc_url=None, openapi_url=None)
log = logging.getLogger("whatsapp_receiver")


def spool_dir() -> Path:
    folder = Path(get_settings().whatsapp_spool_dir)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def spool(raw: bytes) -> Path:
    """Write one delivery so that a reader never sees half of it: a temp name first, then an atomic rename. The name
    sorts by arrival time, so deliveries are stored in the order Meta sent them."""
    folder = spool_dir()
    name = f"{time.time_ns()}_{hashlib.sha256(raw).hexdigest()[:10]}_{uuid.uuid4().hex[:6]}.json"  # the tail: two identical deliveries in one clock tick never share a name
    tmp = folder / f".{name}.{uuid.uuid4().hex}.tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    final = folder / name
    os.replace(tmp, final)
    return final


@app.get("/health", response_class=PlainTextResponse)
def health() -> str:
    spool_dir()  # fails (500) when the spool folder cannot be written
    return "ok"


@app.get("/webhooks/whatsapp", response_class=PlainTextResponse)
def verify(mode: str = Query("", alias="hub.mode"), token: str = Query("", alias="hub.verify_token"),
           challenge: str = Query("", alias="hub.challenge")):
    expected = get_settings().whatsapp_verify_token
    if mode == "subscribe" and expected and hmac.compare_digest(token.encode(), expected.encode()):
        return challenge
    raise HTTPException(403, "Verification failed.")


@app.post("/webhooks/whatsapp")
async def receive(request: Request):
    if int(request.headers.get("content-length") or 0) > MAX_BODY:
        raise HTTPException(413, "Too large.")
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise HTTPException(413, "Too large.")
    if not whatsapp.verify_signature(get_settings().whatsapp_app_secret, raw, request.headers.get("X-Hub-Signature-256")):
        log.error("WhatsApp webhook refused: bad signature (check WHATSAPP_APP_SECRET); %s bytes", len(raw))
        raise HTTPException(401, "Bad signature.")
    try:
        json.loads(raw)
    except ValueError:
        raise HTTPException(400, "Not JSON.")
    try:
        spool(raw)
    except OSError:
        # Cannot keep it: answer 500 so Meta sends the delivery again, rather than 200 for something we lost
        log.exception("WhatsApp delivery could not be spooled")
        raise HTTPException(500, "Could not keep the delivery.")
    return {"ok": True}
