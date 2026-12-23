"""Neem Ka Thana, Salumbar and Phalodi have no folder on the newsroom drive: they save in Sikar, Udaipur and Jodhpur
(the newsroom team, 23 Dec 2026; migration 0029). The story keeps its own district."""
from datetime import date

import pytest
from sqlalchemy import text

from app.services import footage, save_place

SHARED = {"NMK": "Sikar", "SLB": "Udaipur", "PHL": "JODHPUR"}


class _Drive:
    """A drive with the parents' day folders, listed the way footage.Lister does."""
    def __init__(self, tops):
        month = "DECEMBER 2026"
        self.tree = {"/": [*tops, "Vartamaan_DND"]}
        for t in tops:
            self.tree |= {f"/{t}": [month], f"/{t}/{month}": ["221226", "231226"], f"/{t}/{month}/231226": []}

    def scan(self, path):
        from app.services.ftp import Entry
        return [Entry(name=n, is_dir=True) for n in self.tree.get(path, [])]


@pytest.mark.parametrize(("code", "folder"), SHARED.items())
def test_the_migrated_table_and_the_seed_name_the_parent_folder(stack, code, folder):
    from app.db import engine
    from app.services.districts import seed_districts
    with engine.connect() as conn:
        row = conn.execute(text("SELECT code, name, ftp_folder FROM locations WHERE code = :c"), {"c": code}).one()
    seed = next(d for d in seed_districts() if d.code == code)
    assert row.ftp_folder == seed.ftp_folder == folder
    assert row.name == seed.name  # still its own district


@pytest.mark.parametrize("folder", SHARED.values())
def test_the_story_lands_in_the_parents_day_folder(monkeypatch, folder):
    monkeypatch.setattr(footage, "_cache", {})  # this made-up drive stays out of the other tests' listings
    lister = footage.Lister(_Drive(set(SHARED.values())), ttl=0)
    spot = save_place.place(lister, folder, date(2026, 12, 23), "231226_X_TEST_AV_RAM", fallback_root="/Vartamaan_DND")
    assert spot.folder.startswith(f"/{folder}/DECEMBER 2026/231226/")
