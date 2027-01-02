import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app import opslog
from app.api import camera as camera_api
from app.api import admin, auth, desk, events, feed, live, media, owner, people, reporter, webhooks
from app.config import get_settings
from app.db import SessionLocal
from app.services import slug_model


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Here, not at import: uvicorn has configured its loggers by now (dictConfig would drop a handler added earlier)
    opslog.install("samvadia-api", "api")
    if get_settings().slug_model_enabled:
        threading.Thread(target=slug_model.keep_loaded, name="slug-model", daemon=True).start()  # not waited for
    yield
    opslog.flush()


class NeverCached:
    """The desk's numbers and lists are live: no browser or proxy keeps an answer. Pictures, clips, the feed and the live
    stream set their own Cache-Control and keep it. Plain ASGI, so the live stream passes through untouched."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def marked(message):
            if message["type"] == "http.response.start" and \
                    not any(k.lower() == b"cache-control" for k, _ in message.get("headers", ())):
                message = {**message, "headers": [*message.get("headers", ()), (b"cache-control", b"no-store")]}
            await send(message)

        await self.app(scope, receive, marked)


# The API manual (/docs) and the list of calls are not for the public address; API_DOCS_ENABLED=true shows them while developing
_docs = {} if get_settings().api_docs_enabled else {"docs_url": None, "redoc_url": None, "openapi_url": None}
app = FastAPI(title="Vartmaan AI backend", version="0.1.0", lifespan=lifespan, **_docs)

app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "X-CSRF", "Last-Event-ID"],
    # the desk's part uploads are cross-origin XHRs: the browser shows a 503's Retry-After only when exposed
    expose_headers=["Retry-After"],
    max_age=7200,  # the longest Chrome keeps it: one OPTIONS per address in two hours, not one in ten minutes
)


app.add_middleware(NeverCached)

for module in (auth, reporter, desk, people, media, admin, webhooks, events, live, feed):
    app.include_router(module.router)
app.include_router(camera_api.router)  # camera ingest: /desk/items/{id}/camera, /desk/camera
app.include_router(media.footage_router)  # GET /items/{id}/footage/{key}/thumb|preview

# Owner console API: mounted only when OWNER_API_KEY is set at start-up. The gate runs in front of FastAPI either way,
# so a key removed later still turns every /owner path into 404 before anything is parsed.
app.add_middleware(owner.OwnerGate)
app.add_exception_handler(owner.OwnerError, owner.owner_error_response)
app.add_exception_handler(RequestValidationError, owner.owner_validation_response)
if get_settings().owner_api_enabled:
    app.include_router(owner.router)

if get_settings().storage_backend == "local":
    from app.api import devstorage

    app.include_router(devstorage.router)


@app.get("/health")
def health():
    with SessionLocal() as db:
        db.execute(text("SELECT 1"))
    return {"db": "ok"}
