"""A file the desk takes off a story in New story (owner, 24 Dec 2026): kept with its message, never saved with the story

Revision ID: 0030
Revises: 0029
"""
from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")  # a new empty column takes no time; never queue behind a long read
    op.execute("ALTER TABLE media ADD COLUMN IF NOT EXISTS left_out_at timestamptz")  # safe to run again


def downgrade() -> None:
    op.execute("ALTER TABLE media DROP COLUMN IF EXISTS left_out_at")
