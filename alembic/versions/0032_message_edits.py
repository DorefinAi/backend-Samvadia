"""WhatsApp messages the reporter edited or deleted: the new text takes the message's place, the earlier one is kept
(owner, 24 Dec 2026)

Revision ID: 0032
Revises: 0031
"""
from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")  # new empty columns take no time; never queue behind a long read
    op.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS edited_at timestamptz, ADD COLUMN IF NOT EXISTS deleted_at timestamptz, "
               "ADD COLUMN IF NOT EXISTS changed_at timestamptz, ADD COLUMN IF NOT EXISTS edits jsonb")


def downgrade() -> None:
    op.execute("ALTER TABLE messages DROP COLUMN IF EXISTS edited_at, DROP COLUMN IF EXISTS deleted_at, "
               "DROP COLUMN IF EXISTS changed_at, DROP COLUMN IF EXISTS edits")
