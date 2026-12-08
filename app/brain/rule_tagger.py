"""Rule tags, no model: district (+ the town in the dateline, + how sure), STATE / NATIONAL scope, story format and a
breaking hint. A few milliseconds per story; the model never overrides these, the desk can.

Ported from the brain reference package (vartmaan_brain_v2/brain/rule_tagger.py) with these changes:
- Codes are the backend's (locations); the package's codes and bureau codes (AJM03 -> BEA) are aliases in
  app/brain/districts.json, which the desk edits. The reporter's home district comes from the DB (passed in), never a
  file in the code.
- Confidence when there is no dateline counted distinct values, so three disagreeing sources gave HIGH. It now counts
  the sources that agree with the chosen district: 2 or more agree = HIGH, only 1 source = MEDIUM, otherwise LOW.
- "UP" right before JILA / PRAMUKH / PRADHAN... is the Hindi उप (deputy), not Uttar Pradesh.
- STATE and NATIONAL are scopes, never districts: the district (and so the folder) falls back to the other sources.
Kept: the order dateline > slug bureau code > FTP folder > reporter home; the danda fix (ब्यावर। matches ब्यावर);
the street-name fix (उदयपुर रोड is a road, not Udaipur).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from app.config import get_settings

HERE = Path(__file__).resolve().parent
# Devanagari letters and marks; the danda (।) and double danda (॥) are punctuation, so "ब्यावर।" still matches
DEVANAGARI = re.compile(r"[ऀ-ॣ०-ॿ]")
STREET_SUFFIX = re.compile(r"^\s*(रोड|मार्ग|बाईपास|बायपास|हाईवे|गेट|road|marg|bypass)", re.I)
DATE_TOKEN = re.compile(r"^\d{4,8}$")
# "UP JILA PRMUKH": उप (deputy) + post, not Uttar Pradesh
DEPUTY_POSTS = frozenset({"JILA", "ZILA", "PRAMUKH", "PRMUKH", "PRADHAN", "SARPANCH", "SABHAPATI", "MAHAPAUR",
                          "MAYOR", "ADHYAKSH", "UPADHYAKSH", "CHUNAV", "NIRVACHAN", "SACHIV", "NIDESHAK", "ADHIKARI"})
FORMAT_ALIASES = {"AV": "AV", "AVB": "AVB", "PKG": "PKG", "SPL": "SPL", "VOXPOP": "VOXPOP", "WOXPOP": "VOXPOP",
                  "OTO": "OTO", "121": "OTO", "WKT": "WKT", "WT": "WKT", "PTC": "PTC"}
BREAKING = re.compile(r"(ब्रेकिंग|ब्रेकिग|breaking|breking|बड़ी खबर|बिग ब्रेकिंग)", re.I)
HEAD_CHARS = 350  # how much of the body counts as the dateline zone


@dataclass(frozen=True)
class Place:
    code: str
    en: str
    hi: tuple[str, ...]
    slug_codes: tuple[str, ...]
    places: tuple[str, ...] = ()
    scope: bool = False  # STATE / NATIONAL: a tag, never a district or a folder


def districts_path() -> Path:
    return Path(get_settings().brain_districts_path or HERE / "districts.json")


@lru_cache(maxsize=4)
def _gazetteer(path: str, mtime: float) -> "Gazetteer":
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    places = [Place(d["code"], d["en"], tuple(d.get("hi") or ()), tuple(d.get("slug_codes") or ()),
                    tuple(d.get("places") or ())) for d in raw["districts"]]
    places += [Place(s["code"], s["en"], tuple(s.get("hi") or ()), tuple(s.get("slug_codes") or ()), (), True)
               for s in raw.get("scopes", [])]
    return Gazetteer(places)


def gazetteer() -> "Gazetteer":
    path = districts_path()
    return _gazetteer(str(path), path.stat().st_mtime)


class Gazetteer:
    """Looks up districts (and STATE / NATIONAL) by slug code, by Hindi / English name, or by town."""

    def __init__(self, places: list[Place]):
        self.by_code = {p.code: p for p in places}
        self.slug_map: dict[str, str] = {}
        self.name_map: list[tuple[str, str, str | None]] = []  # (surface, code, town)
        for p in places:
            for c in (p.code, *p.slug_codes):
                self.slug_map.setdefault(c.upper(), p.code)
            self.slug_map.setdefault(re.sub(r"[\s\-]", "", p.en.upper()), p.code)
            for n in p.hi:
                self.name_map.append((n, p.code, None))
            if not p.scope:
                self.name_map.append((p.en, p.code, None))
            for town in p.places:
                self.name_map.append((town, p.code, town))
        self.name_map.sort(key=lambda t: -len(t[0]))  # "गंगापुर सिटी" before "गंगापुर"

    def is_scope(self, code: str | None) -> bool:
        return bool(code) and code in self.by_code and self.by_code[code].scope

    def from_slug(self, slug: str | None) -> str | None:
        if not slug:
            return None
        toks = [t for t in re.split(r"[_\-\s,.:/]+", slug.upper()) if t]
        for i, tok in enumerate(toks):
            if DATE_TOKEN.match(tok):
                continue
            if tok == "UP" and i + 1 < len(toks) and toks[i + 1] in DEPUTY_POSTS:
                continue  # उप जिला प्रमुख
            if tok in self.slug_map:  # AJM03 -> BEA
                return self.slug_map[tok]
            core = re.sub(r"^\d+|\d+$", "", tok)  # 2611BRN -> BRN, BHL11 -> BHL
            if core and core in self.slug_map:
                return self.slug_map[core]
        return None

    def from_folder(self, folder: str | None) -> str | None:
        if not folder or folder == "-":
            return None
        first = next((s for s in folder.strip("/").split("/") if s), "")
        return self.slug_map.get(re.sub(r"[\s\-]", "", first.upper()))

    def from_text(self, text: str) -> tuple[str | None, str | None]:
        """The earliest district / town named in the text, on word boundaries."""
        best: tuple[int, str, str | None] | None = None
        for surface, code, town in self.name_map:
            for m in re.finditer(re.escape(surface), text, flags=re.I):
                s, e = m.start(), m.end()
                if boundary(text, s - 1) and boundary(text, e) and not STREET_SUFFIX.match(text[e:e + 12]):
                    if best is None or s < best[0]:
                        best = (s, code, town)
                    break
        return (best[1], best[2]) if best else (None, None)


# A character that is part of a word: a letter, digit or _ in any script, or a Devanagari letter or mark (the danda
# and double danda are punctuation). Used as a regex lookaround by app/services/district_suggest.py.
WORD_CHAR = r"[\wऀ-ॣ०-ॿ]"


def boundary(text: str, i: int) -> bool:
    """True when position i is outside text or not a word character (see WORD_CHAR)."""
    if i < 0 or i >= len(text):
        return True
    ch = text[i]
    return not (ch.isalnum() or DEVANAGARI.match(ch) or ch == "_")


@dataclass
class RuleTags:
    district: str | None  # a locations code, never STATE / NATIONAL
    district_name: str | None
    sub_location: str | None
    district_confidence: str  # HIGH / MEDIUM / LOW / NONE
    district_sources: dict = field(default_factory=dict)
    scope: str | None = None  # STATE / NATIONAL, a tag only
    story_format: str | None = None
    priority_hint: str = "NONE"  # BREAKING / NONE
    needs_review: bool = False


def parse_format(slug: str | None) -> str | None:
    if not slug:
        return None
    for tok in re.split(r"[_\-\s,.]+", slug.upper()):
        tok2 = re.sub(r"(B)+$", "B", tok)  # AVBBB -> AVB
        tok2 = re.sub(r"^AV+B", "AVB", tok2)  # AVVVBBB -> AVB
        if tok2 in FORMAT_ALIASES:
            return FORMAT_ALIASES[tok2]
    return None


def confidence(chosen: str | None, sources: dict, dateline: str | None) -> str:
    """How sure the district is. With a dateline: HIGH when another source agrees, MEDIUM when it is the only source,
    LOW when every other source disagrees. Without one: count the sources that agree with the chosen district."""
    others = [v for k, v in sources.items() if k != "dateline" and v]
    if chosen is None:
        return "NONE"
    if dateline:
        if dateline in others:
            return "HIGH"
        return "LOW" if others else "MEDIUM"
    agree = sum(1 for v in others if v == chosen)
    if agree >= 2:
        return "HIGH"
    if len(others) == 1:
        return "MEDIUM"
    return "LOW"


def tag(*, subject: str | None, body: str | None, slug: str | None = None, footage_folder: str | None = None,
        reporter_home: str | None = None, gaz: Gazetteer | None = None) -> RuleTags:
    """slug: the reporter's typed slug (else the subject is tried). reporter_home: the reporter's district from the DB."""
    gaz = gaz or gazetteer()
    subject = subject or ""
    body = body or ""
    main = body.split("-" * 20)[-1] if "-" * 20 in body else body
    head = f"{subject}\n{main[:HEAD_CHARS]}"
    dateline, town = gaz.from_text(head)
    raw = {"dateline": dateline, "slug": gaz.from_slug(slug) or gaz.from_slug(subject),
           "ftp": gaz.from_folder(footage_folder), "reporter_home": reporter_home}
    scope = next((v for v in raw.values() if gaz.is_scope(v)), None)
    sources = {k: (None if gaz.is_scope(v) else v) for k, v in raw.items()}  # a scope is never a district
    if sources["dateline"] is None:
        town = None
    chosen = sources["dateline"] or sources["slug"] or sources["ftp"] or sources["reporter_home"]
    conf = confidence(chosen, sources, sources["dateline"])
    hint = "BREAKING" if BREAKING.search(subject) or BREAKING.search(main[:120]) else "NONE"
    place = gaz.by_code.get(chosen) if chosen else None
    return RuleTags(district=chosen, district_name=place.en if place else None, sub_location=town,
                    district_confidence=conf, district_sources=sources, scope=scope,
                    story_format=parse_format(slug or subject), priority_hint=hint,
                    needs_review=conf in ("LOW", "NONE"))
