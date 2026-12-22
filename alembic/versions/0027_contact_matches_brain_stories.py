"""Contact matches, daily message checks and the brain's stories (owner, 22 Dec 2026)

New tables only: nothing existing is changed or locked, and the desk reads none of them.

  contact_matches  a WhatsApp number and an email that look like the same reporter, found by the nightly worker
                   (samvadia/contact-match/nightly.py). It only ever adds or refreshes 'pending' rows; a person approves or
                   rejects, and nothing is linked in reporters by itself
  message_days     messages stored per day (India time) and channel, with a warning when a day looks incomplete
  brain_stories    stories with the 7 tags for the brain (samvadia-model/training). Kept apart from items so old stories
                   never show on the desk or touch duplicates, slugs or the feed. state: draft (tagged by the AI) or
                   checked (a person confirmed it); gold: kept for testing, never for training

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-22
"""
from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    CREATE TABLE IF NOT EXISTS contact_matches (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        phone text NOT NULL,
        email text NOT NULL,
        verdict text NOT NULL CHECK (verdict IN ('sure', 'likely', 'check')),
        score integer NOT NULL,
        phone_name text,
        email_name text,
        evidence jsonb NOT NULL DEFAULT '{}'::jsonb,
        state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'approved', 'rejected')),
        decided_by text,
        decided_at timestamptz,
        first_seen timestamptz NOT NULL DEFAULT now(),
        last_seen timestamptz NOT NULL DEFAULT now(),
        UNIQUE (phone, email)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_contact_matches_state ON contact_matches (state, verdict)",
    """
    CREATE TABLE IF NOT EXISTS message_days (
        day date NOT NULL,
        source text NOT NULL,
        messages integer NOT NULL,
        warning text,
        checked_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (day, source)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS brain_stories (
        id text PRIMARY KEY,
        source text NOT NULL,
        source_file text,
        slug text,
        body text NOT NULL,
        story_date timestamptz,
        story_format text,
        headline text,
        beat text,
        event_key text,
        event_name text,
        entities text[] NOT NULL DEFAULT '{}',
        urgency text,
        sensitivity text,
        flags text[] NOT NULL DEFAULT '{}',
        district_code text,
        rule_district_code text,
        reporter_name text,
        tag_sources jsonb NOT NULL DEFAULT '{}'::jsonb,
        errors jsonb NOT NULL DEFAULT '[]'::jsonb,
        model text,
        label_version text,
        state text NOT NULL DEFAULT 'draft' CHECK (state IN ('draft', 'checked')),
        gold boolean NOT NULL DEFAULT false,
        checked_by text,
        checked_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_brain_stories_date ON brain_stories (story_date)",
    "CREATE INDEX IF NOT EXISTS ix_brain_stories_state ON brain_stories (state, gold)",
]


def upgrade() -> None:
    for sql in UPGRADE:
        op.execute(sql)


def downgrade() -> None:
    for table in ("brain_stories", "message_days", "contact_matches"):
        op.execute(f"DROP TABLE IF EXISTS {table}")
