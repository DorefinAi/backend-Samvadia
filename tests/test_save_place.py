"""save_place: where an approved story's files go, named the way each district names its folders (live FTP survey,
3 Dec 2026). A fake read-only FTP tree stands in for the newsroom server."""
import sys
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
        path = ftp.clean_path(path) or "/"
        if path == "/":  # the server's top: every district folder in the tree
            return [ftp.Entry(k.strip("/"), True) for k in TREE if k.count("/") == 1]
        return [ftp.Entry(name, True) for name in TREE.get(path, [])]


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
    ("Bhilwara", date(2026, 12, 4), "/Bhilwara/DEC/041226_S", "month"),  # stories straight in the month
    ("ALWER", date(2026, 12, 3), "/ALWER/DEC/031226/S", "new_day"),  # 031126 is a typo: the right folder is made
    ("DEEG", date(2026, 12, 3), "/DEEG/dec/031226/S", "new_month"),  # no December yet: named like "nov"
    ("Empty", date(2026, 12, 3), "/Empty/DEC/031226/S", "new_month"),
    (None, date(2026, 12, 3), "/Vartamaan_DND/031226_S", "fallback"),
])
def test_folder_for_the_day(lister, district, when, folder, how):
    p = place(lister, district, when, "S")
    assert (p.folder, p.how) == (folder, how)


def test_jaipur_rural_by_tehsil_else_vartamaan_dnd(lister):
    assert place(lister, "JAIPUR RULAR", date(2026, 12, 3), "S", slug_words="031226_CHOMU_ACCIDENT_AV_X").folder == \
        "/JAIPUR RULAR/December/CHOMU(JAIPUR)/031226_S"
    assert place(lister, "JAIPUR RULAR", date(2026, 12, 3), "S", slug_words="031226_SANGANER_X").folder == "/Vartamaan_DND/031226_S"


# Folder names from the live FTP (found-footage paths, 28 Nov - 7 Dec 2026), the shapes the first survey missed
REAL = {
    "/Jhunjhunu": ["Jhunjhunu"], "/Jhunjhunu/Jhunjhunu": ["2026"],
    "/Jhunjhunu/Jhunjhunu/2026": ["DECEMBER_2026", "NOVEMBER_2026"],
    "/Jhunjhunu/Jhunjhunu/2026/DECEMBER_2026": ["011226", "021226", "051226"],
    "/BIKANER": ["2026"], "/BIKANER/2026": ["NOVEMBER", "DECEMBER"], "/BIKANER/2026/DECEMBER": ["031226", "071226"],
    "/DUNGARPUR": ["2026", "2027"], "/DUNGARPUR/2026": ["DEC 26"], "/DUNGARPUR/2026/DEC 26": ["051226"],
    "/DUNGARPUR/2027": [],
    "/Ajmer": ["2026"], "/Ajmer/2026": ["DEC"],
    "/Ajmer/2026/DEC": ["011226", "021226", "03 Dec", "041226", "061226", "07 Dec", "5-Dec"],
    "/JAIPUR RULAR": ["December", "NOVEMBER"], "/JAIPUR RULAR/December": ["CHOMU(JAIPUR)", "KALADERA (JAIPUR )"],
    "/JAIPUR RULAR/NOVEMBER": ["CHOMU(JAIPUR)"],
    "/Pratapgarh": ["Dec 26"], "/Pratapgarh/Dec 26": ["01", "02", "07"],
    "/Jhalawad": ["DECEMBER -2026"], "/Jhalawad/DECEMBER -2026": ["1-12-26", "7-12-26"],
    "/JALORE": ["2026"], "/JALORE/2026": ["Novmbar"], "/JALORE/2026/Novmbar": ["27-11-26", "28-11-26"],
}


@pytest.fixture
def real(monkeypatch):
    from app.services import footage
    footage.clear_cache()
    monkeypatch.setattr(sys.modules[__name__], "TREE", {**TREE, **REAL})
    return Lister(Tree(), ttl=0)


@pytest.mark.parametrize("district, when, folder, how", [
    # one level down, in a folder named like the district
    ("Jhunjhunu", date(2026, 12, 5), "/Jhunjhunu/Jhunjhunu/2026/DECEMBER_2026/051226/S", "day"),
    ("Jhunjhunu", date(2026, 12, 8), "/Jhunjhunu/Jhunjhunu/2026/DECEMBER_2026/081226/S", "new_day"),
    # a new year: the month goes in that year's folder, made like the old one, or the one already there
    ("BIKANER", date(2027, 1, 2), "/BIKANER/2027/JANUARY/020127/S", "new_month"),
    ("Jhunjhunu", date(2027, 1, 2), "/Jhunjhunu/Jhunjhunu/2027/JANUARY_2027/020127/S", "new_month"),
    ("DUNGARPUR", date(2027, 1, 2), "/DUNGARPUR/2027/JAN 27/020127/S", "new_month"),
    # a new day in the style most of the month's days have, not the newest one's (07 Dec)
    ("Ajmer", date(2026, 12, 8), "/Ajmer/2026/DEC/081226/S", "new_day"),
    ("Ajmer", date(2026, 12, 3), "/Ajmer/2026/DEC/03 Dec/S", "day"),
    ("Pratapgarh", date(2026, 12, 8), "/Pratapgarh/Dec 26/08/S", "new_day"),
    ("Jhalawad", date(2026, 12, 8), "/Jhalawad/DECEMBER -2026/8-12-26/S", "new_day"),
    ("JALORE", date(2026, 12, 1), "/JALORE/2026/December/01-12-26/S", "new_month"),
])
def test_real_folder_shapes(real, district, when, folder, how):
    p = place(real, district, when, "S")
    assert (p.folder, p.how) == (folder, how)


def test_a_district_folder_not_on_the_ftp_is_never_made(real):
    p = place(real, "Jaipr", date(2026, 12, 3), "S")  # a typo in the district's folder name
    assert (p.folder, p.how) == ("/Vartamaan_DND/031226_S", "fallback")


class WindowsTree(Tree):
    """The newsroom's Windows FTP: a folder answers to any letter case."""

    def scan(self, path):
        path = ftp.clean_path(path) or "/"
        if path == "/":
            return super().scan(path)
        found = {k.lower(): v for k, v in TREE.items()}.get(path.lower(), [])
        return [ftp.Entry(name, True) for name in found]


def test_the_district_folder_is_found_in_any_letter_case(monkeypatch, caplog):
    from app.services import footage
    footage.clear_cache()
    monkeypatch.setattr(sys.modules[__name__], "TREE", {**TREE, "/Jhalawad": ["DEC"], "/Jhalawad/DEC": ["031226"]})
    with caplog.at_level("WARNING", logger="save_place"):
        p = place(Lister(WindowsTree(), ttl=0), "JHALAWAD", date(2026, 12, 3), "S")
    # the table's spelling is kept (the upload's write root uses it too); the Windows server takes either
    assert (p.folder, p.how) == ("/JHALAWAD/DEC/031226/S", "day")
    assert not caplog.records


def test_a_missing_district_folder_is_logged(real, caplog):
    with caplog.at_level("WARNING", logger="save_place"):
        assert place(real, "Jaipr", date(2026, 12, 3), "031226_JPR_X").how == "fallback"
    assert any("'Jaipr'" in r.getMessage() and "031226_JPR_X" in r.getMessage() for r in caplog.records)


def test_day_folders_with_other_folders_are_not_a_tehsil_district(real, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "TREE", {**TREE, "/KOTA": ["DECEMBER"],
                                                         "/KOTA/DECEMBER": ["031226", "VIDEO"]})
    p = place(Lister(Tree(), ttl=0), "KOTA", date(2027, 1, 2), "S", slug_words="020127_KOTA_VIDEO_X")
    assert (p.folder, p.how) == ("/KOTA/JANUARY/020127/S", "new_month")


def test_jaipur_rural_new_month_stays_by_tehsil(real):
    assert place(real, "JAIPUR RULAR", date(2027, 1, 2), "S", slug_words="020127_CHOMU_X").folder == \
        "/JAIPUR RULAR/January/CHOMU(JAIPUR)/020127_S"
    assert place(real, "JAIPUR RULAR", date(2027, 1, 2), "S", slug_words="020127_SANGANER_X").folder == \
        "/Vartamaan_DND/020127_S"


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


@pytest.mark.parametrize("sub, folder, how", [
    ("udaipurwati", "/Jhunjhunu/udaipurwati/DEC/241226/S", "day"),
    ("NAWALAGARH", "/Jhunjhunu/NAWALAGARH/2026/241226_S", "place"),  # stories straight in the year
    ("chirawa", "/Jhunjhunu/CHIRAWA/241226_S", "place"),  # stories straight in the place; the drive's own spelling
    ("PILANI", "/Jhunjhunu/PILANI/241226_S", "place"),  # still empty
    ("GONE", "/Vartamaan_DND/241226_S", "fallback"),
    (None, "/Jhunjhunu/Jhunjhunu/2026/DECEMBER_2026/241226/S", "day"),
])
def test_a_place_with_its_own_folder_in_the_district(lister, monkeypatch, sub, folder, how):
    for path, names in {
        "/Jhunjhunu": ["CHIRAWA", "Jhunjhunu", "NAWALAGARH", "PILANI", "udaipurwati"],
        "/Jhunjhunu/CHIRAWA": ["231226_jjn_crw_nirikshan_avb", "171226_jjn_crw_blast_avb"],
        "/Jhunjhunu/NAWALAGARH": ["2026"], "/Jhunjhunu/NAWALAGARH/2026": ["231226_Jhunjhunu_Murder_avb_hukum_singh"],
        "/Jhunjhunu/udaipurwati": ["DEC", "051226"], "/Jhunjhunu/udaipurwati/DEC": ["241226"],
        "/Jhunjhunu/Jhunjhunu": ["2026"], "/Jhunjhunu/Jhunjhunu/2026": ["DECEMBER_2026"],
        "/Jhunjhunu/Jhunjhunu/2026/DECEMBER_2026": ["211226", "241226"],
    }.items():
        monkeypatch.setitem(TREE, path, names)
    p = place(lister, "Jhunjhunu", date(2026, 12, 24), "S", sub=sub)
    assert (p.folder, p.how) == (folder, how)


def test_a_picked_tehsil_comes_before_the_slug(lister):  # owner, 26 Dec 2026
    p = place(lister, "JAIPUR RULAR", date(2026, 12, 3), "S", slug_words="031226_CHOMU_X", sub="jobner (jaipur)")
    assert (p.folder, p.how) == ("/JAIPUR RULAR/December/JOBNER (JAIPUR)/031226_S", "tehsil")
    p = place(lister, "JAIPUR RULAR", date(2026, 12, 3), "S", slug_words="031226_SANGANER_X", sub="jamwaramgarh")
    assert p.folder == "/JAIPUR RULAR/December/jamwaramgarh/031226_S"


def test_a_picked_tehsil_that_is_not_there_is_never_made(lister):
    p = place(lister, "JAIPUR RULAR", date(2026, 12, 3), "S", slug_words="031226_CHOMU_X", sub="SANGANER")
    assert p.how == "fallback"


def test_tehsils_of_a_district(lister):
    from app.services.save_place import tehsil_name, tehsils
    assert tehsils(lister, "JAIPUR RULAR", date(2026, 12, 3)) == ["CHOMU(JAIPUR)", "JOBNER (JAIPUR)", "jamwaramgarh"]
    assert tehsils(lister, "Jaipur", date(2026, 12, 3)) is None
    assert [tehsil_name(t) for t in ("CHOMU(JAIPUR)", "KALADERA (JAIPUR )", "shahpura jaipur")] == ["Chomu", "Kaladera", "Shahpura Jaipur"]
