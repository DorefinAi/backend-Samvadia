"""Slug generation, hard cases (11 Dec 2026): the date at the IST midnight, junk and Hindi headlines, the format check,
and a round trip (build a slug, parse it back). No database. Gaps found on 11 Dec 2026 (SF type, Devanagari digits, a 40-letter word, full-width letters) are fixed and pinned here."""
import itertools
import re
from datetime import date, datetime, timedelta, timezone

import pytest

from app.services import slug as S
from app.services import slug_subject
from app.services.reporter_slug import parse

UTC = timezone.utc
JUNK = ["", None, "   ", "!!! ???", "a the of", "😀🔥", "\x00\x01", "\n\n\t", "ＦＵＬＬ", "1" * 500, "।।।", "x" * 400,
        "<script>alert(1)</script>", "../../etc/passwd", "a" * 5 + "​" + "b" * 5]


# ---------------------------------------------------------------- the date part
@pytest.mark.parametrize("utc, expected", [
    (datetime(2026, 12, 10, 18, 29, tzinfo=UTC), "101226"),   # 23:59 IST on the 10th
    (datetime(2026, 12, 10, 18, 30, tzinfo=UTC), "111226"),   # 00:00 IST on the 11th
    (datetime(2026, 12, 31, 18, 30, tzinfo=UTC), "010127"),   # year end rolls the year
    (datetime(2028, 2, 28, 18, 30, tzinfo=UTC), "290228"),    # leap day exists in 2028
    (datetime(2027, 2, 28, 18, 30, tzinfo=UTC), "010327"),    # but not in 2027
    (datetime(2026, 12, 11, 0, 0), "111226"),                 # a naive time is read as UTC
])
def test_date_part_is_the_india_date(utc, expected):
    assert S.date_part(utc) == expected


def test_a_slug_built_after_midnight_india_time_carries_the_new_day():
    at = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)  # 01:30 IST on the 11th
    assert S.build_slug(at, "jpr", "bus hadsa", "av", "ram").startswith("111226_")


# ---------------------------------------------------------------- the subject words
@pytest.mark.parametrize("text, expected", [
    ("Bus accident in Udaipur", ["BUS", "ACCIDENT", "UDAIPUR"]),
    ("a the of", []),
    ("GST council meeting today", ["GST", "COUNCIL", "MEETING"]),   # three words at most
    ("12345 678", ["12345", "678"]),
    ("मुख्यमंत्री-भजनलाल/जयपुर", ["MUKHYAMANTRI", "BHAJANLAL", "JAYPUR"]),  # hyphen and slash split words
    ("बस हादसा में 5 की मौत", ["BAS", "HADSA", "5"]),                # Hindi filler words are dropped
    ("tab\tnew\nline word", ["TAB", "NEW", "LINE"]),
])
def test_subject_words(text, expected):
    assert S.subject_words(text) == expected


@pytest.mark.parametrize("text", JUNK)
def test_subject_words_never_raises_and_is_always_safe(text):
    words = S.subject_words(text)
    assert len(words) <= 3
    assert all(re.fullmatch(r"[A-Z0-9]+", w) for w in words)
    assert len("_".join(words)) <= S.SUBJECT_MAX_CHARS


def test_the_subject_stops_before_it_passes_thirty_characters():
    words = S.subject_words("abcdefghij klmnopqrst uvwxyzabcd efg")
    assert words == ["ABCDEFGHIJ", "KLMNOPQRST"]  # a third word would make 32
    assert len("_".join(words)) <= S.SUBJECT_MAX_CHARS


# ---------------------------------------------------------------- build_slug refusals
AT = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)


@pytest.mark.parametrize("args, message", [
    (("JPR", "", "AV", "R"), "nothing usable"),
    (("JPR", "x", "XX", "R"), "Story type"),
    (("JPR", "x", "SPL", "R"), "Story type"),         # SPL is a reporter's type, not one of the house types
])
def test_build_slug_refuses(args, message):
    city, subject, kind, reporter = args
    with pytest.raises(S.SlugError, match=message):
        S.build_slug(AT, city, subject, kind, reporter)


def test_a_missing_city_or_reporter_code_is_left_out():  # owner, 22 Dec 2026: a slug, not an error
    assert S.build_slug(AT, None, "bus hadsa", "AV", "RAM") == "111226_BUS_HADSA_AV_RAM"
    assert S.build_slug(AT, "JAIPURX", "bus hadsa", "AV", "") == "111226_JAIPURX_BUS_HADSA_AV"


def test_codes_are_cleaned_not_refused():
    assert S.build_slug(AT, " jpr ", "bus hadsa", "  av ", "ram kumar") == "111226_JPR_BUS_HADSA_AV_RAMKUMAR"
    assert S.build_slug(AT, "jpr", "x", "AV", "ram_1").endswith("_AV_RAM1")


# ---------------------------------------------------------------- slug_error
@pytest.mark.parametrize("slug", [
    "141026_UDR_X_AV_R", "141026_UDR_X_AV_R_2", "141026_UDR_A_B_C_D_E_PKG_SUNITA", "141026_UDRAJ_X_SF_R",
    # reporters' own forms (owner, 22 Dec 2026)
    "141026_udr_x_av_r", "141026_UDR_X_AV", "14102_UDR_X_AV_R", "221226_Jpr_Bus_Hadsa_AVB_Younus", "BUS_HADSA", "Y" * 160,
])
def test_slug_error_accepts(slug):
    assert S.slug_error(slug) is None


@pytest.mark.parametrize("slug", [
    "141026_UDR_X_AV_R\n", "141026_UDR_X__AV_R", "141026_UDR_X Y_AV_R", "141026_UDR_X_AV_R/../x", 5, None, "",
    "141026_UDR_X_AV_R\x00", "..", "_X_", "AV", "nul", "COM1", "Y" * 161,
])
def test_slug_error_refuses(slug):
    assert S.slug_error(slug)


@pytest.mark.parametrize("slug, words", [
    ("141026_UDR_PARYATAN_SEASON_AV_SUNITA", "PARYATAN SEASON"), ("141026_UDR_AAG_PKG_RAM_2", "AAG"),
    ("BUS_HADSA", ""), ("221226_Jpr_Bus_AV_Younus", ""), (None, "")])
def test_house_words(slug, words):
    assert S.house_words(slug) == words


def test_slug_error_refuses_devanagari_digits():
    assert S.slug_error("१४१०२६_UDR_X_AV_R")


# ---------------------------------------------------------------- round trip: what the desk builds the parser reads
CITIES = ["JPR", "UDR", "JDH", "KTA", "AJM", "SIKR", "ABU"]
TYPES = [t for t in S.STORY_TYPES if t != "SF"]
REPORTERS = ["RAM", "SUNITA", "SHUBHAM", "PRIYA"]
SUBJECTS = ["bus hadsa", "fire in market", "बस हादसा", "मुख्यमंत्री भजनलाल दौरा", "GST council meeting", "आग"]
DAYS = [datetime(2026, 12, 1, 3, 0, tzinfo=UTC) + timedelta(days=9 * i, hours=7 * i) for i in range(4)]


@pytest.mark.parametrize("city, kind, reporter", list(itertools.product(CITIES, TYPES, REPORTERS)))
def test_a_built_slug_parses_back_to_the_same_parts(city, kind, reporter):
    for subject, at in zip(SUBJECTS, itertools.cycle(DAYS)):
        slug = S.build_slug(at, city, subject, kind, reporter)
        got = parse(slug, received=at.astimezone(S.IST).date())
        assert got is not None, slug
        assert (got.date, got.city_token, got.type, got.reporter_name) == (
            at.astimezone(S.IST).date(), city, kind, reporter), slug


def test_a_story_type_sf_slug_parses_back():
    got = parse(S.build_slug(AT, "JPR", "fire market", "SF", "RAM"), received=date(2026, 12, 11))
    assert got is not None and got.type == "SF" and got.reporter_name == "RAM"


def test_a_very_long_single_word_still_gives_a_subject():
    assert S.subject_words("x" * 40)


def test_full_width_letters_are_kept():
    assert S.subject_words("ＦＵＬＬ width") == ["FULL", "WIDTH"]


# ---------------------------------------------------------------- the parser on bad input
@pytest.mark.parametrize("text", JUNK + ["Re:", "Fwd: Fwd: Re:", "_" * 300, "111226", "111226_", "999999_JPR_X_AV_R"])
def test_parse_never_raises(text):
    parse(text, received=date(2026, 12, 11))


@pytest.mark.parametrize("text", ["111326_JPR_X_AV_R", "311126_JPR_X_AV_R", "290227_JPR_X_AV_R", "000026_JPR_X_AV_R"])
def test_an_impossible_date_gives_no_date_not_a_wrong_one(text):
    got = parse(text, received=date(2026, 12, 11))
    assert got is None or got.date is None


# ---------------------------------------------------------------- the subject picker
STORIES = [
    "जयपुर। प्रदेश में सड़क हादसे में पांच लोगों की मौत हो गई। पुलिस ने मामला दर्ज किया।",
    "Udaipur: A fire broke out in a cloth market on Monday night. Fire tenders reached the spot.",
    "सीएम भजनलाल शर्मा ने आज जयपुर में बैठक की। बैठक में कई फैसले हुए।",
    "GST council meeting held in Delhi. Rates on several items were cut.",
]


@pytest.mark.parametrize("text", STORIES + [j for j in JUNK if isinstance(j, str) or j is None])
def test_pick_is_always_buildable(text):
    got = slug_subject.pick(text)
    assert len(got.words) <= 3
    assert all(re.fullmatch(r"[A-Z0-9]+", w) for w in got.words)
    assert len(set(got.words)) == len(got.words)  # never the same word twice
    if got.words:
        assert S.slug_error(S.build_slug(AT, "JPR", " ".join(got.words), "AV", "RAM")) is None


@pytest.mark.parametrize("n", [1, 2, 3])
def test_pick_honours_max_words(n):
    assert len(slug_subject.pick(STORIES[1], max_words=n).words) <= n


def test_pick_leaves_out_the_district_and_the_reporter_name():
    got = slug_subject.pick(STORIES[1], skip=frozenset({"UDAIPUR", "RAM"})).words
    assert "UDAIPUR" not in got and "RAM" not in got


def test_pick_is_the_same_every_time():
    assert slug_subject.pick(STORIES[0]).words == slug_subject.pick(STORIES[0]).words


# ---------------------------------------------------------------- story type 121 (one to one)
def test_121_is_a_house_type_and_builds_and_parses_back():
    from app import models
    assert "121" in S.STORY_TYPES and S.STORY_TYPES + (S.NO_VISUALS,) == models.STORY_TYPES  # NONE: the desk only (26 Dec 2026)
    slug = S.build_slug(AT, "JPR", "tanker overturn", "121", "KAMALKANT")
    assert slug == "111226_JPR_TANKER_OVERTURN_121_KAMALKANT" and S.slug_error(slug) is None
    got = parse(slug, received=date(2026, 12, 11))
    assert got is not None and got.type == "121" and got.reporter_name == "KAMALKANT"


@pytest.mark.parametrize("text", ["ONE TO ONE", "OTO", "121"])
def test_one_to_one_spellings_read_as_121(text):
    got = parse(f"111226_JPR_RAIN_{text.replace(' ', '_')}_RAM", received=date(2026, 12, 11))
    assert got is not None and got.type == "121"


def test_121_inside_a_subject_does_not_hide_the_real_type():
    got = parse("111226_JPR_121_CASES_AV_RAM", received=date(2026, 12, 11))
    assert got is not None and got.type == "AV" and got.reporter_name == "RAM"
    assert S.slug_error("111226_JPR_121_CASES_AV_RAM") is None


@pytest.mark.parametrize("text", ["JPR_RAIN_121_RAM", "JPR_RAIN_OTO_RAM", "JPR_RAIN_ONE_TO_ONE_RAM"])
def test_undated_one_to_one_slugs_still_parse(text):
    got = parse(text, received=date(2026, 12, 11))
    assert got is not None and got.type == "121" and got.reporter_name == "RAM"


def test_121_alone_after_a_loose_date_is_not_a_slug():
    assert parse("3 May 121 villages", received=date(2026, 12, 11)) is None
