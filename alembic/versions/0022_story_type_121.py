"""Story type 121 (one to one)

items.story_type may now be '121' (items_story_type_check). Same swap as 0005: drop and add the check; the table is
small and the new list only widens the old one, so no existing row can fail it. Safe to run again.
"""
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

NEW = "('AV', 'AVB', 'PKG', 'SF', 'WT', 'PTC', 'BYTE', 'LIVE', 'TEXT', 'BRIEF', '121')"
OLD = "('AV', 'AVB', 'PKG', 'SF', 'WT', 'PTC', 'BYTE', 'LIVE', 'TEXT', 'BRIEF')"


def _swap(types: str) -> None:
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS items_story_type_check")
    op.execute(f"ALTER TABLE items ADD CONSTRAINT items_story_type_check CHECK (story_type IS NULL OR story_type IN {types})")


def upgrade() -> None:
    _swap(NEW)


def downgrade() -> None:
    op.execute("UPDATE items SET story_type = NULL WHERE story_type = '121'")
    _swap(OLD)
