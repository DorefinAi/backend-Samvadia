"""The SUBJECT words of a house slug, picked from the story text the way reporters pick them.

Used when a story has no slug the reporter typed (WhatsApp, mostly). The old rule took the first three words of the
text, which on WhatsApp gives ENKAR_..., the reporter's name or the district. This one:

1. drops the paperwork: slug and label lines (रिपोर्टर-, लोकेशन-, दिनांक-, मोबाइल, नोट, Visuals ...), lines of three
   words or fewer (names, places), labels in front (एंकर-, हैडर:, वीओ-), the dateline (ब्यावर।) and phone numbers;
2. reads only the first three sentences, the first counting most (reporters take their slug words from the
   opening line four times out of five);
3. never takes district names, the reporter's name, numbers, connecting words or verbs, nor a word reporters
   almost never put in a slug although it is common in the text (पुलिस, जिले, बताया ...);
4. ranks the rest by how often reporters do put that word in their slug when it is in the text (हंगामा, आग,
   तस्करी, पदभार, प्रधान ...), with a small bonus for a word that comes up again further down;
5. keeps the top three in text order, in the spelling reporters use (बैठक -> BAITHAK).

The word statistics (slug_words.json) are learned from stories whose reporters typed a slug:
`python -m app.cli learn-slug-words`. Rebuild it as more mail comes in; a word not in it scores in the middle,
so new names and places still come through.

SubjectPick.llm_hint() is the brief for a later AI step: the cleaned opening, the ranked words and the pick.
"""
from __future__ import annotations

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
PRIOR, WEIGHT = 0.12, 3.0
SENTENCE_WEIGHTS = (1.0, 0.7, 0.5)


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
        line = _LABEL_PREFIX.sub("", line)
        line = _DATELINE.sub(_no_dateline, line, count=1)
        line = _NUMBERS.sub(_no_phone, line)
        if len(line.split()) <= 3:  # names, places, "एंकर", "चूरू से संजय प्रजापत"
            continue
        out.append(line)
    return out


def _no_dateline(m: re.Match) -> str:
    """Drop a one-word dateline, or a two-word one with a district in it; keep anything else as written."""
    if m.group(2) is None or m.group(1) in _PLACES or m.group(2) in _PLACES:
        return ""
    return m.group(0)


def _no_phone(m: re.Match) -> str:
    """A phone number (10+ digits with a run of 5) goes; a date or time (02-12-2026, 10:30 - 11:00) stays."""
    run = m.group(0)
    return " " if sum(c.isdigit() for c in run) >= 10 and re.search(r"\d{5}", run) else run


def opening(lines: list[str], n: int = len(SENTENCE_WEIGHTS)) -> list[str]:
    """The first n sentences of three words or more."""
    return [s.strip() for line in lines for s in _SENTENCE.split(line) if len(s.split()) >= 3][:n]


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

    def score(self, s: str) -> float:
        return (self.slugged.get(s, 0) + PRIOR * WEIGHT) / (self.seen.get(s, 0) + WEIGHT)

    def never(self, s: str) -> bool:
        seen = self.seen.get(s, 0)
        return seen >= NEVER_MIN_SEEN and self.slugged.get(s, 0) / seen < NEVER_RATE

    def to_json(self, learned_from: int) -> dict:
        words = {s: [self.seen[s], self.slugged.get(s, 0), self.spelling.get(s, "")]
                 for s in sorted(self.seen) if self.seen[s] >= 2 or self.slugged.get(s)}
        return {"learned_from": learned_from, "learned_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "words": words}

    @classmethod
    def from_json(cls, data: dict) -> "Lexicon":
        words = data.get("words") or {}
        return cls({s: int(v[0]) for s, v in words.items()}, {s: int(v[1]) for s, v in words.items() if v[1]},
                   {s: v[2] for s, v in words.items() if v[2]})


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
         words: Lexicon | None = None) -> SubjectPick:
    """Subject words for the story text. skip: district_words() | name_words(reporter). Never raises on any text."""
    lex = words if words is not None else lexicon()
    lines = clean_lines(text, received)
    sentences = opening(lines)
    if not sentences:
        return SubjectPick([], [], [])
    counts = Counter(stem(w) for line in lines for _, w in words_of(line))
    found: dict[str, tuple] = {}
    for si, sentence in enumerate(sentences):
        for wi, (raw, word) in enumerate(words_of(sentence)):
            s = stem(word)
            if (s in found or len(word) < 3 or word[0].isdigit() or word in _STOP or s in _STOP
                    or word in skip or s in skip or lex.never(s)):
                continue
            score = lex.score(s) * SENTENCE_WEIGHTS[si] * (1 + 0.15 * math.log(max(counts[s], 1)))
            found[s] = (score, si, wi, lex.spelling.get(s) or word, raw, s in lex.slugged)
    ranked = sorted(found.values(), key=lambda t: (-t[0], t[1], t[2]))
    picked = []
    for score, si, wi, word, raw, known in sorted(ranked[:max_words], key=lambda t: (t[1], t[2])):  # text order
        if word in picked:
            continue
        if len("_".join(picked + [word])) > max_chars:
            break
        picked.append(word)
    return SubjectPick(picked, [Candidate(w, raw, sc, si, k) for sc, si, wi, w, raw, k in ranked[:8]], sentences)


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


def learn(stories) -> tuple[Lexicon, int]:
    """stories: (text, slug subject, reporter name, reporter slug). Counts, per word of the cleaned text, how often
    it is there and how often the reporter's slug has it, and the spelling reporters use (at least twice and at
    least half the time, else the transliteration stays)."""
    seen, slugged, spellings, used = Counter(), Counter(), defaultdict(Counter), 0
    for text, subject, reporter_name, reporter_slug in stories:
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
                seen[s] += 1
                match = next((r for r in ref if same_word(r, word)), None)
                if match:
                    slugged[s] += 1
                    spellings[s][match] += 1
    spelling = {}
    for s, counter in spellings.items():
        best, n = counter.most_common(1)[0]
        if n >= 2 and n * 2 >= slugged[s]:
            spelling[s] = best
    return Lexicon(dict(seen), dict(slugged), spelling), used


def evaluate(stories, words: Lexicon, skip: frozenset[str] = frozenset()) -> dict:
    """How often the pick shares a word with the reporter's own slug (that slug hidden from the text).
    skip: district_words(), as in real use."""
    n = one = two = 0
    for text, subject, reporter_name, reporter_slug in stories:
        ref = reporter_words(subject, reporter_name)
        if not ref:
            continue
        got = pick(hide_slug(text, reporter_slug), skip=skip | name_words(reporter_name), words=words).words
        hits = sum(1 for r in ref if any(same_word(r, g) for g in got))
        n, one, two = n + 1, one + (hits > 0), two + (hits >= min(2, len(ref)))
    return {"stories": n, "one_word": one, "two_words": two}
