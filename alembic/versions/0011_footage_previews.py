"""footage previews: thumbnails and 480p clips of the reporter's own footage on the newsroom FTP

app/services/footage_previews.py fills this table from a worker job on the "previews" queue. One row per FTP file,
keyed by the file's identity (sha1 of full path | size | modified, first 20 hex), so two items pointing at the same
folder share the work and an unchanged file is never redone. Not linked to items by a foreign key: an item's
footage_files say which keys are its own.

Additive only: a new table and two partial indexes for purge_previews. Nothing existing is read or locked, so it is
safe on a live database. Downgrade drops the table; the files in Storage under previews/footage/ are left behind
(delete that folder by hand if wanted).

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-30
"""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    CREATE TABLE IF NOT EXISTS footage_previews (
        key varchar(20) PRIMARY KEY,
        path text NOT NULL,
        size bigint,
        modified text,
        kind varchar(8) NOT NULL,
        width integer,
        height integer,
        duration_seconds double precision,
        thumb_key text,
        preview_key text,
        preview_expires_at timestamptz,
        state varchar(8) NOT NULL DEFAULT 'pending',
        error text,
        made_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT footage_previews_kind_check CHECK (kind IN ('image', 'video', 'other')),
        CONSTRAINT footage_previews_state_check CHECK (state IN ('pending', 'done', 'failed', 'skipped'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_footage_previews_expires ON footage_previews (preview_expires_at) "
    "WHERE preview_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_footage_previews_thumb_made ON footage_previews (made_at) "
    "WHERE thumb_key IS NOT NULL",
]

DOWNGRADE = ["DROP TABLE IF EXISTS footage_previews"]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
