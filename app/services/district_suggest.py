"""A district SUGGESTION for a story that has none (Part C2). Shown to the desk, never set by itself: the desk picks the
district (or "No district", i.e. Vartamaan_DND) itself, at Approve or with POST /desk/items/{id}/district.

Rules only, no model (the gazetteer of app/brain/rule_tagger.py, app/brain/districts.json). The first signal that
names exactly one district wins, in this order:

    a. start_code   a district code typed in capitals as the message's very first word ("BUN लाखेरी में ...")
       dateline     the dateline, i.e. the words before the first danda / comma / colon / dash of the message's first
                    line ("हिंडोली (बूंदी)। ...", "टोंक, 7 दिसंबर।"), or of the second line when the first is only the
                    typed slug: a district or a town the gazetteer knows. A town it does not know (लाखेरी) gives no
                    dateline suggestion. An email's subject is never the first line.
    b. slug         a district code in the slug the reporter typed, when the slug's city token did not already set one
                    (codes such as CTG -> CHI); short codes that are also words (RAJ, PAL) only in capitals, right
                    after the date
    c. sender_usual the district most of the sender's earlier stories had (same reporter, else the same sender
                    address on the same channel): at least 2 such stories and more than half of them. Only districts
                    set by a typed slug or the reporter record count: not the desk's picks (a wrong "Use" would
                    reinforce itself), and suggestions are never stored as a district.
    d. text         exactly one district named in the story (Hindi or English name, any letter case), and named in
                    the first TEXT_EARLY_CHARS characters or at least twice. Not counted: several districts, a route
                    (जयपुर-अजमेर हाईवे, जयपुर से अजमेर तक), a street (उदयपुर रोड), a referral ("जयपुर रेफर",
                    "जयपुर के अस्पताल"), and कोटा / पाली / Kota / Pali (also everyday words: quota, shift).

Never a scope (STATE / NATIONAL) and only active locations. Stored on items.district_suggestion (migration 0019) as
{code, name, name_hi, source, reason}; cleared as soon as the story has a district or the desk decided it.
DISTRICT_SUGGEST_ENABLED off: nothing is computed and nothing is shown.

The desk's "No district" is a deliberate decision only (POST /district {code: null}, approve no_district, or Edit tags
with district_code null): tag_sources = {"district": "human", "district_none": true}. Ticking "tags are right" on a
story with no district marks the tag human but is not that decision (decided() is False; the rules may still set one).
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from functools import lru_cache

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.brain.rule_tagger import STREET_SUFFIX, WORD_CHAR, Gazetteer, gazetteer
from app.config import get_settings
from app.models import Item
from app.services import districts as district_service

SOURCES = ("start_code", "dateline", "slug", "sender_usual", "text")
KEYS = ("code", "name", "name_hi", "source", "reason")
# The dateline ends at the first danda, comma, colon or a free-standing dash; longer than this it is a sentence
DATELINE_END = re.compile(r"[।॥,:;|\n]|\s[-–—]|[-–—]\s")
DATELINE_MAX_WORDS = 5
START_TOKEN = re.compile(r"^[^\w]*([A-Za-z]{2,}\d*)(?=$|[\s_\-–—:.,।|/])")
DATE_TOKEN = re.compile(r"^\d{4,8}$")
SENDER_LOOKBACK = 50  # the sender's latest stories with a district that are counted
SENDER_MIN = 2
USUAL_MIN, USUAL_SHARE = 3, 0.9  # usual_district: enough of the sender's own slugs, nearly all naming one district
TEXT_EARLY_CHARS = 200  # about the first two lines: a name there counts once, further down it must come twice
# Everyday words that are also district names: never from the text signal (a dateline or start code still counts)
TEXT_STOP_NAMES = frozenset({"कोटा", "पाली", "kota", "pali"})  # compared case-folded: Kota, KOTA, Pali ...
# Between two district names: a route or a road ("जयपुर-अजमेर हाईवे", "जयपुर से अजमेर तक"), not the story's place
ROUTE_JOIN = re.compile(r"^\s*(?:[-–—/]|से|तक|से\s+लेकर|to)\s*$", re.I)
# A first line that is only the typed slug (071226_JPR_..._AV_RAM): the dateline is on the next line
SLUG_LINE = re.compile(r"^[A-Za-z0-9]+(?:[_\-][A-Za-z0-9 ]+){2,}$")
# Right after the name: the patient was sent there (referred), not the story's place
REFERRAL = re.compile(r"^\s*(?:को\s+|के\s+लिए\s+|के\s+|की\s+)?(?:रेफर|रैफर|रेफ़र|रैफ़र|रेफ़र|भेज|ले\s+जा|ले\s+गए|"
                      r"अस्पताल|हॉस्पिटल|एसएमएस|एम्स|refer|sms\b|hospital)", re.I)


def _nfc(text: str | None) -> str:
    return unicodedata.normalize("NFC", text or "")


def decided(item: Item) -> bool:
    """The desk decided the district: picked one, or deliberately chose "No district" (district_none). A "tags are
    right" tick on a story with no district is not a decision."""
    sources = item.tag_sources or {}
    if sources.get("district") != "human":
        return False
    return item.district_code is not None or bool(sources.get("district_none"))


def shown(item: Item) -> dict | None:
    """What the desk sees: the stored suggestion while the switch is on and the story has no district and no desk
    decision; else None."""
    s = item.district_suggestion
    if not s or not get_settings().district_suggest_enabled or item.district_code or decided(item):
        return None
    return {k: s.get(k) for k in KEYS}


def refresh(db: Session, item: Item, districts: list[district_service.District] | None = None) -> None:
    """Clear the suggestion once the story has a district (or the desk decided); else, with the switch on, work it
    out again from what the story has now. Writes the column only when the value changes."""
    if item.district_code or decided(item):
        if item.district_suggestion is not None:
            item.district_suggestion = None
        return
    if not get_settings().district_suggest_enabled:
        return
    districts = districts if districts is not None else district_service.load(db)
    found = suggest(db, item, districts)
    if found != item.district_suggestion:
        item.district_suggestion = found


def suggest(db: Session, item: Item, districts: list[district_service.District],
            gaz: Gazetteer | None = None) -> dict | None:
    gaz = gaz or gazetteer()
    active = {d.code: d for d in districts}
    body = item.body or ""  # the message as sent; an email's subject is never its first line
    text = body
    if item.headline and item.headline.strip() not in text:
        text = f"{item.headline}\n{text}"  # the subject still counts for names
    hit = (from_message(body, item.reporter_slug, active, gaz, include_text=False)
           or sender_usual(db, item, active, gaz)
           or _named(_nfc(text), active, gaz))
    if hit is None:
        return None
    code, source, reason = hit
    d = active[code]
    return {"code": code, "name": d.name, "name_hi": d.name_hi, "source": source, "reason": reason}


def from_message(body: str, reporter_slug: str | None, active: dict[str, district_service.District],
                 gaz: Gazetteer | None = None, *, full_text: str | None = None,
                 include_text: bool = True) -> tuple[str, str, str] | None:
    """The signals that need no database: start code, dateline, slug, then (include_text) the text. Returns
    (code, source, reason) or None. body: the message as sent (its first line holds the start code and the dateline);
    full_text: what is searched for district names (default body)."""
    gaz = gaz or gazetteer()
    body = _nfc(body)
    hit = (_start_code(body, active, gaz) or _dateline(body, active, gaz, reporter_slug)
           or _slug_code(reporter_slug, active, gaz))
    if hit or not include_text:
        return hit
    return _named(_nfc(full_text) if full_text is not None else body, active, gaz)


def _usable(code: str | None, active: dict, gaz: Gazetteer) -> bool:
    return bool(code) and code in active and not gaz.is_scope(code)


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _code_token(token: str, active: dict, gaz: Gazetteer, *, first: bool) -> str | None:
    """A Latin code token -> district. Short codes that are also words (WEAK_ALIASES: RAJ, PAL, BUN ...) only typed in
    capitals and in the first position; at a message's start, the weak ones only when they are the location's own code
    (BUN, DEL) or carry digits (PAL2)."""
    word = district_service.letters(token)
    upper = token.upper()
    core = re.sub(r"^\d+|\d+$", "", upper)
    code = gaz.slug_map.get(upper) or (gaz.slug_map.get(core) if core else None)
    if not _usable(code, active, gaz):
        return None
    if word in district_service.WEAK_ALIASES and (not first or not token[:len(word)].isupper()):
        return None
    return code


def _start_code(body: str, active: dict, gaz: Gazetteer):
    m = START_TOKEN.match(_first_line(body))
    if not m:
        return None
    token = m.group(1)
    word = district_service.letters(token)
    alone = _first_line(body) == token and any(ch.isdigit() for ch in token)  # "Hun5" on a line of its own
    if not alone and (not word.isupper() or word != token[:len(word)]):
        return None  # "Dug up the road", "Hun 5": words, not codes; a code at the start is typed in capitals
    if alone:
        token, word = token.upper(), word.upper()
    code = _code_token(token, active, gaz, first=True)
    if code and word in district_service.WEAK_ALIASES and word != code and token == word:
        return None  # "RAJ ...": a weak alias of another code, with nothing to show it is a code
    return (code, "start_code", f"message starts with {token}") if code else None


def _dateline_line(body: str, reporter_slug: str | None) -> str:
    """The line that holds the dateline: the first one, unless it is only the typed slug (then the next one)."""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines:
        return ""
    first = lines[0]
    if len(lines) > 1 and ((reporter_slug and first == reporter_slug.strip()) or SLUG_LINE.match(first)):
        return lines[1]
    return first


def _route(text: str, hits: list[tuple[int, str, str]]) -> bool:
    """Two different districts joined by -, से or तक: a route or a road."""
    for (s1, c1, n1), (s2, c2, _) in zip(hits, hits[1:]):
        if c1 != c2 and ROUTE_JOIN.match(text[s1 + len(n1):s2]):
            return True
    return False


def _dateline(body: str, active: dict, gaz: Gazetteer, reporter_slug: str | None = None):
    line = _dateline_line(body, reporter_slug)
    end = DATELINE_END.search(line)
    if end is None:
        # no dateline punctuation: only a line of one or two words ("टोंक") is a dateline on its own
        head = line if len(line.split()) <= 2 else ""
    else:
        head = line[:end.start()].strip()
    if not head or len(head.split()) > DATELINE_MAX_WORDS:
        return None
    if _route(head, _hits(head, active, gaz, towns=True, streets=True)):
        return None  # "जयपुर-अजमेर हाईवे पर हादसा": a road between two districts
    hits = _hits(head, active, gaz, towns=True)
    codes = {code for _, code, _ in hits}
    if len(codes) != 1:
        return None  # an unknown town (लाखेरी), or two districts
    return hits[0][1], "dateline", f"dateline {hits[0][2]}"


def _slug_code(reporter_slug: str | None, active: dict, gaz: Gazetteer):
    if not reporter_slug:
        return None
    tokens = [t for t in re.split(r"[_\-\s,.:/]+", reporter_slug) if t]
    position = 0
    for i, raw in enumerate(tokens):
        if DATE_TOKEN.match(raw):
            continue
        position += 1
        if raw.upper() == "UP" and i + 1 < len(tokens) and tokens[i + 1].upper() in {"JILA", "ZILA", "PRAMUKH",
                                                                                      "PRADHAN"}:
            continue  # उप जिला प्रमुख
        code = _code_token(raw, active, gaz, first=position == 1)
        if code:
            return code, "slug", f"slug code {raw}"
    return None


def _named(text: str, active: dict, gaz: Gazetteer):
    """Signal d: exactly one district named, early in the story or at least twice; referrals and stop words left
    out; a route between two districts ("जयपुर-अजमेर हाईवे") gives nothing."""
    if _route(text, _hits(text, active, gaz, towns=False, streets=True)):
        return None
    hits = [h for h in _hits(text, active, gaz, towns=False)
            if h[2].casefold() not in TEXT_STOP_NAMES and not REFERRAL.match(text[h[0] + len(h[2]):h[0] + len(h[2]) + 24])]
    codes = {code for _, code, _ in hits}
    if len(codes) != 1:
        return None
    if len(hits) < 2 and hits[0][0] >= TEXT_EARLY_CHARS:
        return None  # one passing mention deep in the story
    return hits[0][1], "text", f"named in the text: {hits[0][2]}"


def _hits(text: str, active: dict, gaz: Gazetteer, *, towns: bool,
          streets: bool = False) -> list[tuple[int, str, str]]:
    """Every (start, code, name as written) on word boundaries, longest name first ("जयपुर ग्रामीण" is not also
    "जयपुर"); a name followed by रोड / मार्ग / ... is a street, not the place (kept with streets=True, for the route
    check)."""
    pattern, codes = _matcher(gaz, _active_key(active), towns)
    if pattern is None:
        return []
    out = []
    for m in pattern.finditer(text):
        if not streets and STREET_SUFFIX.match(text[m.end():m.end() + 12]):
            continue
        out.append((m.start(), codes[m.group(0).casefold()], m.group(0)))
    return out


def _active_key(active: dict) -> tuple:
    return tuple(sorted((d.code, d.name, d.name_hi or "") for d in active.values()))


@lru_cache(maxsize=16)
def _matcher(gaz: Gazetteer, active_key: tuple, towns: bool) -> tuple[re.Pattern | None, dict[str, str]]:
    """One compiled alternation per gazetteer (a new one whenever districts.json changes: rule_tagger.gazetteer() is
    keyed on its mtime) and set of active locations (their codes and names)."""
    active = {code for code, _, _ in active_key}
    seen: dict[str, str] = {}
    for p in gaz.by_code.values():
        if p.scope or p.code not in active:
            continue
        for name in (*p.hi, p.en, *(p.places if towns else ())):
            seen.setdefault(_nfc(name).strip().casefold(), p.code)
    for code, name, name_hi in active_key:  # districts the gazetteer does not have yet: names from the locations table
        if gaz.is_scope(code):
            continue
        hi = _nfc(name_hi)
        for n in (hi, *hi.split("-"), name):
            if n.strip() and "/" not in n:
                seen.setdefault(n.strip().casefold(), code)
    seen.pop("", None)
    if not seen:
        return None, {}
    names = sorted(seen, key=len, reverse=True)
    alternation = "|".join(re.escape(n) for n in names)
    return re.compile(rf"(?<!{WORD_CHAR})(?:{alternation})(?!{WORD_CHAR})", re.I), seen


def usual_district(db: Session, item: Item, districts: list[District]) -> str | None:
    """The district the sender's own typed slugs name, when it is nearly always the same one: at least USUAL_MIN earlier
    slugs and USUAL_SHARE of the latest SENDER_LOOKBACK. Sure enough to file by without asking (22 Dec 2026: right for
    2,971 of 2,973 slugs, where a place named in the text was right far less often: the newsroom files a stringer's
    story under the stringer's code). Counts only stories whose slug named the district, so it never feeds on itself."""
    if item.reporter_id:
        same = [Item.reporter_id == item.reporter_id]
    elif item.sender_contact:
        same = [Item.source == item.source, Item.sender_contact == item.sender_contact]
    else:
        return None
    if item.received_at is None:
        return None
    token = Item.parsed["city_token"].astext
    named = Counter()
    for (city,) in db.execute(select(token).where(*same, Item.id != item.id, Item.received_at < item.received_at, token.is_not(None))
                              .order_by(Item.received_at.desc()).limit(SENDER_LOOKBACK)):
        if found := district_service.match_token(city, districts):
            named[found.code] += 1
    if not named:
        return None
    code, top = named.most_common(1)[0]
    return code if top >= USUAL_MIN and top >= USUAL_SHARE * sum(named.values()) else None


def sender_usual(db: Session, item: Item, active: dict, gaz: Gazetteer | None = None) -> tuple[str, str, str] | None:
    """Signal c: one query over the sender's latest SENDER_LOOKBACK earlier stories that have a district (partial
    indexes items_reporter_district_idx / items_sender_district_idx, migration 0019)."""
    gaz = gaz or gazetteer()
    if item.reporter_id:
        same = [Item.reporter_id == item.reporter_id]
    elif item.sender_contact:
        same = [Item.source == item.source, Item.sender_contact == item.sender_contact]
    else:
        return None
    latest = (select(Item.district_code.label("code"))
              .where(*same, Item.district_code.is_not(None), Item.id != item.id,
                     Item.received_at < item.received_at,
                     # only the sender's own record: a typed slug or the reporter (tag source rule). Not the desk's
                     # picks (human: a wrong "Use" must not reinforce itself), nor a model's (ai)
                     func.coalesce(Item.tag_sources["district"].astext, "rule") == "rule")
              .order_by(Item.received_at.desc()).limit(SENDER_LOOKBACK).subquery())
    rows = db.execute(select(latest.c.code, func.count()).group_by(latest.c.code)
                      .order_by(func.count().desc(), latest.c.code)).all()
    if not rows:
        return None
    total = sum(n for _, n in rows)
    code, top = rows[0]
    if top < SENDER_MIN or top * 2 <= total or not _usable(code, active, gaz):
        return None
    return code, "sender_usual", f"sender's usual district ({top} of {total} stories)"
