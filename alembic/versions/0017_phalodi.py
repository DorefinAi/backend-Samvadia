"""Phalodi district (PHL)

One of the 8 districts created in 2023 that Rajasthan kept when it cancelled 9 others in Dec 2024. The other seven
(Beawar, Balotra, Deeg, Didwana-Kuchaman, Khairthal-Tijara, Kotputli-Behror, Salumbar) were already in locations.
No FTP folder of its own yet (newsroom FTP survey, 3 Dec 2026): ftp_folder stays empty, so approved Phalodi stories
without footage are saved under Vartamaan_DND until the desk sets a folder.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-03
"""

import logging

import sqlalchemy as sa
from alembic import op

log = logging.getLogger("alembic.runtime.migration")

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.get_bind().execute(sa.text(
        "INSERT INTO locations (code, name, name_hi, ftp_folder, aliases) "
        "VALUES ('PHL', 'Phalodi', 'फलोदी', NULL, :aliases) ON CONFLICT (code) DO NOTHING"
    ).bindparams(sa.bindparam("aliases", type_=sa.ARRAY(sa.Text))), {"aliases": ["PHL", "PHALODI", "LOHAWAT"]})


def downgrade() -> None:
    """Removes Phalodi only when nothing points at it. Stories, reporters or events filed under PHL are never moved
    or blanked by a downgrade: the district stays, and the downgrade says so (review 21)."""
    in_use = op.get_bind().execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM items WHERE district_code = 'PHL') "
        "OR EXISTS (SELECT 1 FROM reporters WHERE district_code = 'PHL') "
        "OR EXISTS (SELECT 1 FROM story_events WHERE district_code = 'PHL')")).scalar()
    if in_use:
        log.warning("0017 downgrade: Phalodi (PHL) is in use by stories, reporters or events; the district is kept")
        return
    op.execute("DELETE FROM locations WHERE code = 'PHL'")
