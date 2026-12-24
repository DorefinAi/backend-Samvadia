"""A reporter's sub-district, optional (owner, 24 Dec 2026). Only information: the district decides the folder and slug.

Revision ID: 0033
Revises: 0032
"""
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE reporters ADD COLUMN IF NOT EXISTS sub_district text")


def downgrade() -> None:
    op.execute("ALTER TABLE reporters DROP COLUMN IF EXISTS sub_district")
