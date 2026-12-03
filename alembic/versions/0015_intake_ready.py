"""intake state "ready": the slug is built and the files are kept here until the desk approves

With FTP_UPLOAD_ON=approve a closed story waits in "ready" instead of uploading at once; Approve queues the upload
(app/intake.py finalize, app/api/desk.py approve). Only the check constraint on items.intake_state changes.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-03
"""

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

STATES = "'collecting', 'needs_desk', 'uploading', 'on_ftp', 'ftp_failed'"


def upgrade() -> None:
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS items_intake_state_check")
    op.execute(f"ALTER TABLE items ADD CONSTRAINT items_intake_state_check CHECK (intake_state IN ({STATES}, 'ready'))")


def downgrade() -> None:
    op.execute("UPDATE items SET intake_state = 'needs_desk' WHERE intake_state = 'ready'")
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS items_intake_state_check")
    op.execute(f"ALTER TABLE items ADD CONSTRAINT items_intake_state_check CHECK (intake_state IN ({STATES}))")
