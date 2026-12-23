"""Neem Ka Thana, Salumbar and Phalodi save in their parent district's folder (the newsroom team, 23 Dec 2026)

They have no folder of their own on the newsroom drive, so their approved stories went to Vartamaan_DND. The stories keep
their own district; only the folder is shared: Neem Ka Thana -> Sikar, Salumbar -> Udaipur, Phalodi -> JODHPUR.
A folder someone set by hand since is left alone.

Revision ID: 0029
Revises: 0028
"""
import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None

# code, the folder before, the folder now (spelling as on the server)
FOLDERS = [("NMK", "Neemkathana", "Sikar"), ("SLB", "Salumbar", "Udaipur"), ("PHL", None, "JODHPUR")]


def _set(code: str, was: str | None, now: str | None) -> None:
    op.execute(sa.text("UPDATE locations SET ftp_folder = :now WHERE code = :code AND ftp_folder IS NOT DISTINCT FROM :was")
               .bindparams(sa.bindparam("now", now, sa.Text), sa.bindparam("was", was, sa.Text), code=code))


def upgrade() -> None:
    for code, was, now in FOLDERS:
        _set(code, was, now)


def downgrade() -> None:
    for code, was, now in FOLDERS:
        _set(code, now, was)
