"""items.arrival_save: portal v2 stories are saved on arrival

Boolean, NOT NULL, default false (a constant default is a catalogue change in Postgres 11+, no table rewrite). Set by
the cloud-portal pull for a v2 story: its folder and story text go to FTP_WRITE_ROOT (Vartamaan_DND) when the story
closes, whatever FTP_UPLOAD_ON says. Every existing row stays false.
"""
import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE items ADD COLUMN IF NOT EXISTS arrival_save boolean NOT NULL DEFAULT false")


def downgrade() -> None:
    op.execute("ALTER TABLE items DROP COLUMN IF EXISTS arrival_save")
