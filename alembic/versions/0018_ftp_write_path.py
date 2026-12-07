"""media.ftp_write_path, and an index on lower(items.ftp_folder)

media.ftp_write_path: the full FTP path a write of the file was begun at, recorded right before its first byte. The
newsroom FTP allows no read, overwrite, rename or delete, so a cut transfer is finished by appending; only a file at
this very path is ours to append to. A name recorded for another folder, or whose write never began, is never taken
as ours (review, 7 Dec 2026). Existing rows stay NULL: their files are on the FTP already or get a new name.

items_ftp_folder_lower_idx: the upload job looks up the other stories sharing a folder by lower(ftp_folder).

lock_timeout is 5s; if it times out, run again when quieter.

Additive only, and safe to run again. Downgrade drops what this adds (the recorded write paths are lost; a pending
upload then writes under a new name instead of finishing a cut file).

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-07
"""

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.execute("ALTER TABLE media ADD COLUMN IF NOT EXISTS ftp_write_path text")
    # A plain CREATE INDEX locks items against writes while it builds; fine at today's size. If items grows very
    # large, build it with CREATE INDEX CONCURRENTLY instead (outside the migration's transaction).
    op.execute("CREATE INDEX IF NOT EXISTS items_ftp_folder_lower_idx ON items (lower(ftp_folder))")


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.execute("DROP INDEX IF EXISTS items_ftp_folder_lower_idx")
    op.execute("ALTER TABLE media DROP COLUMN IF EXISTS ftp_write_path")
