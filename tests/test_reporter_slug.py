"""reporter_slug.parse on the slug styles reporters really type, including the ones it used to miss."""
import random
from datetime import date

import pytest

from app.services.districts import SEED_ALIASES, SEED_HINDI
from app.services.reporter_slug import _parse_one, _path_tail, parse, parse_message

RECEIVED = date(2026, 11, 26)


def read(subject, body=None):
    p = parse(subject, body, received=RECEIVED)
    return None if p is None else (p.reporter_slug, p.date, p.city_token, p.type, p.reporter_name)


@pytest.mark.parametrize("subject, expected", [
    # the styles it always read
    ("161026_AJM_HADSA_AV_SHUBHAM", ("161026_AJM_HADSA_AV_SHUBHAM", date(2026, 10, 16), "AJM", "AV", "SHUBHAM")),
    ("26.10.2026_khad vibhag news _av_pankaj", ("26.10.2026_khad vibhag news _av_pankaj", date(2026, 10, 26), None, "AV", "PANKAJ")),
    ("Re: 241126_JSL_RAILWAY_AV_SURYAVEER", ("241126_JSL_RAILWAY_AV_SURYAVEER", date(2026, 11, 24), "JSL", "AV", "SURYAVEER")),
    # a SLUG: label in front
    ("SLUG:241126_JSL_RAILWAY_DRM_VISIT_AV_SURYAVEER",
     ("241126_JSL_RAILWAY_DRM_VISIT_AV_SURYAVEER", date(2026, 11, 24), "JSL", "AV", "SURYAVEER")),
    ("SLUG: 261126_JSL_UPJILAPARMUKH_HARISH DHANDEV_WOXPOP_SURYAVEER",
     ("261126_JSL_UPJILAPARMUKH_HARISH DHANDEV_WOXPOP_SURYAVEER", date(2026, 11, 26), "JSL", "VOXPOP", "SURYAVEER")),
    ("slug - 251126_JSL_NIRVIRODH_AVBBBB_SURYAVEER",
     ("251126_JSL_NIRVIRODH_AVBBBB_SURYAVEER", date(2026, 11, 25), "JSL", "AVB", "SURYAVEER")),
    # Hindi words before the slug
    ("फीड भेज दी हैं 251126_ jhalawar_namakn _ avb _arif",
     ("251126_ jhalawar_namakn _ avb _arif", date(2026, 11, 25), "jhalawar", "AVB", "ARIF")),
    # a space before the dot of a dotted date
    ("25 .11.2026_mot prdarson news_av_pankaj",
     ("25 .11.2026_mot prdarson news_av_pankaj", date(2026, 11, 25), None, "AV", "PANKAJ")),
    # a district code glued to the place
    ("KTR_241126_JPR27GONER_Ab_POLICE_RAVIKANT",
     ("KTR_241126_JPR27GONER_Ab_POLICE_RAVIKANT", date(2026, 11, 24), "JPR27", None, None)),
])
def test_reads(subject, expected):
    assert read(subject) == expected


@pytest.mark.parametrize("subject, expected", [
    ("Nov_2026/25_Nov/251126ngr 11मूंडवा सड़क हादसा",
     ("251126ngr 11मूंडवा सड़क हादसा", date(2026, 11, 25), "ngr", None, None)),
    # an underscore path is also an undated slug as a whole: the last part must still win
    ("Nov_2026/25_Nov/251126_JSL_HADSA_AV_SURYAVEER",
     ("251126_JSL_HADSA_AV_SURYAVEER", date(2026, 11, 25), "JSL", "AV", "SURYAVEER")),
    ("Nov/241126_JSL_RAIL_AV_RAM/", ("241126_JSL_RAIL_AV_RAM", date(2026, 11, 24), "JSL", "AV", "RAM")),
])
def test_folder_path_as_subject_reads_its_last_part(subject, expected):
    assert read(subject) == expected


@pytest.mark.parametrize("subject, expected", [
    ("फीड भेज दी हैं २५११२६_ jhalawar_namakn _ avb _arif",
     ("२५११२६_ jhalawar_namakn _ avb _arif", date(2026, 11, 25), "jhalawar", "AVB", "ARIF")),
    ("२५ .११.२०२६_mot prdarson news_av_pankaj",
     ("२५ .११.२०२६_mot prdarson news_av_pankaj", date(2026, 11, 25), None, "AV", "PANKAJ")),
])
def test_devanagari_digits(subject, expected):
    assert read(subject) == expected


def test_hindi_words_stay_before_a_loose_date():
    # a DDMM date is not enough to drop the Hindi words in front of it
    p = parse("खबर 2610_JPR_x_AV_RAM", received=RECEIVED)
    assert p is None or p.reporter_slug.startswith("खबर")


def test_glued_code_loses_to_a_known_city_before_it():
    assert read("241126_JPR_JDH12BALOTRA_AV_YASH")[2] == "JPR"


def test_slug_in_the_body_when_the_subject_is_not_one():
    assert read("JPR 27 गोनेर", "KTR_241126_JPR27GONER_Ab_POLICE_RAVIKANT")[2] == "JPR27"


@pytest.mark.parametrize("text", [
    "BREAKING 01 JAISALMER",
    "झालावाड़ ब्रेकिंग",
    "फीड भेज दी हैं",  # Hindi alone
    "खबर 2026 चुनाव",  # Hindi before digits that are no full date
    "3 May rally in Jaipur",
    "12/10/2026 को जयपुर में बैठक",
    "slug:",
    "a/b/c",
    "Subject: CM Coverage..",
    # Hindi press notes and headlines with a date and some Latin words
    "प्रेस नोट 25.11.2026 SP Jaipur की बैठक",
    "दिनांक 251126 को CM Gehlot की सभा",
    "ब्रेकिंग न्यूज़ 251126 Jaipur",
    # spaced numbers in a headline are no dotted date
    "3. 12. 26 lakh voters added",
    "Rs 1. 5. 26 crore scam AV",
    "2 . 5 . 2026 meeting held",
    # a headline with a slash
    "24x7/2611 AV jaipur",
])
def test_not_a_slug(text):
    assert parse(text, received=RECEIVED) is None


def test_glued_code_needs_a_known_strong_code():
    # DID is a weak alias, XYZ is no district: neither is taken from a glued word
    assert read("241126_DID12GAON_AV_RAMESH")[2] is None
    assert read("241126_XYZ12GAON_AV_RAMESH")[2] is None


def test_never_raises():
    # _parse_one, not parse: parse swallows errors, which would hide a bug here
    rng = random.Random(7)
    alphabet = "SLUGslug:/_-. 0123456789२६११AVBJSLफीडभेज,"
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 60)))
        _parse_one(text, "subject", RECEIVED, SEED_ALIASES, SEED_HINDI)
        _path_tail(text)


# --- a slug below the first line of an email (owner, 25 Dec 2026)

DAY = date(2026, 12, 25)


def below(text, subject="बिग न्यूज़ शाहबाद बारां", received=DAY):
    found = parse_message(subject, text, received=received)
    return found and (found.reporter_slug, found.city_token, found.type)


@pytest.mark.parametrize(("line", "slug", "city", "kind"), [
    ("2512BRN03_CHORI KI GHATNA TALI_AV_संजय", "2512BRN03_CHORI KI GHATNA TALI_AV_संजय", "BRN03", "AV"),
    ("SALANG = PALI/ DEC/251226/251226PAL4_BEAR_AV_AV_RAMJAN", "251226PAL4_BEAR_AV_AV_RAMJAN", "PAL4", "AV"),
    ("2412_SGNR KOHERA CHHAYA _AVB_SUNIL", "2412_SGNR KOHERA CHHAYA _AVB_SUNIL", "SGNR", "AVB"),
    ("251226_BRN_MELA KI TAYARI_wallk thru", "251226_BRN_MELA KI TAYARI_wallk thru", "BRN", None),
])
def test_a_slug_below_the_first_line_is_read(line, slug, city, kind):
    text = f"आम बाजार में हथियारबंद बदमाशों का धावा\n\nव्यापारी दहशत में हैं।\n{line}\n\nसंजय ओझा\n9999999999"
    assert below(text) == (slug, city, kind)


@pytest.mark.parametrize("line", [
    "25/12/2026 को जयपुर में बैठक",
    "25.12.2026_CM Coverage",  # a file name, no district and no type
    "9999999999 - AV",
    "1000_PEOPLE_AV_CAME",  # digits that are no date
    "2512 AV reports came in from Baran today",  # words, no separators
    "241026_BRN_PURANI KHABAR_AV_SANJAY",  # two months old: an earlier mail quoted below
    "https://x.com/a/status/2512_BRN_X_AV_Y?x=251226_BRN_A_AV_B",
])
def test_a_line_that_may_be_something_else_is_not(line):
    assert below(f"खबर की पहली लाइन\n{line}") is None


def test_the_first_slug_from_the_top_is_taken():
    """Owner, 26 Dec 2026: the subject first, then the text from the top; the search stops at the first slug."""
    a, b = "251226_BRN_CHORI_AV_SANJAY", "251226_BRN_MELA_AV_SANJAY"
    assert below(f"खबर\n{a}\n{b}")[0] == a
    assert below(f"{b}\nखबर\n{a}")[0] == b
    assert below(f"खबर\n{a}", subject=b)[0] == b
    assert below(f"खबर\n{a}", subject=f"Fwd: खबर भेजी {b}")[0] == b  # inside the subject too
    assert below(f"खबर\nस्लग {a} और {b}")[0].startswith(a)  # it ends where the next one starts
    assert below("") is None and below(None) is None


def test_parse_message_never_raises():
    rng = random.Random(11)
    alphabet = "SLUGslug:/_-. 0123456789२६११²AVBJSLफीडभेज,\n"
    for _ in range(2000):
        parse_message(None, "x\n" + "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 90))), received=DAY)


# --- anywhere in the text, and a date written straight before "_" (owner, 26 Dec 2026)

@pytest.mark.parametrize(("text", "slug"), [
    ("खबर\nस्लग भेजा है 251226_BRN_MELA KI TAYARI_AV_SANJAY", "251226_BRN_MELA KI TAYARI_AV_SANJAY"),
    ("खबर\nslug is 2512_kishanganj mandi bhav_sanjay ojha", "2512_kishanganj mandi bhav_sanjay ojha"),
    ("खबर\nफोल्डर: 251226_tonk me sardi ka kahar_ramesh", "251226_tonk me sardi ka kahar_ramesh"),
    ("251226_hadsa_do ghayal_pratap\nबाकी खबर", "251226_hadsa_do ghayal_pratap"),
])
def test_a_slug_anywhere_with_date_underscore_is_read(text, slug):
    assert below(text)[0] == slug


@pytest.mark.parametrize("text", [
    "खबर\nआज 2512_ लोगों ने भाग लिया",  # too few parts
    "खबर\nबैठक 25.12.2026_CM Coverage",
    "खबर\nदेखें https://x.com/a/2512_BRN_X_AV_Y?x=1",
    "खबर\n241026_BRN_PURANI KHABAR_AV_SANJAY",  # two months old
    "खबर\nफोन 9000000000_ पर करें",  # a phone number
    "खबर\n271026_1400UTC",  # found in real mail: a time
    "खबर\n261026_DAY PLAN",
    "खबर\n271026_1400UTC based on 1930IST observations in association with VSCS",  # a weather bulletin
    'खबर\nYour file "051226_raw file_visual.mpg" expires in 2 days',  # a file-transfer mail
])
def test_text_that_is_no_sure_slug_gives_nothing(text):
    assert below(text) is None
