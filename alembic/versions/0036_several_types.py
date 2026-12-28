"""Several visual types on one story ("AV_AVB", joined as in the slug) and four more types: VO, VOXPOP, SPL, GFX
(owner, 28 Dec 2026).

Revision ID: 0036
Revises: 0035
"""
from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None

BEFORE = "'AV', 'AVB', 'PKG', 'SF', 'WT', 'PTC', 'BYTE', 'LIVE', 'TEXT', 'BRIEF', '121', 'NONE'"
ONE = "(AV|AVB|PKG|SF|WT|PTC|BYTE|LIVE|TEXT|BRIEF|121|VO|VOXPOP|SPL|GFX)"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS items_story_type_check")
    op.execute("ALTER TABLE items ALTER COLUMN story_type TYPE varchar(40)")  # longer only: no table rewrite
    op.execute("ALTER TABLE items ADD CONSTRAINT items_story_type_check CHECK (story_type IS NULL OR story_type = 'NONE' "
               f"OR story_type ~ '^{ONE}(_{ONE}){{0,3}}$')")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("LOCK TABLE items IN ACCESS EXCLUSIVE MODE")
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS items_story_type_check")
    op.execute("UPDATE items SET story_type = split_part(story_type, '_', 1) WHERE story_type LIKE '%\\_%'")
    op.execute(f"UPDATE items SET story_type = 'AV' WHERE story_type NOT IN ({BEFORE})")
    op.execute("ALTER TABLE items ALTER COLUMN story_type TYPE varchar(8)")
    op.execute(f"ALTER TABLE items ADD CONSTRAINT items_story_type_check CHECK (story_type IS NULL OR story_type IN ({BEFORE}))")
