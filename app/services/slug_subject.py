"""The SUBJECT words of a house slug, picked from the story text the way reporters pick them.

Used when a story has no slug the reporter typed (WhatsApp, mostly). The old rule took the first three words of the
text, which on WhatsApp gives ENKAR_..., the reporter's name or the district. This one:

1. drops the paperwork: slug and label lines (रिपोर्टर-, लोकेशन-, दिनांक-, मोबाइल, नोट, Visuals ...), lines of three
   words or fewer (names, places), labels in front (एंकर-, हैडर:, वीओ-), the dateline (ब्यावर।) and phone numbers;
2. reads only the first three sentences, the first counting most (reporters take their slug words from the
   opening line four times out of five);
3. never takes district names, the reporter's name, numbers, connecting words or verbs, nor a word reporters
   almost never put in a slug although it is common in the text (पुलिस, जिले, बताया ...);
4. ranks the rest by how likely reporters are to put that word in their slug: how often they do when it is in the text
   (हंगामा, आग, तस्करी ...), the word they write instead (हादसा -> ACCIDENT), and where the word stands (opening
   sentence, early, English or an acronym, after a title ...). The weights are learned with the word list (learn_ranker);
   without them a hand-made score is used;
5. keeps the top three in text order, in the spelling reporters use (बैठक -> BAITHAK).

The word statistics (slug_words.json) are learned from stories whose reporters typed a slug:
`python -m app.cli learn-slug-words`. Rebuild it as more mail comes in; a word not in it scores in the middle,
so new names and places still come through.

SubjectPick.llm_hint() is the brief for a later AI step: the cleaned opening, the ranked words and the pick.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from app.services.districts import SEED_ALIASES, seed_districts
from app.services.reporter_slug import parse as parse_reporter_slug
from app.services.slug import _ENGLISH_STOPWORDS
from app.services.translit import has_devanagari, transliterate
from app.services.slug_facts import unsaid

LEXICON_PATH = Path(__file__).with_name("slug_words.json")  # shipped with the app
LEXICON_ENV = "SLUG_WORDS_FILE"  # optional: another word list file, read and written instead
SUBJECT_MAX_CHARS = 30

# ---------------------------------------------------------------- cleaning
# A label line is paperwork (dropped). Labels are whole words only: नोट is no नोटबंदी, स्थान no स्थानीय. Labels that
# can also open a real sentence need a separator after them ("जिला कलेक्टर ने ...", "संवाददाता सम्मेलन में ...",
# "दिनांक 2 दिसंबर को ... हादसा", "Mob lynching case ..."); रिपोर्टर, स्लग, लोकेशन, Visuals and sign-offs do not.
#   phone labels: a separator or a number           "मोबाइल 94...", "मो. नं. 94..."
#   other labels: a separator, or a number when the line is short (a bare date)   "दिनांक-02-12-2026", "दिनांक 02.12.2026"
# a label ends where no letter or vowel sign follows: ः (visarga) and । (danda) end it, as in "नोटः", "जिला।"
_LABEL_END = r"(?![A-Za-zऀ-ंऄ-ॣ०-ॿ])"
_SEP = r"\s*(?:नं|no)?\.?\s*[:ः\-–—.।=]"
_PHONE_LABEL = re.compile(r"^\s*[*#\-•]*\s*(?:मोबाइल|mobile|phone|फोन|मो|mob)" + _LABEL_END
                          + r"(?:" + _SEP + r"|\s*(?:नं|no)?\.?\s*\d)", re.I)
_FIELD_WORDS = (r"संवाददाता|स्थान|दिनांक|तारीख|date|जिला|district|"
                r"विधानसभा|तहसील|नोट|note|फाइल|file|बाइट|बाईट|bite|byte|गेस्ट|guest|ptc|पीटीसी|wt|वॉकथ्रू|graphics?|"
                r"grfx|ग्राफिक्स")
_FIELD_LABEL = re.compile(r"^\s*[*#\-•]*\s*(?:" + _FIELD_WORDS + r")" + _LABEL_END + _SEP, re.I)
_FIELD_NUMBER = re.compile(r"^\s*[*#\-•]*\s*(?:" + _FIELD_WORDS + r")" + _LABEL_END + r"\s*\d", re.I)
_PAPER_LINE = re.compile(  # paperwork whatever follows
    r"^\s*[*#\-•]*\s*(?:स्लग|slug|रिपोर्टर|reporter|लोकेशन|location|visuals?|विजुअल्?स?|विजुवल|फीड|"
    r"regards|thanks|धन्यवाद|sent from|get outlook|on .* wrote)"
    + _LABEL_END + r"|^\s*(?:from|to|cc|subject)\s*:", re.I)
# Mail and feed paperwork anywhere in a line: links, ftp folders and logins, sign-offs, "visuals sent on WhatsApp".
_NOISE = re.compile(r"https?:|www\.|ftp|@|username|password|folder path|\bregards?\b|join the conversation|finassignment"
                    r"|sent from|animedia", re.I)
_WHATSAPP = re.compile(r"व्?हाट्?सएप|वाट्?सएप|वॉट्?सएप|whats\s?app", re.I)
_VISUALS = re.compile(r"भेज|फीड|वी?जु?अल|विज़ुअल|वीज़ुअल|visual|feed|विडियो|वीडियो|फोटो", re.I)
# "चूरू से संजय प्रजापत", "भीलवाड़ा से जहाजपुर की खबर", "खबर जयपुर से है": who sent it and from where, not news
_BYLINE = re.compile(r"^\s*\S+\s+से\s+(?:(?!(?:है|हैं|ने|को|में|पर)(?:\s|$))\S+\s*){1,3}$")
_NEWS_FROM = re.compile(r"^(?=.*\sसे\s)(?=.*खबर(?:\s|$)).*$")
_LABEL_PREFIX = re.compile(
    r"^\s*[*#\-•]*\s*(?:(?:एंकर|ऐंकर|anchor|हैडर|हेडर|हेडलाइन|header|headline|वीओ|वी\.ओ\.?|vo\d*|ब्रेकिंग|breaking)"
    + _LABEL_END + r"\s*\d*\s*[-:ः–—.।]*"
    # words that also open a sentence ("खबर में अरावली ...") are a label only with a separator after them
    r"|(?:शीर्षक|टाइटल|title|खबर|न्यूज़?|news)" + _LABEL_END + r"\s*[-:ः–—।]+)\s*", re.I)
# The dateline: one word ("ब्यावर।", "पाली ।", "डीडवाना :"), or two when one is a district ("जयपुर ग्रामीण।").
# Never a time ("10:30 बजे") and never a two-word headline sentence ("भीषण आग। दो मकान ...").
_DATELINE = re.compile(r"^\s*([^\s।:,\d][^\s।:,]{1,19})(?:\s+([^\s।:,]{2,20}))?\s*[।:]\s*(?=\S)")
_PLACES = frozenset(w for d in seed_districts() for name in (d.name, d.name_hi or "") for w in re.split(r"[\s\-]+", name)
                    if w) | frozenset(w.title() for w in SEED_ALIASES)
_NUMBERS = re.compile(r"[\d+<>@%()\-.:/ ]{9,}")
_SENTENCE = re.compile(r"[।!?]|\.(?=\s|$)")
_SPLIT = re.compile(r"[\s,.;:!?।|/\\()\[\]\"'“”‘’\-–—…]+")

# Never subject words: connecting words, common verbs, and plain-meaning words reporters do not slug.
_STOP = frozenset({
    "KE", "KI", "KA", "MEN", "ME", "NE", "KO", "SE", "PAR", "AUR", "HAI", "HAIN", "THA", "THI", "THE", "EK", "YAH",
    "VAH", "IS", "US", "LIE", "TAK", "BHI", "HI", "TO", "VA", "EVAN", "TATHA", "OR", "YA", "SHRI", "SHRIMATI", "DVARA",
    "KAR", "KIYA", "GAYA", "GAI", "HUA", "HUI", "HUE", "RAHA", "RAHI", "RAHE", "NAHIN", "SATH", "BAD",
    *_ENGLISH_STOPWORDS, "WITH", "OK", "SO", "WE", "IT", "BE", "AS",  # build_slug drops these anyway
    "MAMLA", "MAMLE", "MAMLON", "JILA", "KHALI", "MOT", "HONHAR", "PRAKHYAT", "LAKSHAN", "AVEDH", "NOTAH", "HEDLAIN",
    "ENKAR", "KHABAR", "UTSAH", "MANAYA", "SHUBHKAMNAEN", "KAMNA", "UPASTHIT", "SAMBANDH", "BADI", "BARE", "NAYA",
    "NAI", "PURA", "SABHI", "VISHAL", "VISHV", "PRASIDDH", "SURYANAGRI", "ATIRIKT", "DAURE", "DAURA", "LEKAR", "JANE",
})
# A learned word is a never-word when it is common in the text (>= NEVER_MIN_SEEN stories) and reporters slug it
# less than NEVER_RATE of the time.
NEVER_MIN_SEEN, NEVER_RATE = 8, 0.04
# Score of a word: (slugged + PRIOR * WEIGHT) / (seen + WEIGHT); an unknown word scores PRIOR.
PRIOR, WEIGHT = 0.08, 3.0
SENTENCE_WEIGHTS = (1.0, 0.7, 0.5)
RANK_ON, RIDGE = 3000, 1.0  # the ranker is fitted on the latest RANK_ON stories
RECENT_STORIES = 1500  # the "this week" word list is learned from this many of the latest stories
REPORTER_MIN_STORIES = 8  # a reporter needs this many stories before their own habits count
REPORTER_WEIGHT = 3.0  # their rate leans on everyone's rate like this many stories
CANDIDATES = 8  # how many ranked words SubjectPick keeps (for the AI brief)
ACRONYM_BONUS = 1.8

_ACRONYM = re.compile(r"[A-Z]{2,6}")
# A text word is linked to another word reporters slug it as when it is in ASSOC_MIN_SEEN stories, and in at least
# ASSOC_MIN_STORIES of them (ASSOC_MIN_RATE or more) the reporter's slug has that other word.
ASSOC_MIN_SEEN, ASSOC_MIN_STORIES, ASSOC_MIN_RATE = 3, 3, 0.25


def clean_lines(text: str | None, received: date | None = None) -> list[str]:
    """The story's lines without the paperwork, labels, dateline and phone numbers."""
    out = []
    for raw in (text or "").splitlines():
        line = raw.strip().strip('"“”')
        if not line or line.startswith("/") or re.match(r"^(re|fw|fwd)\s*:", line, re.I):
            continue
        if len(line) < 120 and parse_reporter_slug(line, None, received=received) is not None:  # a slug line
            continue
        if (_PHONE_LABEL.match(line) or _FIELD_LABEL.match(line) or _PAPER_LINE.match(line)
                or (_FIELD_NUMBER.match(line) and len(line.split()) <= 4)):
            continue
        if _NOISE.search(line) or (_WHATSAPP.search(line) and _VISUALS.search(line)):
            continue
        if len(line.split()) <= 6 and (_NEWS_FROM.match(line) or (len(line.split()) <= 5 and _BYLINE.match(line)
                                                                  and line.split()[0] in _PLACES)):
            continue
        line = _LABEL_PREFIX.sub("", line)
        line = _DATELINE.sub(_no_dateline, line, count=1)
        line = _NUMBERS.sub(_no_phone, line)
        if len(line.split()) <= 3:  # names, places, "एंकर", "चूरू से संजय प्रजापत"
            continue
        out.append(line)
    return out


def without_paperwork(text: str | None) -> str:
    """The text without the lines that only say who sent it ("रिपोर्टर जयपुर से"), short lines kept: what a slug may
    fall back on when the story has no sentence to pick words from."""
    return "\n".join(line for line in (text or "").splitlines()
                     if not (_PAPER_LINE.match(line) or _PHONE_LABEL.match(line) or _BYLINE.match(line)))


def _no_dateline(m: re.Match) -> str:
    """Drop a one-word dateline, or a two-word one with a district in it; keep anything else as written."""
    if m.group(2) is None or m.group(1) in _PLACES or m.group(2) in _PLACES:
        return ""
    return m.group(0)


def _no_phone(m: re.Match) -> str:
    """A phone number (10+ digits with a run of 5) goes; a date or time (02-12-2026, 10:30 - 11:00) stays."""
    run = m.group(0)
    return " " if sum(c.isdigit() for c in run) >= 10 and re.search(r"\d{5}", run) else run


OPENING_SENTENCES = 8  # how many sentences of the story the words are picked from


def opening(lines: list[str], n: int | None = None) -> list[str]:
    """The first n (OPENING_SENTENCES) sentences of three words or more."""
    return [s.strip() for line in lines for s in _SENTENCE.split(line) if len(s.split()) >= 3][:n or OPENING_SENTENCES]


NAME_LEN, NAME_NEAR = 6, 0.88  # near_names


def words_of(text: str):
    """(as written, LATIN UPPERCASE) for each word; a Hindi word is transliterated."""
    for raw in _SPLIT.split(text or ""):
        if not raw:
            continue
        latin = transliterate(raw) if has_devanagari(raw) else raw
        for word in re.split(r"[^A-Z0-9]+", latin.upper()):
            if word:
                yield raw, word


def stem(word: str) -> str:
    """Plural and oblique endings off, so हंगामा / हंगामे and तस्कर / तस्करों count as one word."""
    for suffix in ("IYON", "ON", "EN", "E", "A", "I", "O"):
        if len(word) - len(suffix) >= 3 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def name_words(*names: str | None) -> frozenset[str]:
    """Words never to pick because the slug already has them elsewhere: district names and codes, the reporter."""
    out = set()
    for name in names:
        for raw, word in words_of(name or ""):
            out.add(word)
            out.add(stem(word))
    return frozenset(out)


def near_names(text: str, *names: str | None) -> frozenset[str]:
    """Words of the text that are the reporter's name spelled another way (ROHTASH for ROHITASH, from रोहताश): a
    byline, never the subject. Only long words, only nearly the same ones."""
    own = [w for name in names for _, w in words_of(name or "") if len(w) >= NAME_LEN]
    if not own:
        return frozenset()
    out = set()
    for word in {w for _, w in words_of(text) if len(w) >= NAME_LEN}:
        if any(word[0] == n[0] and SequenceMatcher(None, word, n).ratio() >= NAME_NEAR for n in own):
            out |= {word, stem(word)}
    return frozenset(out)


def district_words(districts) -> frozenset[str]:
    """All district names (English and Hindi, transliterated), codes and aliases."""
    names = []
    for d in districts:
        names += [d.name, d.name_hi, d.code, " ".join(d.aliases)]
    return name_words(*names)


# ---------------------------------------------------------------- the word list
@dataclass(frozen=True)
class Lexicon:
    seen: dict[str, int] = field(default_factory=dict)  # stem -> stories with it in the text
    slugged: dict[str, int] = field(default_factory=dict)  # stem -> of those, stories whose slug had it
    spelling: dict[str, str] = field(default_factory=dict)  # stem -> the spelling reporters use
    assoc: dict[str, tuple[str, int]] = field(default_factory=dict)  # stem -> (the word reporters slug it as, stories)
    ranker: dict[str, float] = field(default_factory=dict)  # feature weights learned by learn_ranker(); empty = hand rule
    reporters: dict[str, "Lexicon"] = field(default_factory=dict)  # reporter key -> that reporter's own word habits
    recent: "Lexicon | None" = None  # the same learned from the latest stories only: the words in the news this week

    def score(self, s: str) -> float:
        return (self.slugged.get(s, 0) + PRIOR * WEIGHT) / (self.seen.get(s, 0) + WEIGHT)

    def best(self, s: str) -> tuple[float, str | None]:
        """(score, word to write) for a text word: its own score, or the word reporters slug the story as when that
        is surer (हादसा -> ACCIDENT, आग -> FIRE: words reporters write in English or their own way)."""
        own = self.score(s)
        hit = self.assoc.get(s)
        if hit:
            alt = (hit[1] + PRIOR * WEIGHT) / (self.seen.get(s, 0) + WEIGHT)
            if alt > own:
                return alt, hit[0]
        return own, None

    def never(self, s: str) -> bool:
        seen = self.seen.get(s, 0)
        return seen >= NEVER_MIN_SEEN and self.slugged.get(s, 0) / seen < NEVER_RATE

    def to_json(self, learned_from: int) -> dict:
        words = {s: [self.seen[s], self.slugged.get(s, 0), self.spelling.get(s, "")]
                 for s in sorted(self.seen) if self.seen[s] >= 2 or self.slugged.get(s)}
        return {"learned_from": learned_from, "learned_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "words": words, "assoc": {s: [w, n] for s, (w, n) in sorted(self.assoc.items())},
                "ranker": self.ranker,
                "reporters": {k: v.to_json(0) for k, v in sorted(self.reporters.items())},
                "recent": self.recent.to_json(0) if self.recent is not None else None}

    @classmethod
    def from_json(cls, data: dict) -> "Lexicon":
        words = data.get("words") or {}
        assoc = {s: (v[0], int(v[1])) for s, v in (data.get("assoc") or {}).items()}
        return cls({s: int(v[0]) for s, v in words.items()}, {s: int(v[1]) for s, v in words.items() if v[1]},
                   {s: v[2] for s, v in words.items() if v[2]}, assoc,
                   {k: float(v) for k, v in (data.get("ranker") or {}).items()},
                   {k: cls.from_json(v) for k, v in (data.get("reporters") or {}).items()},
                   cls.from_json(data["recent"]) if data.get("recent") else None)


def word_list_path() -> Path:
    """The word list the app reads and `learn-slug-words` writes: SLUG_WORDS_FILE if set, else the shipped one."""
    override = os.environ.get(LEXICON_ENV, "").strip()
    return Path(override) if override else LEXICON_PATH


def lexicon() -> Lexicon:
    """The word list, read again whenever the file changes (no restart after `learn-slug-words`); an empty one
    (every word scores alike) if the file is missing or broken."""
    path = word_list_path()
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        stamp = None
    return _load(str(path), stamp)


@lru_cache(maxsize=4)
def _load(path: str, stamp: int | None) -> Lexicon:
    if stamp is None:
        return Lexicon()
    try:
        return Lexicon.from_json(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, IndexError, KeyError, AttributeError):
        return Lexicon()


# ---------------------------------------------------------------- the ranker
FEATURES = ("bias", "rate", "seen", "first", "second", "pos", "count", "acronym", "latin", "length", "known", "alias",
            "unknown", "before_particle", "after_particle", "short_sentence", "early", "unknown_early", "late",
            "slugged", "after_title", "after_title_unknown", "mine_rate", "mine_seen", "mine_slugged", "mine_none", "week_rate", "week_slugged", "week_none", "third", "later", "sentence_no", "never")
_TITLES = frozenset({"SHRI", "SHRIMATI", "DOKTAR", "DR", "MANTRI", "VIDHAYAK", "SANSAD", "SANSADH", "COLLECTOR", "KALEKTAR",
                     "PRADHAN", "PRAMUKH", "ADHYAKSH", "SARPANCH", "NETA", "MUKHYAMANTRI", "PARSHAD", "MAHAPAUR", "SABHAPATI",
                     "MAHARAJ", "BABA", "SANT", "CHACHA", "THANEDAR", "SHAHID", "SWAMI"})
# Hindi particles: the word in front of one is a noun phrase's head (बायपास पर, हादसे में), the word after one starts a new phrase
_PARTICLES = frozenset({"NE", "KA", "KI", "KE", "ME", "MEN", "PAR", "SE", "KO", "TAK", "KE LIYE", "MEIN"})


def _mine(mine: "Lexicon | None", s: str, base: float) -> list[float]:
    """The reporter's own habit with this word: their rate (leaning on everyone's), how often they had it in a story and
    slugged it; [0, 0, 0, 1] when there is no reporter or they have not had it."""
    seen = mine.seen.get(s, 0) if mine is not None else 0
    if not seen:
        return [0.0, 0.0, 0.0, 1.0]
    sl = mine.slugged.get(s, 0)
    return [math.log((sl + REPORTER_WEIGHT * base) / (seen + REPORTER_WEIGHT)) - math.log(base), math.log1p(seen),
            math.log1p(sl), 0.0]


def _features(lex: Lexicon, s: str, word: str, raw: str, si: int, wi: int, count: int, base: float,
              alias: str | None, before: str = "", after: str = "", n_words: int = 10,
              mine: "Lexicon | None" = None, week: "Lexicon | None" = None) -> list[float]:
    """What says a word will be in the reporter's slug, as numbers (same order as FEATURES). before / after: the
    neighbouring words (Latin uppercase) in the sentence."""
    seen = lex.seen.get(s, 0)
    return [1.0, math.log(base), math.log1p(seen), float(si == 0), float(si == 1), min(wi, 15) / 15, math.log(max(count, 1)),
            float(bool(_ACRONYM.fullmatch(raw))), float(raw.isascii()), min(len(word), 12) / 12,
            float(s in lex.slugged), float(alias is not None), float(seen == 0),
            float(after in _PARTICLES), float(before in _PARTICLES), float(n_words <= 12), float(wi < 4),
            float(seen == 0 and wi < 4), float(n_words - wi <= 3), math.log1p(lex.slugged.get(s, 0)),
            float(before in _TITLES), float(before in _TITLES and seen == 0), *_mine(mine, s, base), *_mine(week, s, base)[:2], _mine(week, s, base)[3],
            float(si == 2), float(si >= 3), min(si, 10) / 10, float(lex.never(s))]


def _rank(weights: dict[str, float], f: list[float]) -> float:
    return sum(weights.get(name, 0.0) * v for name, v in zip(FEATURES, f))


def _labelled(stories, lex: Lexicon, skip: frozenset[str], keys=None):
    """(features, 1 if a reporter's slug has the word else 0) for every candidate word of every story."""
    keys = keys if keys is not None else [None] * len(stories)
    for (text, subject, reporter_name, reporter_slug), key in zip(stories, keys):
        mine = lex.reporters.get(key) if key else None
        week = getattr(lex, "recent", None)
        ref = reporter_words(subject, reporter_name)
        if not ref:
            continue
        lines = clean_lines(hide_slug(text, reporter_slug))
        sentences = opening(lines)
        if not sentences:
            continue
        skip_all = skip | name_words(reporter_name)
        counts = Counter(stem(w) for line in lines for _, w in words_of(line))
        done = set()
        for si, sentence in enumerate(sentences):
            toks = list(words_of(sentence))
            for wi, (raw, word) in enumerate(toks):
                s = stem(word)
                if (s in done or len(word) < 3 or word[0].isdigit() or word in _STOP or s in _STOP
                        or word in skip_all or s in skip_all):
                    continue
                done.add(s)
                base, alias = lex.best(s)
                out = alias or lex.spelling.get(s) or word
                yield (_features(lex, s, word, raw, si, wi, counts[s], base, alias, toks[wi - 1][1] if wi else "",
                                 toks[wi + 1][1] if wi + 1 < len(toks) else "", len(toks), mine, week),
                       int(any(same_word(r, out) or same_word(r, word) for r in ref)))


def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    """Solve a x = b (Gaussian elimination, a is small and positive definite)."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        m[c], m[p] = m[p], m[c]
        for r in range(n):
            if r != c and m[c][c]:
                f = m[r][c] / m[c][c]
                m[r] = [x - f * y for x, y in zip(m[r], m[c])]
    return [m[i][n] / m[i][i] if m[i][i] else 0.0 for i in range(n)]


def learn_ranker(stories, skip: frozenset[str] = frozenset(), weights=None, keys=None, folds: int = 4,
                 rounds: int = 12, ridge: float | None = None, rank_on: int | None = None) -> dict[str, float]:
    """Feature weights (logistic regression, Newton steps) that rank a story's words by how likely the reporter
    slugs them. stories are oldest first. The latest rank_on stories are cut into `folds` blocks in time; each block's
    features come from word lists learned only from the stories BEFORE it, as in real use (tomorrow's stories are
    scored with what was learned up to today), so the weights do not trust the word lists more than they deserve."""
    stories = list(stories)
    ridge = RIDGE if ridge is None else ridge
    rank_on = RANK_ON if rank_on is None else rank_on
    weights = list(weights) if weights is not None else [1] * len(stories)
    n = len(stories)
    first = max(n - rank_on, n // 2)  # never fit on the oldest half: it has little before it to learn from
    edges = [first + (n - first) * k // folds for k in range(folds + 1)]
    rows = []
    for k in range(folds):
        lo, hi = edges[k], edges[k + 1]
        if lo < 50 or hi <= lo:
            continue
        lex, _ = learn(stories[:lo], weights[:lo], keys[:lo] if keys else None, recent=RECENT_STORIES)
        rows += list(_labelled(stories[lo:hi], lex, skip, keys[lo:hi] if keys else None))
    if not rows:
        return {}
    d = len(FEATURES)
    w = [0.0] * d
    for _ in range(rounds):
        grad = [ridge * wj for wj in w]
        hess = [[ridge if i == j else 0.0 for j in range(d)] for i in range(d)]
        for f, y in rows:
            z = sum(a * b for a, b in zip(w, f))
            p = 1 / (1 + math.exp(-max(min(z, 30), -30)))
            wgt = p * (1 - p) + 1e-6
            for i, fi in enumerate(f):
                grad[i] += (p - y) * fi
                if fi:
                    row = hess[i]
                    for j, fj in enumerate(f):
                        row[j] += wgt * fi * fj
        step = _solve(hess, grad)
        w = [wj - sj for wj, sj in zip(w, step)]
        if max(abs(sj) for sj in step) < 1e-4:
            break
    return {name: round(v, 4) for name, v in zip(FEATURES, w)}


# ---------------------------------------------------------------- picking
@dataclass(frozen=True)
class Candidate:
    word: str  # as it would go in the slug
    written: str  # as written in the story
    score: float
    sentence: int  # 0 = the opening sentence
    known: bool  # reporters have put this word in a slug before


@dataclass(frozen=True)
class SubjectPick:
    words: list[str]
    candidates: list[Candidate]  # best first
    sentences: list[str]  # the cleaned opening the words were read from
    story: str = ""  # the whole cleaned story: what a slug word may claim (slug_facts)

    def llm_hint(self) -> dict:
        """What an AI step should start from: the story's opening without the paperwork, the words reporters would
        likely use (with their scores), and the rule pick to keep unless it has a better one."""
        return {"opening": self.sentences,
                "candidates": [{"word": c.word, "written": c.written, "score": round(c.score, 3),
                                "sentence": c.sentence + 1, "reporters_use_it": c.known} for c in self.candidates],
                "rule_pick": self.words,
                "format": "2-3 words, A-Z and 0-9, Hindi in Latin letters as reporters type it; no district, "
                          "reporter name, date or story type (those are in the slug already)"}


def pick(text: str | None, *, skip: frozenset[str] = frozenset(), max_words: int = 3,
         max_chars: int = SUBJECT_MAX_CHARS, received: date | None = None,
         words: Lexicon | None = None, reporter: str | None = None,
         people: frozenset[str] = frozenset()) -> SubjectPick:
    """Subject words for the story text. skip: district_words() | name_words(reporter). people: every reporter's name
    words; a learned swap to one of them (DCP -> RAVIKANT, whose beat it was) or to a skipped word counts only when the
    story has the word itself. Never raises on any text."""
    lex = words if words is not None else lexicon()
    mine = lex.reporters.get(reporter) if reporter else None
    lines = clean_lines(text, received)
    sentences = opening(lines)
    if not sentences:
        return SubjectPick([], [], [])
    counts = Counter(stem(w) for line in lines for _, w in words_of(line))
    story = text or ""  # as it came: clean_lines leaves short lines out
    said = {w for _, word in words_of(story) for w in (word, stem(word))}
    found: dict[str, tuple] = {}
    for si, sentence in enumerate(sentences):
        toks = list(words_of(sentence))
        for wi, (raw, word) in enumerate(toks):
            s = stem(word)
            if (s in found or len(word) < 3 or word[0].isdigit() or word in _STOP or s in _STOP
                    or word in skip or s in skip or (lex.never(s) and not lex.ranker)):
                continue
            base, alias = lex.best(s)
            if alias and (unsaid(alias, story) or (alias in people or alias in skip) and alias not in said):  # a habit, not a translation: गोताखोर is not SHAV when nobody died
                base, alias = lex.score(s), None
            if unsaid(alias or lex.spelling.get(s) or word, story):  # "no deaths": not a word for the slug
                continue
            if lex.ranker:
                score = _rank(lex.ranker, _features(lex, s, word, raw, si, wi, counts[s], base, alias,
                                                    toks[wi - 1][1] if wi else "", toks[wi + 1][1] if wi + 1 < len(toks) else "",
                                                    len(toks), mine, getattr(lex, "recent", None)))
            else:
                if _ACRONYM.fullmatch(raw):  # GST, NHAI, PTI, OBC: reporters keep these as they are
                    base *= ACRONYM_BONUS
                score = base * SENTENCE_WEIGHTS[min(si, len(SENTENCE_WEIGHTS) - 1)] * (1 + 0.15 * math.log(max(counts[s], 1)))
            found[s] = (score, si, wi, alias or lex.spelling.get(s) or word, raw, s in lex.slugged or alias is not None)
    ranked, seen_words = [], set()
    for t in sorted(found.values(), key=lambda t: (-t[0], t[1], t[2])):  # best first, one entry per slug word
        key = _skeleton(t[3])  # PRADHAN and PRDHAN are one word: do not use two of the three places on it
        if t[3] not in seen_words and key not in seen_words:
            seen_words.update((t[3], key))
            ranked.append(t)
    picked = []
    for score, si, wi, word, raw, known in sorted(ranked[:max_words], key=lambda t: (t[1], t[2])):  # text order
        if word in picked:
            continue
        if len("_".join(picked + [word])) > max_chars:
            break
        picked.append(word)
    return SubjectPick(picked, [Candidate(w, raw, sc, si, k) for sc, si, wi, w, raw, k in ranked[:CANDIDATES]], sentences, story)


# ---------------------------------------------------------------- learning from reporters' own slugs
_REF_STOP = frozenset({"KE", "KI", "KA", "ME", "MEIN", "SE", "KO", "NE", "PAR", "AUR", "LIYE", "NEWS", "KHABAR",
                       "ON", "THE", "OF", "IN", "AND", "FOR", "TO", "VO", "SCRIPT", "BREKING", "BREAKING", "SPL",
                       "SPECIAL", "REPORT", "STORY"})


def _skeleton(word: str) -> str:
    w = word.upper().replace("W", "V").replace("PH", "F").replace("Z", "J").replace("Q", "K")
    w = re.sub(r"(?<=[BCDGJKPST])H", "", w)  # aspirates: BH -> B, KH -> K, SH -> S
    w = w[:1] + re.sub(r"[AEIOUY]", "", w[1:])  # vowels carry little: BAITHAK ~ BETHAK
    return re.sub(r"(.)\1+", r"\1", w)


def same_word(a: str, b: str) -> bool:
    """A reporter's spelling and a transliteration of the same word: BAITHAK / BETHAK, BHAIRAW / BHAIRAV."""
    a, b = a.upper(), b.upper()
    if a == b:
        return True
    sa, sb = _skeleton(a), _skeleton(b)
    if len(sa) >= 3 and len(sb) >= 3 and sa == sb:
        return True
    ca, cb = re.sub(r"[AEIOUY]", "", sa), re.sub(r"[AEIOUY]", "", sb)  # a word inside a joined one:
    if (len(ca) >= 4 and ca in cb) or (len(cb) >= 4 and cb in ca):  # MAHILAAARAKSHAN ~ AARAKSHAN
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.8


def reporter_words(subject: str | None, reporter_name: str | None = None) -> list[str]:
    """The subject words of a slug a reporter typed (items.parsed['subject']), minus filler and their name."""
    name = set((reporter_name or "").upper().split())
    return [w for w in re.split(r"[^A-Z0-9]+", (subject or "").upper())
            if len(w) >= 2 and w not in _REF_STOP and w not in name and not w.isdigit()]


def hide_slug(text: str, reporter_slug: str | None) -> str:
    """The story text without the lines that carry the reporter's own slug: what a story without one looks like."""
    key = (reporter_slug or "")[:10].lower()
    return "\n".join(line for line in (text or "").splitlines() if not (key and key in line.lower()))


def learn(stories, weights=None, keys=None, recent: int = 0) -> tuple[Lexicon, int]:
    """stories: (text, slug subject, reporter name, reporter slug). Counts, per word of the cleaned text, how often
    it is there and how often the reporter's slug has it, and the spelling reporters use (at least twice and at
    least half the time, else the transliteration stays)."""
    seen, slugged, spellings, used = Counter(), Counter(), defaultdict(Counter), 0
    co: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))  # stem -> skeleton -> spellings
    stories = list(stories)
    weights = list(weights) if weights is not None else [1] * len(stories)  # a recent story can count for several
    for (text, subject, reporter_name, reporter_slug), w in zip(stories, weights):
        ref = reporter_words(subject, reporter_name)
        if not ref:
            continue
        used += 1
        done = set()
        for line in clean_lines(hide_slug(text, reporter_slug)):
            for _, word in words_of(line):
                s = stem(word)
                if s in done:
                    continue
                done.add(s)
                seen[s] += w
                match = next((r for r in ref if same_word(r, word)), None)
                if match:
                    slugged[s] += w
                    spellings[s][match] += w
                for r in ref:
                    if r != match and len(r) >= 3:
                        co[s][_skeleton(r)][r] += w
    spelling = {}
    for s, counter in spellings.items():
        best, n = counter.most_common(1)[0]
        if n >= 2 and n * 2 >= slugged[s]:
            spelling[s] = best
    assoc = {}
    for s, by_skeleton in co.items():
        if seen[s] < ASSOC_MIN_SEEN:
            continue
        key, spellings_of = max(by_skeleton.items(), key=lambda kv: sum(kv[1].values()))
        n = sum(spellings_of.values())
        if n >= ASSOC_MIN_STORIES and n / seen[s] >= ASSOC_MIN_RATE:
            assoc[s] = (spellings_of.most_common(1)[0][0], n)
    reporters = {}
    if keys is not None:
        groups = defaultdict(list)
        for story, w, key in zip(stories, weights, keys):
            if key:
                groups[key].append((story, w))
        reporters = {k: learn([x for x, _ in g], [w for _, w in g])[0] for k, g in groups.items()
                     if len(g) >= REPORTER_MIN_STORIES}
    week = learn(stories[-recent:])[0] if recent and len(stories) > recent else None
    return Lexicon(dict(seen), dict(slugged), spelling, assoc, reporters=reporters, recent=week), used


def habit_key(address: str | None) -> str | None:
    """The word list's key for one reporter: a short hash of the email address (any case), so the list that is
    kept in git and shipped in the image holds no personal email addresses. None for a blank address."""
    key = (address or "").strip().lower()
    return "h" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16] if "@" in key else None


def reporter_key(lex: Lexicon, *addresses: str | None) -> str | None:
    """The first of the reporter's email addresses (any case) the word list has habits for, else None."""
    for address in addresses:
        key = habit_key(address)
        if key and key in lex.reporters:
            return key
    return None


def evaluate(stories, words: Lexicon, skip: frozenset[str] = frozenset()) -> dict:
    """How often the pick shares a word with the reporter's own slug (that slug hidden from the text).
    stories: (text, subject, reporter name, reporter slug) and optionally the reporter key as a fifth item.
    skip: district_words(), as in real use."""
    n = one = two = 0
    for text, subject, reporter_name, reporter_slug, *rest in stories:
        ref = reporter_words(subject, reporter_name)
        if not ref:
            continue
        got = pick(hide_slug(text, reporter_slug), skip=skip | name_words(reporter_name), words=words,
                   reporter=rest[0] if rest else None).words
        hits = sum(1 for r in ref if any(same_word(r, g) for g in got))
        n, one, two = n + 1, one + (hits > 0), two + (hits >= min(2, len(ref)))
    return {"stories": n, "one_word": one, "two_words": two}
