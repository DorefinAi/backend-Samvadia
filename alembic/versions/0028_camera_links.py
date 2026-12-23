"""Camera ingest links (owner, 23 Dec 2026)

A new table only. One row per video on the camera ingest drive that belongs to a story: the file stays on that drive, the
story keeps its path (app/services/camera.py). A row the desk took off keeps removed_at, so the automatic match never puts
that video back on the story.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-23
"""
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE IF NOT EXISTS camera_links (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        item_id uuid NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        path text NOT NULL,
        is_dir boolean NOT NULL DEFAULT false,
        size_bytes bigint,
        modified_at timestamptz,
        how text NOT NULL CONSTRAINT camera_links_how_check CHECK (how IN ('name', 'slug', 'desk')),
        added_by uuid REFERENCES users(id),
        created_at timestamptz NOT NULL DEFAULT now(),
        removed_by uuid REFERENCES users(id),
        removed_at timestamptz,
        CONSTRAINT camera_links_once UNIQUE (item_id, path)
    )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS camera_links_path_idx ON camera_links (path) WHERE removed_at IS NULL")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS camera_links")
