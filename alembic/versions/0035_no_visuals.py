"""Story type "NONE": the desk chose No Visuals, so the slug carries no type (owner, 26 Dec 2026).

Revision ID: 0035
Revises: 0034
"""
from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None

BEFORE = "'AV', 'AVB', 'PKG', 'SF', 'WT', 'PTC', 'BYTE', 'LIVE', 'TEXT', 'BRIEF', '121'"


def _types(values: str) -> None:
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS items_story_type_check")
    op.execute(f"ALTER TABLE items ADD CONSTRAINT items_story_type_check CHECK (story_type IS NULL OR story_type IN ({values}))")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _types(f"{BEFORE}, 'NONE'")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("LOCK TABLE items IN ACCESS EXCLUSIVE MODE")
    op.execute("UPDATE items SET story_type = 'TEXT' WHERE story_type = 'NONE'")
    _types(BEFORE)
