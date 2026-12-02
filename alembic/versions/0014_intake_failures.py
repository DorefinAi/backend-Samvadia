"""intake failures: WhatsApp messages and emails that could not be stored, kept so nothing is lost

app/services/missed.py: a message whose storing failed is written here with its raw content and the error (its own
transaction, so the rest of the delivery still goes in). The retry_intake_failures job tries it again; when it still
fails after INTAKE_RETRY_HOURS it becomes a warning story on the desk and the row is closed (resolved_at, how).
One row per (source, external_id).

Additive only: a new table and one partial index. Downgrade drops it.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-02
"""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    CREATE TABLE IF NOT EXISTS intake_failures (
        id bigserial PRIMARY KEY,
        source text NOT NULL CHECK (source IN ('whatsapp', 'outlook')),
        external_id text NOT NULL,
        sender_contact text,
        sender_name text,
        received_at timestamptz,
        raw jsonb NOT NULL DEFAULT '{}'::jsonb,
        error text NOT NULL,
        attempts integer NOT NULL DEFAULT 1,
        created_at timestamptz NOT NULL DEFAULT now(),
        last_tried_at timestamptz NOT NULL DEFAULT now(),
        resolved_at timestamptz,
        resolved_how text CHECK (resolved_how IN ('stored', 'warning_story')),
        item_id uuid REFERENCES items (id) ON DELETE SET NULL,
        UNIQUE (source, external_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_intake_failures_open ON intake_failures (last_tried_at) WHERE resolved_at IS NULL",
]

DOWNGRADE = ["DROP TABLE IF EXISTS intake_failures"]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
