"""Owner, 26 Dec 2026: a slug Samvadia makes ends with the reporter's name, not with a code."""
from datetime import datetime, timezone

import pytest

from app.services.slug import build_slug, house_words, reporter_in_slug

OTHERS = [("Subhash Jain", "SUBHASH"), ("Dinesh Kasana", "DINESH"), ("Nagour News Bharat", "SANJAY"), (None, None)]


@pytest.mark.parametrize(("name", "code", "expected"), [
    ("Rituraj Sharma", "VO", "RITURAJ"),
    ("Subhash Trivedi Trivedi", "SUBHASH", "SUBHASH_TRIVEDI"),
    ("Dinesh Chouhan पत्रकार", "DINESH", "DINESH_CHOUHAN"),
    ("Dinesh Sharma News Views", "DINESH", "DINESH_SHARMA"),
    ("Sanjay Ojha", "SANJAYO", "SANJAY_OJHA"),  # an outlet's reporter signs SANJAY
    ("News Pratapgarh", "SANJAY", "SANJAY"),
    ("First India News Bhilwara", "ROHIT", "ROHIT"),
    ("Dr. Bhanwar S Charan", "BHANWAR", "BHANWAR"),
    ("Kavi Ramakant Sharma", "X1", "RAMAKANT"),
    ("Subhash Trivedi 9000000001", "SUBHASH", "SUBHASH_TRIVEDI"),  # never a phone number
    ("Md. Irfan", "IRFAN", "IRFAN"),
    ("Kavi", "KAVI", "KAVI"),
    ("Jaipur News", None, None),
    (None, "RAM", "RAM"),
    ("", None, None),
])
def test_the_name_at_the_end(name, code, expected):
    assert reporter_in_slug(name, code, OTHERS) == expected


def test_a_name_in_hindi_alone_is_written_in_english():
    plain = reporter_in_slug("सुनील शर्मा", "AAG", OTHERS)
    assert plain.isascii() and plain.startswith("SUN")
    assert reporter_in_slug("डॉ. सुनील शर्मा", "AAG", OTHERS) == plain
    assert reporter_in_slug("सुनील Kumar", "AAG", OTHERS) == plain  # the first name, not KUMAR


def test_the_model_is_asked_with_the_code_it_was_trained_on():
    from app.intake import SlugAsk
    ask = SlugAsk(text="", received_at=datetime(2026, 12, 26, tzinfo=timezone.utc), story_type="AV", city="PAL", slug_code="VO", signs="RITURAJ")
    assert ask.slug_code == "VO" and ask.slug("BUS HADSA").endswith("_AV_RITURAJ")


def test_a_full_name_in_the_slug_and_its_words_back():
    slug = build_slug(datetime(2026, 12, 26, tzinfo=timezone.utc), "PAL", "GHAYAL DURGHATNA", "AV", "SUBHASH_TRIVEDI")
    assert slug == "261226_PAL_GHAYAL_DURGHATNA_AV_SUBHASH_TRIVEDI" and house_words(slug) == "GHAYAL DURGHATNA"
    assert house_words("261226_PAL_GHAYAL_AV_SUNITA_2") == "GHAYAL" and house_words("CM_VISIT") == ""
