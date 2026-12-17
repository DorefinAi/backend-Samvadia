"""messages.delivery_status: the WhatsApp ticks of the newsroom's replies

For an 'out' message (0024): Meta's status updates say when the reply was sent, delivered and read, or that it failed
(app/services/whatsapp.tick_moves_on). Both columns are nullable with no default: a catalogue change, no rewrite. The
check is added NOT VALID and then validated, with a short lock_timeout, as in 0024.
"""
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS delivery_status varchar(9)")
    op.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS delivery_status_at timestamptz")
    op.execute("ALTER TABLE messages DROP CONSTRAINT IF EXISTS messages_delivery_status_check")
    op.execute("ALTER TABLE messages ADD CONSTRAINT messages_delivery_status_check "
               "CHECK (delivery_status IS NULL OR delivery_status IN ('sent', 'delivered', 'read', 'failed')) NOT VALID")
    op.execute("ALTER TABLE messages VALIDATE CONSTRAINT messages_delivery_status_check")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE messages DROP CONSTRAINT IF EXISTS messages_delivery_status_check")
    op.execute("ALTER TABLE messages DROP COLUMN IF EXISTS delivery_status_at")
    op.execute("ALTER TABLE messages DROP COLUMN IF EXISTS delivery_status")
