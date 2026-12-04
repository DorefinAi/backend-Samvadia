"""Phalodi district (PHL)

One of the 8 districts created in 2023 that Rajasthan kept when it cancelled 9 others in Dec 2024. The other seven
(Beawar, Balotra, Deeg, Didwana-Kuchaman, Khairthal-Tijara, Kotputli-Behror, Salumbar) were already in locations.
No FTP folder of its own yet (newsroom FTP survey, 3 Dec 2026): ftp_folder stays empty, so approved Phalodi stories
without footage are saved under Vartamaan_DND until the desk sets a folder.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-03
"""

import sqlalchemy as sa
from alembic import op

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
    op.execute("DELETE FROM locations WHERE code = 'PHL' AND NOT EXISTS "
               "(SELECT 1 FROM items WHERE items.district_code = 'PHL')")
