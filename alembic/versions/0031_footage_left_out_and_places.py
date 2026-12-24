"""Footage files the desk takes off a story (by name, the drive is never touched), and the place folder inside a district
(owner, 24 Dec 2026: Jhunjhunu keeps Chirawa, Nawalgarh, ... as folders of their own)

Revision ID: 0031
Revises: 0030
"""
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None

# The folder's name on the drive (spelling as there) -> the name the desk sees
JHUNJHUNU = ('{"places": {"BHUHANA": "Buhana", "CHIRAWA": "Chirawa", "mandawa": "Mandawa", "NAWALAGARH": "Nawalgarh", '
             '"PILANI": "Pilani", "SINGHANA": "Singhana", "Surajgarh": "Surajgarh", "udaipurwati": "Udaipurwati"}}')


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")  # new empty columns take no time; never queue behind a long read
    op.execute("ALTER TABLE items ADD COLUMN IF NOT EXISTS footage_left_out jsonb, ADD COLUMN IF NOT EXISTS place_folder text")
    op.execute(f"UPDATE locations SET folder_rules = coalesce(folder_rules, '{{}}'::jsonb) || '{JHUNJHUNU}'::jsonb "
               "WHERE lower(ftp_folder) = 'jhunjhunu'")


def downgrade() -> None:
    op.execute("UPDATE locations SET folder_rules = nullif(folder_rules - 'places', '{}'::jsonb) WHERE folder_rules ? 'places'")
    op.execute("ALTER TABLE items DROP COLUMN IF EXISTS footage_left_out, DROP COLUMN IF EXISTS place_folder")
