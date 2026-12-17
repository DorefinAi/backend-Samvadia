"""messages.direction: replies the newsroom sent from its phone

'in' (default): a message to the newsroom, as before. 'out': a reply the newsroom sent from the WhatsApp Business app
(coexistence), reported by Meta's smb_message_echoes webhook field. An 'out' message is shown in the story's
conversation only: never in its text, headline, slug, unread count or the reporter's copy.

Gentle on a live table: the column with a constant default is a catalogue change (Postgres 11+, no rewrite); the check
is added NOT VALID (no scan under the exclusive lock) and then validated (a scan under a lock that lets reads and
writes go on). A short lock_timeout: the migration fails fast instead of queueing every query behind it.
"""
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS direction varchar(3) NOT NULL DEFAULT 'in'")
    op.execute("ALTER TABLE messages DROP CONSTRAINT IF EXISTS messages_direction_check")
    op.execute("ALTER TABLE messages ADD CONSTRAINT messages_direction_check CHECK (direction IN ('in', 'out')) "
               "NOT VALID")
    op.execute("ALTER TABLE messages VALIDATE CONSTRAINT messages_direction_check")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE messages DROP CONSTRAINT IF EXISTS messages_direction_check")
    op.execute("ALTER TABLE messages DROP COLUMN IF EXISTS direction")
