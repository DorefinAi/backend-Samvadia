"""The Octopus RSS feed: story text and XML. Pure functions, no database.

Mapping confirmed in the 14–16 Oct tests (Final Build Plan §2.2), the production template
(phase-1/vartmaan-production-template.xml) and the owner's test feed (RSSFEED wire-feed, P01 and N01, 28 Nov 2026):

    <title>        FLASH / UPDATE / KILL prefix if needed, then the slug   -> Octopus title (the slug)
    <description>  "City:", the story text, then one (( )) footer block    -> story body; (( )) is never read on air:
                       ((संवाददाता: <reporter>, <city> ब्यूरो
                       FTP: <footage folder>/
                       प्राथमिकता: सामान्य | उच्च | ब्रेकिंग
                       स्रोत: वर्तमान एआई))
                   an UPDATE / KILL starts with its own (( )) note naming the slug it replaces
    <category>     district name                                          -> subcategory
    <pubDate>      published time, RFC 2822                               -> received / sort order
    <guid>         vartmaan-{story id}-v{version}, generated once, stored -> dedupe key, never reused
                   (not the slug: reporters resend the same slug, and Octopus ignores a GUID it has seen)
    <link>         story permalink
    <dc:creator>   Vartamaan AI (as in the test feed; Octopus does not need it)
Channel <ttl> is 1 minute, as in the test feed.
"""
import re
from collections.abc import Iterable
from datetime import datetime, timezone
from email.utils import format_datetime

from lxml import etree

from app.services.slug import IST

SECONDS_PER_WORD = 0.33
ATOM = "http://www.w3.org/2005/Atom"
DC = "http://purl.org/dc/elements/1.1/"
MEDIA = "http://search.yahoo.com/mrss/"
CREATOR = "Vartamaan AI"
# Test stories only (FEED_TEST_FILE, round 3, 30 Dec 2026): any extra RSS part, by prefix:name or a plain name
EXTRA_NS = {"dc": DC, "media": MEDIA, "atom": ATOM, "news": "http://www.google.com/schemas/sitemap-news/0.9",
            "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd", "content": "http://purl.org/rss/1.0/modules/content/"}
_PLAIN_TAG = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,40}")
SOURCE_LINE = "स्रोत: वर्तमान एआई"
PRIORITY_HI = {"normal": "सामान्य", "high": "उच्च", "breaking": "ब्रेकिंग"}


# Emoji and other characters beyond the Basic Multilingual Plane (4 bytes in UTF-8), emoji variation selectors, and
# control characters other than new line and tab. Octopus showed a story with an emoji in it as empty (5 Dec 2026).
# Hindi, English, ZWJ / ZWNJ (used in Devanagari) and punctuation are kept.
_NOT_FOR_OCTOPUS = re.compile("[\U00010000-\U0010FFFF\uFE0E\uFE0F\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")


def octopus_safe(text: str | None) -> str:
    """The text Octopus can take: no emoji or control characters, no spaces left doubled where one was removed."""
    cleaned = _NOT_FOR_OCTOPUS.sub("", text or "")
    return re.sub(r"[ \t]{2,}", " ", re.sub(r"[ \t]+(?=\n|$)", "", cleaned))


def guid_for(story_id, version: int) -> str:
    """story_id: the stories row id, generated before the row is written."""
    return f"vartmaan-{story_id}-v{version}"


def title_for(slug: str, kind: str, priority: str) -> str:
    if kind == "update":
        return f"UPDATE {slug}"
    if kind == "kill":
        return f"KILL {slug}"
    return f"FLASH {slug}" if priority == "breaking" else slug


def footer(*, city_hi: str, reporter: str, ftp_path: str | None, priority: str,
           camera: Iterable[str] = ()) -> str:
    """The (( )) block under the story: reporter and bureau, the footage folder, priority, source. Never read on air."""
    # No city (an unknown sender with a hand-typed slug): no bureau
    lines = [f"संवाददाता: {reporter}, {city_hi} ब्यूरो" if city_hi else f"संवाददाता: {reporter}".rstrip(": ")]
    if ftp_path:
        lines.append(f"FTP: {ftp_path.rstrip('/')}/")
    lines += [f"Camera ingest: {path}" for path in camera]  # the video stays on the ingest drive (23 Dec 2026)
    lines += [f"प्राथमिकता: {PRIORITY_HI.get(priority, PRIORITY_HI['normal'])}", SOURCE_LINE]
    return "((" + "\n".join(lines) + "))"


def description_for(*, kind: str, city_hi: str, body: str, reporter: str, replaces_slug: str | None = None,
                    ftp_path: str | None = None, priority: str = "normal", camera: Iterable[str] = ()) -> str:
    """"City:", the story text, then the (( )) footer (reporter, FTP folder, priority, source). An UPDATE or KILL
    starts with a (( )) note naming the slug it replaces; Octopus leaves (( )) text out of the read time, so the anchor
    never reads any of it on air."""
    parts = []
    if kind == "update" and replaces_slug:
        parts.append(f"((पिछला संस्करण रद्द करें: {replaces_slug}))")
    if kind == "kill":
        parts.append(f"((यह खबर रद्द है, प्रसारित न करें: {replaces_slug}))")
        return "\n\n".join(parts)
    parts += [f"{city_hi}:" if city_hi else "", body.strip(),
              footer(city_hi=city_hi, reporter=reporter, ftp_path=ftp_path, priority=priority, camera=camera)]
    return "\n\n".join(p for p in parts if p)


def read_seconds(description: str) -> int:
    spoken = re.sub(r"\(\(.*?\)\)", " ", description, flags=re.S)
    return round(len(spoken.split()) * SECONDS_PER_WORD)


def rfc2822(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return format_datetime(dt.astimezone(IST))


def _cdata(parent, tag: str, text: str):
    el = etree.SubElement(parent, tag)
    el.text = etree.CDATA(text)
    return el


def _text(parent, tag: str, text: str, **attrs):
    el = etree.SubElement(parent, tag, **attrs)
    el.text = text
    return el


def _extra(item, extra: dict) -> None:
    """One extra part of a test story: {"tag": "keywords" or "news:keywords", "text": "...", "attrs": {...}}. A tag
    that is neither a plain name nor one of EXTRA_NS is left out: the feed never breaks on a test story."""
    tag = str(extra.get("tag", ""))
    prefix, _, name = tag.rpartition(":")
    if prefix and prefix not in EXTRA_NS or not _PLAIN_TAG.fullmatch(name):
        return
    attrs = {str(k): str(v) for k, v in (extra.get("attrs") or {}).items() if _PLAIN_TAG.fullmatch(str(k))}
    el = etree.SubElement(item, f"{{{EXTRA_NS[prefix]}}}{name}" if prefix else name, nsmap={prefix: EXTRA_NS[prefix]} if prefix else None, **attrs)
    if extra.get("text") is not None:
        el.text = octopus_safe(str(extra["text"]))


def build_feed(stories: list[dict], *, self_url: str, link_base: str, title: str = "Vartamaan AI News Wire") -> bytes:
    """stories: newest first, each {title, description, district, guid, slug, published_at}."""
    rss = etree.Element("rss", version="2.0", nsmap={"dc": DC, "atom": ATOM})
    channel = etree.SubElement(rss, "channel")
    _text(channel, "title", title)
    _text(channel, "link", link_base.rsplit("/", 1)[0] or link_base)
    etree.SubElement(channel, f"{{{ATOM}}}link", href=self_url, rel="self", type="application/rss+xml")
    _text(channel, "description", "Vartamaan AI Automated Newsroom Ingestion Feed")
    _text(channel, "language", "hi")
    _text(channel, "ttl", "1")  # minutes; Octopus reads every minute (test feed, 28 Nov 2026)
    newest = stories[0]["published_at"] if stories else datetime.now(timezone.utc)
    _text(channel, "lastBuildDate", rfc2822(newest))
    for s in stories:
        item = etree.SubElement(channel, "item")
        _cdata(item, "title", octopus_safe(s["title"]))  # also cleans stories saved before this rule
        _cdata(item, "description", octopus_safe(s["description"]))
        _text(item, "link", s.get("link") or f"{link_base.rstrip('/')}/{s['slug']}")
        _text(item, "guid", s["guid"], isPermaLink="false")
        _cdata(item, "category", s["district"])
        # Test stories only (FEED_TEST_FILE): which of these does Octopus take as tags?
        for tag in s.get("categories", ()):
            _cdata(item, "category", octopus_safe(tag))
        if s.get("keywords"):
            words = etree.SubElement(item, f"{{{MEDIA}}}keywords", nsmap={"media": MEDIA})
            words.text = octopus_safe(", ".join(s["keywords"]))
        for subject in s.get("subjects", ()):
            _text(item, f"{{{DC}}}subject", octopus_safe(subject))
        # Test stories only, round 2 (30 Dec 2026): which other RSS parts does Octopus show?
        if s.get("author"):
            _text(item, "author", octopus_safe(s["author"]))
        if s.get("source"):
            _text(item, "source", octopus_safe(s["source"]), url=s.get("source_url") or link_base)
        if s.get("enclosure"):
            _text(item, "enclosure", None, url=s["enclosure"], type=s.get("enclosure_type") or "image/jpeg",
                  length=str(s.get("enclosure_length") or 0))
        if s.get("thumbnail"):
            etree.SubElement(item, f"{{{MEDIA}}}thumbnail", url=s["thumbnail"], nsmap={"media": MEDIA})
        for extra in s.get("extra", ()):
            _extra(item, extra)
        _cdata(item, f"{{{DC}}}creator", octopus_safe(s.get("creator") or CREATOR))
        _text(item, "pubDate", rfc2822(s["published_at"]))
    return etree.tostring(rss, xml_declaration=True, encoding="UTF-8", pretty_print=True)
