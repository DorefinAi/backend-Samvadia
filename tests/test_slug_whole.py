"""The slug is the FTP folder name, whole (owner, 8 Dec 2026): the folder-safe form of a reporter's slug is never cut
to a length, and a slug too long for items.slug is refused, never shortened. No database."""
from datetime import datetime, timezone

from app.services.reporter_slug import folder_safe, folder_slug
from app.services.slug import SLUG_MAX, build_slug, slug_error


def test_a_long_reporter_slug_is_kept_whole():
    typed = "081226_JPR_" + "_".join(["MAHAPAURUSH"] * 14) + "_AV_RAM"  # 185 characters
    assert len(typed) > SLUG_MAX
    assert folder_safe(typed) == typed  # not cut at 160 (items.slug since 0021)
    assert folder_slug(typed) == typed


def test_the_folder_safe_form_only_swaps_unsafe_characters():
    assert folder_slug("081226 jpr  bus-hadsa AV Ram") == "081226_jpr_bus_hadsa_AV_Ram"  # letter case kept
    # a Hindi description typed after the slug is not part of it
    assert folder_slug("081226_JPR_BUS_HADSA_AV_RAM बस हादसा") == "081226_JPR_BUS_HADSA_AV_RAM"


def test_slug_error_refuses_a_slug_longer_than_the_column():
    ok = "081226_JPR_" + "A" * (SLUG_MAX - len("081226_JPR__AV_RAM")) + "_AV_RAM"
    assert len(ok) == SLUG_MAX and slug_error(ok) is None
    too_long = ok.replace("_AV_RAM", "X_AV_RAM")
    assert len(too_long) == SLUG_MAX + 1
    assert SLUG_MAX == 160 and "at most 160" in slug_error(too_long)


def test_a_slug_between_the_old_and_the_new_limit_is_accepted():
    middle = "081226_JPR_" + "B" * 100 + "_AV_RAM"  # 118: refused under varchar(96), whole under varchar(160)
    assert 96 < len(middle) <= SLUG_MAX and slug_error(middle) is None


def test_a_house_slug_always_fits():
    longest = build_slug(datetime(2026, 12, 8, tzinfo=timezone.utc), "ABCDE", "W" * 30, "BRIEF", "R" * 16)
    assert len(longest) <= SLUG_MAX
