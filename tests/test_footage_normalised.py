"""The normalised footage step (footage.canon / step 3 of find) and the slug-parser fixes behind it.

Every case is a real miss from the newsroom FTP in the week of 24 Nov 2026: the footage was on the FTP but the
exact, prefix and fuzzy steps did not find it.
"""
from datetime import date, datetime, timezone

import pytest

from app.services import footage
from app.services.districts import District, SEED_ALIASES
from app.services.ftp import Entry
from app.services.reporter_slug import parse

RECEIVED = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)


class FakeRemote:
    """A directory tree as {path: [names]}; a name ending in / is a folder."""

    def __init__(self, tree: dict[str, list[str]]):
        self.tree = tree

    def scan(self, path: str) -> list[Entry]:
        return [Entry(n.rstrip("/"), n.endswith("/")) for n in self.tree.get(path, [])]


@pytest.fixture(autouse=True)
def _fresh_cache():
    footage.clear_cache()
    yield
    footage.clear_cache()


def _find(tree, folder, slug, received=RECEIVED, rivals=()):
    district = District("T", "Test", "", (), folder, {})
    p = parse(slug, None, received=received.date())
    return footage.find(footage.Lister(FakeRemote(tree), ttl=0), district, p.slug_key, received=received,
                        parsed=p.stored(), subject=p.subject, slug=slug, rivals=rivals)


def _norm(tree, slug, rivals=(), day="251126"):
    """Only the normalised step (the exact/prefix steps before it are tested elsewhere)."""
    return footage._normalised(footage.Lister(FakeRemote(tree), ttl=0), [(f"/T/NOV/{day}", "day")], slug,
                               RECEIVED.date(), rivals)


def _day_tree(*names, day="251126"):
    return {"/T": ["NOV/"], "/T/NOV": [f"{day}/"], f"/T/NOV/{day}": [n + "/" for n in names]}


@pytest.mark.parametrize("slug, folder_name", ids=["visual-label", "script-avvb", "av-to-avb", "dnp-8-digit-date"],
                         argvalues=[
    # a label before the date
    ("Visual_241126_Makrana_Ngr11_gurunanak_Jaynti_Harish_Sharma", "241126_Makrana_Ngr11_gurunanak_Jaynti_Harish_Sharma"),
    # SCRIPT between the type and the name, and the type spelled differently
    ("241126_TONK_KARY_SHURU_AVB_SCRIPT_WAJAHAT", "241126_TONK_KARY_SHURU_AVVB_WAJAHAT"),
    # AV in the mail, AVB on the folder; DDMM date
    ("2411_JDP_POLICE_CONSTABLE_PRAMOTION_AV_RAJIV", "2411_JDP_POLICE_CONSTABLE_PRAMOTION_AVB_RAJIV"),
    # 8-digit date and DNP_1 in the mail, 6-digit and DNP1 on the folder, plus a name the mail left out
    ("24112026_DNP_1_AAG_KO_KIYA_KABU_AV", "241126_DNP1_AAG KO KIYA KABU_AV_SHUBHASH"),
])
def test_finds_the_folder_written_differently(slug, folder_name):
    tree = {"/D": ["NOV/"], "/D/NOV": ["241126/"], "/D/NOV/241126": [folder_name + "/", "241126_OTHER_STORY_AV_X/"]}
    m = _find(tree, "D", slug)
    assert m is not None
    assert m.path == f"/D/NOV/241126/{folder_name}"
    assert m.how == "normalised"


def test_folder_dated_a_day_after_the_slug():
    name = "251126-bakani- sarpanch sangh block adhyksh ke chunav huye sampann-av-jhl8-girraj-bakani-jhalawar"
    tree = {"/J": ["November 2026/"], "/J/November 2026": ["24-11-26/", "25-11-26/"],
            "/J/November 2026/24-11-26": [], "/J/November 2026/25-11-26": [name + "/"]}
    slug = ("241126_bakani_sarpanch_sangh_block_adhyksh_ke_chunav_huye_sampann_av_jhl8_girraj_bakani_jhalawar")
    m = _find(tree, "J", slug)
    assert m is not None
    assert m.path.endswith(name)


def test_same_type_spelling_wins_over_any_av():
    # Tonk has HANGAMA_AVVVBBB and HANGAMA_AV, two stories: the AVB slug must take the AVB folder
    tree = {"/T": ["NOV/"], "/T/NOV": ["251126/"],
            "/T/NOV/251126": ["251126_TONK_HANGAMA_AVVVBBB_WAJAHAT/", "251126_TONK_HANGAMA_AV_WAJAHAT/"]}
    m = _find(tree, "T", "251126_TONK_HANGAMA_AVVVBBB_SCRIPT_WAJAHAT")
    assert m is not None
    assert m.path == "/T/NOV/251126/251126_TONK_HANGAMA_AVVVBBB_WAJAHAT"


def test_two_equal_candidates_are_left_to_the_desk():
    tree = {"/T": ["NOV/"], "/T/NOV": ["251126/"],
            "/T/NOV/251126": ["251126_JDP_MELA_AVB_RAJIV/", "251126_JDP_MELA_AVVB_RAJIV/"]}
    # MELA_AV_RAJIV fits both AVB folders loosely and neither strictly: nobody guesses
    assert _find(tree, "T", "251126_JDP_MELA_AV_RAJIV") is None


@pytest.mark.parametrize("folder_day, matches", [("241126", True), ("251126", True), ("261126", False),
                                                 ("231126", False), ("201126", False)])
def test_date_window_is_the_day_or_the_day_after(folder_day, matches):
    tree = _day_tree(f"{folder_day}_TONK_KARY_SHURU_AVB_WAJAHAT", day=folder_day)
    m = _find(tree, "T", "241126_TONK_KARY_SHURU_AVB_SCRIPT_WAJAHAT")
    assert (m is not None) is matches


def test_same_day_wins_over_the_day_after():
    tree = {"/T": ["NOV/"], "/T/NOV": ["241126/", "251126/"],
            "/T/NOV/241126": ["241126_JPR_MANDI_BHAV_AV_RAJIV/"], "/T/NOV/251126": ["251126_JPR_MANDI_BHAV_AV_RAJIV/"]}
    m = _find(tree, "T", "241126_JPR_MANDI_BHAV_SCRIPT_AV_RAJIV")
    assert m is not None
    assert m.path == "/T/NOV/241126/241126_JPR_MANDI_BHAV_AV_RAJIV"


def test_av_never_takes_avb_by_prefix():
    # "tonkhangamaav" starts "tonkhangamaavbwajahat": the type must be the same for the strict levels
    assert _norm(_day_tree("251126_TONK_HANGAMA_AVB_WAJAHAT"), "251126_TONK_HANGAMA_AV_SCRIPT") is None
    assert _norm(_day_tree("251126_TONK_HANGAMA_AV"), "251126_TONK_HANGAMA_AVB_SCRIPT_WAJAHAT") is None


def test_av_takes_avb_folder_only_when_no_other_story_owns_it():
    tree = _day_tree("251126_TONK_HANGAMA_AVB_WAJAHAT")
    slug = "251126_TONK_HANGAMA_AV_SCRIPT_WAJAHAT"
    m = _find(tree, "T", slug)
    assert m is not None  # a misspelt type, as in Rajiv's AV/AVB
    # ...but the district also has the AVB story: that folder is the other story's
    assert _find(tree, "T", slug, rivals=["251126_TONK_HANGAMA_AVVB_SCRIPT_WAJAHAT", slug]) is None


def test_next_days_story_is_not_taken_when_it_has_its_own_mail():
    tree = _day_tree("251126_JPR_MANDI_BHAV_AV_RAJIV")
    slug = "241126_JPR_MANDI_BHAV_AV_RAJIV_"
    # the day after is fine for an upload made next morning, unless that day's own mail fits the folder
    assert _find(tree, "T", slug) is not None
    assert _find(tree, "T", slug, rivals=["251126_JPR_MANDI_BHAV_AV_RAJIV"]) is None


def test_files_and_short_keys_are_ignored():
    tree = {"/T": ["NOV/"], "/T/NOV": ["251126/"], "/T/NOV/251126": ["251126_TONK_KARY_SHURU_AVVB_WAJAHAT.mp4"]}
    assert _norm(tree, "251126_TONK_KARY_SHURU_AVB_SCRIPT_WAJAHAT") is None
    assert _norm(_day_tree("251126_TONK_AVB"), "251126_TONK_AVVB") is None  # key under MIN_PREFIX


def test_canon_keys():
    day = date(2026, 11, 25)
    assert footage.canon("Visual_241126_Makrana_Ngr11_Accident_Harish_Sharma", day) == (
        date(2026, 11, 24), "makranangr11accidentharishsharma", "makranangr11accidentharishsharma", None)
    c = footage.canon("251126_TONK_HANGAMA_AVVVBBB_SCRIPT_WAJAHAT", day)
    assert c is not None
    assert (c.day, c.strict, c.loose, c.kind) == (date(2026, 11, 25), "tonkhangamaavbwajahat", "tonkhangamaavwajahat",
                                                  "AVB")
    c = footage.canon("JPR3_25112026_GAM_SANGANER", day)
    assert c is not None
    assert c.strict == "jpr3gamsanganer"
    assert footage.canon("no date here at all", day) is None
    only_labels = footage.canon("Visual_KTR_MUST_241126", day)
    assert only_labels is None or len(only_labels.strict) < footage.MIN_PREFIX


@pytest.mark.parametrize("slug, keeps", [("241126_MARCH_NIKALA_AV_RAJIV", "march"), ("24_nov_namankan_av_x", None)])
def test_month_word_goes_only_next_to_a_day_number(slug, keeps):
    c = footage.canon(slug, date(2026, 11, 25))
    assert c is not None
    if keeps:
        assert c.strict.startswith(keeps)
    else:
        assert not c.strict.startswith("nov")


def test_script_is_not_part_of_the_name():
    p = parse("251126_TONK_HANGAMA_AVVVBBB_SCRIPT_WAJAHAT", received=date(2026, 11, 25))
    assert p.reporter_name == "WAJAHAT"
    assert p.type == "AVB"


def test_ktr_is_not_in_the_seed():
    assert "KTR" not in SEED_ALIASES


@pytest.mark.parametrize("aliases", [SEED_ALIASES, SEED_ALIASES | {"KTR"}], ids=["seed", "db-still-has-ktr"])
@pytest.mark.parametrize("slug, city", [
    ("KTR_241126_JPR27GONER_Ab_POLICE_RAVIKANT", "JPR27"),  # the glued code, never KTR
    ("KTR_BRN_10112026_JAIN DWAJ CHADAYA_AV_HANSH", "BRN"),
    ("241126_KTR_JPR_GONER_POLICE_AV_RAVIKANT", "JPR"),
])
def test_ktr_label_is_never_kota(aliases, slug, city):
    p = parse(slug, received=date(2026, 11, 25), aliases=aliases)
    assert p.city_token == city
