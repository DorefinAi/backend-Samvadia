"""media previews: size, length and derived thumbnail/preview files for the desk's chat view

app/services/previews.py fills these when a WhatsApp or Outlook file lands in Storage. Additive: six nullable columns
on media (no default, so Postgres only touches the catalog, not the rows) and two partial indexes; existing rows simply
have no thumbnail. The derived files live in Storage under previews/<media id>/ and outlive the original, which goes to
FTP and is deleted from Storage as before.

    ix_media_preview_expires   purge_previews: previews past preview_expires_at (rows that still hold one)
    ix_media_thumb_created     purge_previews: thumbnails older than THUMB_KEEP_DAYS (rows that still hold one)
Plain CREATE INDEX (inside the migration's transaction): each still reads the whole table once, and writes to media
wait while it does (seconds at today's size; use CREATE INDEX CONCURRENTLY if media grows very large). lock_timeout
5s, as in 0006/0007: if a long transaction holds media, the migration fails fast instead of blocking the desk.

Downgrade drops the columns and indexes. The files in Storage under previews/ are left behind (delete that folder by
hand if wanted); nothing else is lost.

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-24
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"

UPGRADE = [
    LOCK_TIMEOUT,
    """
    ALTER TABLE media
        ADD COLUMN IF NOT EXISTS width integer,
        ADD COLUMN IF NOT EXISTS height integer,
        ADD COLUMN IF NOT EXISTS duration_seconds double precision,
        ADD COLUMN IF NOT EXISTS thumb_key text,
        ADD COLUMN IF NOT EXISTS preview_key text,
        ADD COLUMN IF NOT EXISTS preview_expires_at timestamptz
    """,
    "CREATE INDEX IF NOT EXISTS ix_media_preview_expires ON media (preview_expires_at) WHERE preview_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_media_thumb_created ON media (created_at) WHERE thumb_key IS NOT NULL",
]

DOWNGRADE = [
    LOCK_TIMEOUT,
    "DROP INDEX IF EXISTS ix_media_thumb_created",
    "DROP INDEX IF EXISTS ix_media_preview_expires",
    """
    ALTER TABLE media
        DROP COLUMN IF EXISTS preview_expires_at,
        DROP COLUMN IF EXISTS preview_key,
        DROP COLUMN IF EXISTS thumb_key,
        DROP COLUMN IF EXISTS duration_seconds,
        DROP COLUMN IF EXISTS height,
        DROP COLUMN IF EXISTS width
    """,
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
