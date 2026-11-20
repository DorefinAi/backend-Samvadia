"""login_event: every sign-in attempt, for Sentry's sign-ins page (GET /owner/ops/logins); indexes for GET /owner/ops/*

dev-docs/ops-status-contract.md section 5. Additive: one new table plus new indexes (IF NOT EXISTS); no column or row
of an existing table changes, so it runs on existing data. login_event is append-only; ix_login_event_at serves the
per-day read and the 90-day retention delete (cleanup job); ix_login_event_session finds the sign-in (IP) behind an
active session.

The other indexes keep the ops summary off sequential scans of big tables (partial, so they stay small):
    ix_media_on_ftp_updated    media on FTP by time: the day's finished uploads, the ftp check's last good upload
    ix_items_open_review       items waiting for / parked by the desk
    ix_items_in_intake         items still collecting or uploading
    ix_items_whatsapp_last     the whatsapp check's last message
    ix_jobs_status_updated     failed jobs by day, the last job error per check
Plain CREATE INDEX (inside the migration's transaction): writes to media, items and jobs wait while each builds,
a few seconds on today's data.

Downgrade drops the table and these indexes, so the recorded sign-ins are lost (operational data only).

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-20
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    CREATE TABLE IF NOT EXISTS login_event (
        id bigserial PRIMARY KEY,
        at timestamptz NOT NULL DEFAULT now(),
        app text NOT NULL,
        username text NOT NULL,
        user_id uuid REFERENCES users (id) ON DELETE SET NULL,
        ip text,
        user_agent text,
        result text NOT NULL,
        session_id uuid,
        CONSTRAINT login_event_app_check CHECK (app IN ('assignment-desk', 'reporter-portal')),
        CONSTRAINT login_event_result_check
            CHECK (result IN ('success', 'bad_password', 'totp_failed', 'locked', 'unknown_user'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_login_event_at ON login_event (at)",
    "CREATE INDEX IF NOT EXISTS ix_login_event_session ON login_event (session_id) WHERE session_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_media_on_ftp_updated ON media (updated_at) WHERE state = 'on_ftp'",
    "CREATE INDEX IF NOT EXISTS ix_items_open_review ON items (review_state) "
    "WHERE review_state IN ('pending', 'held', 'sent_back')",
    "CREATE INDEX IF NOT EXISTS ix_items_in_intake ON items (intake_state) "
    "WHERE intake_state IN ('collecting', 'uploading')",
    "CREATE INDEX IF NOT EXISTS ix_items_whatsapp_last ON items (last_message_at) WHERE source = 'whatsapp'",
    "CREATE INDEX IF NOT EXISTS ix_jobs_status_updated ON jobs (status, updated_at)",
]

DOWNGRADE = [
    "DROP INDEX IF EXISTS ix_jobs_status_updated",
    "DROP INDEX IF EXISTS ix_items_whatsapp_last",
    "DROP INDEX IF EXISTS ix_items_in_intake",
    "DROP INDEX IF EXISTS ix_items_open_review",
    "DROP INDEX IF EXISTS ix_media_on_ftp_updated",
    "DROP TABLE IF EXISTS login_event",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
