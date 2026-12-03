"""save_place: where an approved story's files go, named the way each district names its folders (live FTP survey,
3 Dec 2026). A fake read-only FTP tree stands in for the newsroom server."""
from datetime import date

import pytest

from app.services import ftp
from app.services.footage import Lister
from app.services.save_place import like, place

TREE = {
    "/Jaipur": ["NOV", "DEC"], "/Jaipur/DEC": ["011226", "021226", "031226"],
    "/DIDWANA-KUCHAMAN": ["NOV_2026", "DEC_2026"], "/DIDWANA-KUCHAMAN/DEC_2026": ["01_DEC", "02_DEC", "03_DEC"],
    "/BIKANER": ["2026"], "/BIKANER/2026": ["NOVEMBER", "DECEMBER"], "/BIKANER/2026/DECEMBER": ["021226", "031226"],
    "/Bhilwara": ["DEC"], "/Bhilwara/DEC": ["021226_BHL11_KOTDI_RATH_AV_RAJENDRA", "031226_BHL 4_PRADHAN_AV_ANIL"],
    "/JAIPUR RULAR": ["December"], "/JAIPUR RULAR/December": ["CHOMU(JAIPUR)", "JOBNER (JAIPUR)", "jamwaramgarh"],
    "/ALWER": ["DEC"], "/ALWER/DEC": ["011226", "021226", "031126"],
    "/DEEG": ["nov"], "/DEEG/nov": ["261126", "271126", "291126"],
    "/Empty": [],
}


class Tree:
    def scan(self, path):
        return [ftp.Entry(name, True) for name in TREE.get(ftp.clean_path(path) or "/", [])]


@pytest.fixture
def lister():
    from app.services import footage
    footage.clear_cache()
    return Lister(Tree(), ttl=0)


@pytest.mark.parametrize("district, when, folder, how", [
    ("Jaipur", date(2026, 12, 3), "/Jaipur/DEC/031226/S", "day"),
    ("Jaipur", date(2026, 12, 4), "/Jaipur/DEC/041226/S", "new_day"),
    ("DIDWANA-KUCHAMAN", date(2026, 12, 4), "/DIDWANA-KUCHAMAN/DEC_2026/04_DEC/S", "new_day"),
    ("BIKANER", date(2026, 12, 3), "/BIKANER/2026/DECEMBER/031226/S", "day"),
    ("Bhilwara", date(2026, 12, 4), "/Bhilwara/DEC/S", "month"),  # stories straight in the month
    ("ALWER", date(2026, 12, 3), "/ALWER/DEC/031226/S", "new_day"),  # 031126 is a typo: the right folder is made
    ("DEEG", date(2026, 12, 3), "/DEEG/dec/031226/S", "new_month"),  # no December yet: named like "nov"
    ("Empty", date(2026, 12, 3), "/Empty/DEC/031226/S", "new_month"),
    (None, date(2026, 12, 3), "/Vartamaan_DND/S", "fallback"),
])
def test_folder_for_the_day(lister, district, when, folder, how):
    p = place(lister, district, when, "S")
    assert (p.folder, p.how) == (folder, how)


def test_jaipur_rural_by_tehsil_else_vartamaan_dnd(lister):
    assert place(lister, "JAIPUR RULAR", date(2026, 12, 3), "S", slug_words="031226_CHOMU_ACCIDENT_AV_X").folder == \
        "/JAIPUR RULAR/December/CHOMU(JAIPUR)/S"
    assert place(lister, "JAIPUR RULAR", date(2026, 12, 3), "S", slug_words="031226_SANGANER_X").folder == "/Vartamaan_DND/S"


@pytest.mark.parametrize("example, was, want, out", [
    ("021226", date(2026, 12, 2), date(2026, 12, 3), "031226"),
    ("02_DEC", date(2026, 12, 2), date(2026, 12, 3), "03_DEC"),
    ("2-12-26", date(2026, 12, 2), date(2026, 12, 3), "3-12-26"),
    ("02122026", date(2026, 12, 2), date(2026, 12, 3), "03122026"),
    ("Novmbar", date(2026, 11, 1), date(2026, 12, 1), "December"),
    ("NOVEMBER _26", date(2026, 11, 1), date(2026, 12, 1), "DECEMBER _26"),
    ("DEC 26", date(2026, 12, 1), date(2027, 1, 1), "JAN 27"),
])
def test_like_keeps_each_districts_style(example, was, want, out):
    assert like(example, was, want) == out
