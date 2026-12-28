"""Owner, 28 Dec 2026: a story can have several visual types, joined in the slug in the order they were picked."""
from datetime import datetime, timezone

import pytest

from app.services.reporter_slug import _parse_one
from app.services.slug import SLUG_RE, SlugError, build_slug, house_words, story_types

AT = datetime(2026, 12, 28, 6, tzinfo=timezone.utc)


@pytest.mark.parametrize(("value", "kept"), [
    ("AV", "AV"), ("av_avb", "AV_AVB"), ("PKG_GFX", "PKG_GFX"), ("VOXPOP", "VOXPOP"), ("NONE", "NONE"),
    ("AV_AV", None), ("AV_NONE", None), ("AV_XYZ", None), ("AV_", None), ("", None), (None, None),
    ("AV_AVB_PKG_VO", "AV_AVB_PKG_VO"), ("AV_AVB_PKG_VO_GFX", None),
])
def test_what_a_story_type_may_be(value, kept):
    assert story_types(value) == kept


def test_several_types_in_the_slug_and_its_words_back():
    slug = build_slug(AT, "JPR", "BUS HADSA", "AV_AVB", "RITURAJ")
    assert slug == "281226_JPR_BUS_HADSA_AV_AVB_RITURAJ" and SLUG_RE.fullmatch(slug)
    assert house_words(slug, "AV_AVB") == "BUS HADSA"
    assert build_slug(AT, "JPR", house_words(slug, "AV_AVB"), "PKG", "RITURAJ") == "281226_JPR_BUS_HADSA_PKG_RITURAJ"
    # A subject word that is also a type stays when the story had one type
    assert house_words("281226_JPR_PM_LIVE_AV_RAM", "AV") == "PM LIVE"
    with pytest.raises(SlugError):
        build_slug(AT, "JPR", "BUS HADSA", "AV_XX", "RITURAJ")


@pytest.mark.parametrize(("line", "kind", "types", "name"), [
    ("281226_JPR_BUS_HADSA_AV_AVB_RAM", "AV", "AV_AVB", "RAM"),
    ("281226_JPR_BUS_HADSA_VO_PKG_RAM", "PKG", "VO_PKG", "RAM"),
    ("281226_JPR_BUS_HADSA_PKG_GFX_VIKAS", "PKG", "PKG_GFX", "VIKAS"),
    ("281226_JPR_BUS_HADSA_AV_RAM", "AV", "AV", "RAM"),
    ("281226_JPR_PM_LIVE_AV_RAM", "AV", "AV", "RAM"),
    ("281226_JPR_BUS_HADSA_AV_BYTE_RAM", "AV", "AV", "RAM"),
    ("281226_JPR_BUS_HADSA_VO_RAM", "VO", "VO", "RAM"),
    ("281226_JPR_BUS_HADSA_AV_VO", "AV", "AV", "VO"),  # a reporter signs VO
    ("281226_JPR_BUS_SPECIAL_CHECKING_RAM", "SPL", None, "CHECKING RAM"),  # a word, as before: no type for the desk
    ("281226_JPR_BUS_HADSA_SPL_RAM", "SPL", "SPL", "RAM"),
])
def test_the_types_a_reporter_wrote(line, kind, types, name):
    got = _parse_one(line, "subject", None, frozenset({"jpr"}), frozenset())
    assert (got.type, got.types, got.reporter_name) == (kind, types, name)
