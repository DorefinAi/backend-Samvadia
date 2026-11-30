"""item reads: per-person read / unread state of desk stories (like WhatsApp)

app/services/reads.py: one row per (user, item) once that user opens the story (POST /desk/items/{id}/read) or marks
it unread (POST /desk/items/{id}/unread). Both foreign keys cascade, so deleting a user or an item takes its rows.

Baseline: the migration stores its own time in kv as unread_cutoff {"at": <now>}. A story received before that time
counts as read up to the cutoff for a user with no row (messages received after the cutoff still count as new), so the
feature does not light up every old story on the day it ships. Re-running the upgrade keeps the first cutoff
(ON CONFLICT DO NOTHING).

Additive only: a new table, its index, and one kv row. Nothing existing is locked beyond the kv insert. Downgrade drops
the table and the kv row (everyone's read marks are lost; nothing else).

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-30
"""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    CREATE TABLE IF NOT EXISTS item_reads (
        user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        item_id uuid NOT NULL REFERENCES items (id) ON DELETE CASCADE,
        seen_at timestamptz NOT NULL,
        marked_unread boolean NOT NULL DEFAULT false,
        PRIMARY KEY (user_id, item_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_item_reads_item ON item_reads (item_id)",
    """
    INSERT INTO kv (key, value, updated_at)
    VALUES ('unread_cutoff', jsonb_build_object('at', to_char(now() AT TIME ZONE 'UTC',
                                                             'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')), now())
    ON CONFLICT (key) DO NOTHING
    """,
]

DOWNGRADE = [
    "DELETE FROM kv WHERE key = 'unread_cutoff'",
    "DROP TABLE IF EXISTS item_reads",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
