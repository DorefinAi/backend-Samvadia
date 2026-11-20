"""Integration tests: the real API, migrations and Postgres (a throwaway pgserver).

    .venv/Scripts/python -m pytest tests
    TEST_DATABASE_URL=postgresql://... .venv/Scripts/python -m pytest tests   # an installed Postgres

With TEST_DATABASE_URL the tests use that database instead of a throwaway pgserver one. Every table in it
is emptied before each test, so point it at a database kept for tests only. It needs pgvector available.
No FTP, Storage, Meta or Graph is touched: these tests write rows directly and read them through the owner API.
"""
import logging
import os
import shutil
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "test-pass-123"


class Stack:
    def __init__(self, database_url: str, engine):
        self.database_url, self.engine = database_url, engine


@pytest.fixture(scope="session")
def stack():
    work = Path(tempfile.mkdtemp(prefix="vai-ops-"))
    pg = None
    database_url = os.environ.get("TEST_DATABASE_URL")
    if not database_url:
        import pgserver
        pg = pgserver.get_server(str(work / "pg"), cleanup_mode="stop")
        database_url = pg.get_uri()

    os.environ.update(
        DATABASE_URL=database_url, COOKIE_SECURE="false", FTP_HOST="", MS_TENANT_ID="", MS_CLIENT_ID="",
        MS_CLIENT_SECRET="", MS_MAILBOX="", WHATSAPP_TOKEN="", WHATSAPP_APP_SECRET="", FEED_SECRET="feed-secret",
        OCTOPUS_ALLOWED_IPS="", REPORTER_PORTAL_ORIGINS="", OPS_LOG_ENABLED="false",
    )

    from sqlalchemy import create_engine

    import app.db
    from app.config import get_settings
    get_settings.cache_clear()
    app.db.engine.dispose()
    app.db.engine = create_engine(get_settings().sqlalchemy_url, pool_pre_ping=True, pool_size=5, max_overflow=5)
    app.db.SessionLocal.configure(bind=app.db.engine)

    from alembic import command
    from alembic.config import Config
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    command.upgrade(cfg, "head")
    # alembic.ini's logging config switches off loggers created before it; the tests read some of them
    for logger in logging.root.manager.loggerDict.values():
        if isinstance(logger, logging.Logger):
            logger.disabled = False

    yield Stack(database_url, app.db.engine)
    app.db.engine.dispose()
    if pg is not None:
        pg.cleanup()
    shutil.rmtree(work, ignore_errors=True)


@pytest.fixture(autouse=True)
def clean(stack):
    """Empty tables (locations and the decision lookups stay: they are seeded by migrations)."""
    from sqlalchemy import text

    import app.db
    from app.db import session_scope
    from app.security import login_limiter, owner_limiter

    assert app.db.engine is stack.engine  # never empty anything but the test database
    with session_scope() as db:
        tables = [r[0] for r in db.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename NOT IN "
            "('alembic_version', 'locations', 'decision_actions', 'reject_reasons', 'approve_reasons')"))]
        db.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE"))
    for limiter in (login_limiter, owner_limiter):
        limiter.failures.clear()
        limiter.refused.clear()
    yield


@pytest.fixture
def make_user():
    from app.config import get_settings
    from app.db import session_scope
    from app.models import User
    from app.security import hash_password

    def make(username: str, role: str, active: bool = True, name: str | None = None):
        with session_scope() as db:
            user = User(org_id=get_settings().org_id, name=name or username.title(), username=username,
                        password_hash=hash_password(PASSWORD), role=role, active=active)
            db.add(user)
            db.flush()
            return user.id
    return make


@pytest.fixture
def owner():
    """The owner API as Sentry calls it: the key and an actor on every request."""
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    client.headers.update({"Authorization": f"Bearer {os.environ['OWNER_API_KEY']}", "X-Owner-Actor": "vansh"})
    return client


@pytest.fixture
def anon():
    from fastapi.testclient import TestClient

    from app.main import app
    return TestClient(app)
