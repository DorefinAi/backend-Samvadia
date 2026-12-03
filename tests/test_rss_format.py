"""The feed text in the owner's test-feed format (RSSFEED wire-feed, P01 / N01, 28 Nov 2026): "City:", the story, then
one (( )) footer with reporter and bureau, the FTP folder, priority and source; dc:creator; ttl 1 minute."""
from datetime import datetime, timezone

from lxml import etree

from app.services.rss import build_feed, description_for, read_seconds

BODY = "उत्तर भारत से आ रही बर्फीली हवाओं के चलते प्रदेश में सर्दी का असर तेज हो गया है"


def test_story_text_and_footer_as_in_the_test_feed():
    d = description_for(kind="original", city_hi="जयपुर", body=BODY + "\n", reporter="रमेश शर्मा",
                        ftp_path="/Jaipur/281126_JPR_SHEETLAHAR", priority="normal")
    assert d == ("जयपुर:\n\n" + BODY + "\n\n((संवाददाता: रमेश शर्मा, जयपुर ब्यूरो\nFTP: /Jaipur/281126_JPR_SHEETLAHAR/\n"
                 "प्राथमिकता: सामान्य\nस्रोत: वर्तमान एआई))")
    assert read_seconds(d) == read_seconds(BODY + " जयपुर:")  # the footer is never read on air


def test_breaking_priority_no_city_no_folder():
    d = description_for(kind="original", city_hi="", body=BODY, reporter="X", ftp_path=None, priority="breaking")
    assert d.endswith("((संवाददाता: X\nप्राथमिकता: ब्रेकिंग\nस्रोत: वर्तमान एआई))") and "FTP:" not in d
    assert not d.startswith(":")


def test_update_and_kill_keep_their_notes():
    u = description_for(kind="update", city_hi="जयपुर", body=BODY, reporter="X", replaces_slug="OLD_SLUG", ftp_path="/a")
    assert u.startswith("((पिछला संस्करण रद्द करें: OLD_SLUG))\n\nजयपुर:") and "FTP: /a/" in u
    k = description_for(kind="kill", city_hi="जयपुर", body=BODY, reporter="X", replaces_slug="OLD_SLUG")
    assert k == "((यह खबर रद्द है, प्रसारित न करें: OLD_SLUG))"


def test_feed_has_ttl_one_minute_and_creator():
    xml = build_feed([{"title": "S", "description": "d", "district": "Jaipur", "guid": "g", "slug": "S",
                       "published_at": datetime(2026, 12, 3, tzinfo=timezone.utc)}], self_url="u", link_base="https://x/wire")
    root = etree.fromstring(xml)
    assert root.findtext("channel/ttl") == "1"
    assert root.findtext("channel/item/{http://purl.org/dc/elements/1.1/}creator") == "Vartamaan AI"
