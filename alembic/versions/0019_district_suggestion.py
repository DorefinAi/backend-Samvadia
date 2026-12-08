"""items.district_suggestion, and two small indexes for the sender's usual district

items.district_suggestion (jsonb, nullable): a district suggested for a story that has none, shown to the desk and
never applied by itself: {code, name, name_hi, source, reason} (app/services/district_suggest.py). Existing rows stay
NULL; nothing is backfilled.

items_reporter_district_idx / items_sender_district_idx: the suggestion looks up the sender's latest stories that
have a district (by reporter, else by channel + sender address). Partial (district_code IS NOT NULL), so they stay
small.

lock_timeout is 5s; if it times out, run again when quieter.

Additive only, and safe to run again. Downgrade drops what this adds (the stored suggestions are lost; they are
worked out again as messages arrive).

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-07
"""

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.execute("ALTER TABLE items ADD COLUMN IF NOT EXISTS district_suggestion jsonb")
    # A plain CREATE INDEX locks items against writes while it builds; fine at today's size. If items grows very
    # large, build them with CREATE INDEX CONCURRENTLY instead (outside the migration's transaction).
    op.execute("CREATE INDEX IF NOT EXISTS items_reporter_district_idx ON items (reporter_id, received_at) "
               "WHERE district_code IS NOT NULL")
    op.execute("CREATE INDEX IF NOT EXISTS items_sender_district_idx ON items (source, sender_contact, received_at) "
               "WHERE district_code IS NOT NULL")


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.execute("DROP INDEX IF EXISTS items_sender_district_idx")
    op.execute("DROP INDEX IF EXISTS items_reporter_district_idx")
    op.execute("ALTER TABLE items DROP COLUMN IF EXISTS district_suggestion")
