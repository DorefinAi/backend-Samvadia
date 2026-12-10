import pytest
"""Loaded before any test module imports the app.

- The owner API (/owner/*) is mounted only when OWNER_API_KEY is set at start-up, so tests set a throwaway key here.
  Tests that need it off change the setting at run time; the OwnerGate reads it on every request.
- Tests never read the local .env, and the database URL points nowhere until the integration stack sets its
  throwaway Postgres, so no test can reach a real database.
"""
import os

TEST_OWNER_KEY = "owner-key-for-tests-0123456789-abcdefghij"  # 40 chars, tests only
os.environ["OWNER_API_KEY"] = TEST_OWNER_KEY
os.environ["DATABASE_URL"] = "postgresql://nobody@127.0.0.1:1/not-a-database"
os.environ["OPS_LOG_ENABLED"] = "false"

import app.config  # noqa: E402

app.config.Settings.model_config["env_file"] = None
app.config.get_settings.cache_clear()


@pytest.fixture
def slug_date_always_trusted(monkeypatch):
    """Tests that keep a fixed date (031226) in the slug while the story arrives "now": trust the slug's date."""
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "slug_date_before_days", 100000)
