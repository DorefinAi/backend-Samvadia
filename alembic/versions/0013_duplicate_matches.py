"""duplicate matches: possible duplicate stories, scored by app/services/duplicates.py

One row per pair the check found alike (score >= DUPLICATE_POSSIBLE): item_id is the story that was checked,
other_id the earlier or later story it looks like. A story's rows are replaced each time it is checked (when it
closes, and when the desk edits its headline or text). Both foreign keys cascade.

Additive only: a new table and two indexes. Downgrade drops the table (the scores can be recomputed).

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-02
"""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    CREATE TABLE IF NOT EXISTS duplicate_matches (
        item_id uuid NOT NULL REFERENCES items (id) ON DELETE CASCADE,
        other_id uuid NOT NULL REFERENCES items (id) ON DELETE CASCADE,
        score double precision NOT NULL,
        level text NOT NULL CHECK (level IN ('likely', 'possible')),
        reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (item_id, other_id),
        CHECK (item_id <> other_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_duplicate_matches_other ON duplicate_matches (other_id)",
]

DOWNGRADE = ["DROP TABLE IF EXISTS duplicate_matches"]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
