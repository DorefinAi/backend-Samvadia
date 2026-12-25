"""Footage status "none": the desk says a story has no footage, so it is not looked for (owner, 25 Dec 2026).

Revision ID: 0034
Revises: 0033
"""
from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None

BEFORE = "'not_checked', 'waiting', 'found', 'not_found', 'manual'"


def _states(values: str) -> None:
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS items_footage_status_check")
    op.execute(f"ALTER TABLE items ADD CONSTRAINT items_footage_status_check CHECK (footage_status IN ({values}))")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _states(f"{BEFORE}, 'none'")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("LOCK TABLE items IN ACCESS EXCLUSIVE MODE")  # first, so no waiting desk change can deadlock with it
    op.execute("UPDATE items SET footage_status = 'not_checked' WHERE footage_status = 'none'")
    _states(BEFORE)
