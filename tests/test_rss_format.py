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


def test_emoji_and_control_characters_never_reach_octopus():
    """5 Dec 2026: a story whose reporter line was a WhatsApp profile name in emoji showed empty in Octopus."""
    from app.services.rss import octopus_safe
    text = "जयपुर:\n\nख़बर \U0001F643\U0001F643 यहाँ‍ है\x07 ✓️\n((संवाददाता: \U0001F643\U0001F643, जयपुर ब्यूरो))"
    out = octopus_safe(text)
    assert all(ord(c) <= 0xFFFF for c in out) and "\x07" not in out and "️" not in out
    assert "ख़बर यहाँ‍ है ✓" in out  # Hindi, nukta, ZWJ and ordinary symbols stay; no doubled space
    assert out.endswith("((संवाददाता: , जयपुर ब्यूरो))")
    feed = build_feed([{"title": "051226_JPR_X_AV_Y \U0001F525", "description": text, "district": "Jaipur",
                        "guid": "g1", "slug": "051226_JPR_X_AV_Y", "published_at": datetime.now(timezone.utc)}],
                      self_url="http://x/feed.xml", link_base="http://x/wire")
    item = etree.fromstring(feed).find("channel/item")
    assert item.findtext("title") == "051226_JPR_X_AV_Y" and "\U0001F643" not in item.findtext("description")


def test_test_stories_may_carry_more_rss_parts():  # Octopus test round 2, 30 Dec 2026
    at = datetime(2026, 12, 30, 6, tzinfo=timezone.utc)
    base = {"title": "T", "description": "<b>TAGS: CRIME</b><br>x", "district": "Jaipur", "guid": "g1", "slug": "T", "published_at": at}
    more = {**base, "guid": "g2", "author": "news@vartamaanai.com (Ramesh)", "creator": "Ramesh", "source": "Vartamaan AI · CRIME",
            "source_url": "https://vartamaanai.com", "link": "https://vartamaanai.com/x", "enclosure": "https://vartamaanai.com/a.jpg",
            "thumbnail": "https://vartamaanai.com/a.jpg"}
    x = etree.fromstring(build_feed([more, base], self_url="u", link_base="https://desk/x"))
    ns = {"dc": "http://purl.org/dc/elements/1.1/", "media": "http://search.yahoo.com/mrss/"}
    one, plain = x.findall("channel/item")
    assert one.findtext("author") == "news@vartamaanai.com (Ramesh)" and one.findtext("dc:creator", namespaces=ns) == "Ramesh"
    assert one.find("source").get("url") == "https://vartamaanai.com" and one.findtext("link") == "https://vartamaanai.com/x"
    assert one.find("enclosure").get("type") == "image/jpeg" and one.find("media:thumbnail", ns).get("url").endswith("a.jpg")
    assert one.findtext("description") == "<b>TAGS: CRIME</b><br>x"  # HTML passes as it is
    # a story without them is as before
    assert plain.find("author") is None and plain.find("source") is None and plain.find("enclosure") is None
    assert plain.findtext("dc:creator", namespaces=ns) == "Vartamaan AI" and plain.findtext("link") == "https://desk/x/T"


def test_test_stories_may_carry_any_extra_rss_part():  # Octopus test round 3, 30 Dec 2026
    at = datetime(2026, 12, 30, 6, tzinfo=timezone.utc)
    s = {"title": "T", "description": "x", "district": "Jaipur", "guid": "g", "slug": "T", "published_at": at, "extra": [
        {"tag": "keywords", "text": "KWA"}, {"tag": "news:keywords", "text": "KWB"}, {"tag": "category", "text": "CATA", "attrs": {"domain": "keywords"}},
        {"tag": "priority", "text": "1"}, {"tag": "evil:thing", "text": "no"}, {"tag": "bad tag", "text": "no"}]}
    x = etree.fromstring(build_feed([s], self_url="u", link_base="https://desk/x"))
    item = x.find("channel/item")
    assert item.findtext("keywords") == "KWA" and item.findtext("priority") == "1"
    assert item.findtext("{http://www.google.com/schemas/sitemap-news/0.9}keywords") == "KWB"
    assert [c.get("domain") for c in item.findall("category")] == [None, "keywords"]
    assert b"evil" not in etree.tostring(item) and b"bad" not in etree.tostring(item)
