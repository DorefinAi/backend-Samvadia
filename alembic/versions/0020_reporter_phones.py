"""reporter_phones (several numbers per reporter) and known_numbers (useful numbers that are not reporters)

reporter_phones: like reporter_emails. A WhatsApp message from any of a reporter's numbers is that reporter's.
reporters.phone stays as the first number, for older clients; existing numbers are copied in.

known_numbers: desk staff, offices, officials and sources the desk knows by name. Never treated as reporters.

Additive only, and safe to run again. Downgrade drops both tables (reporters.phone keeps the first number).

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-08
"""

from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""CREATE TABLE IF NOT EXISTS reporter_phones (
        id bigserial PRIMARY KEY,
        reporter_id uuid NOT NULL REFERENCES reporters(id) ON DELETE CASCADE,
        phone varchar(20) NOT NULL UNIQUE,
        position integer NOT NULL DEFAULT 0,
        created_at timestamptz NOT NULL DEFAULT now())""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_reporter_phones_reporter_id ON reporter_phones (reporter_id)")
    op.execute("""INSERT INTO reporter_phones (reporter_id, phone, position)
        SELECT id, phone, 0 FROM reporters WHERE phone IS NOT NULL AND phone <> '' ON CONFLICT (phone) DO NOTHING""")
    op.execute("""CREATE TABLE IF NOT EXISTS known_numbers (
        id bigserial PRIMARY KEY,
        phone varchar(20) NOT NULL UNIQUE,
        name text NOT NULL,
        kind varchar(16) NOT NULL DEFAULT 'other',
        note text,
        created_at timestamptz NOT NULL DEFAULT now())""")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS known_numbers")
    op.execute("DROP TABLE IF EXISTS reporter_phones")
