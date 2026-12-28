"""THE slug builder. Every channel (portal, email, WhatsApp) and the desk go through here.

Format: DDMMYY_CITY_SUBJECT_TYPE_REPORTER, uppercase ASCII and underscores.
    141026_UDR_PARYATAN_SEASON_AV_SUNITA
That is how a slug is BUILT here; one typed by the desk or a reporter may have any form that can name a folder
(slug_error; owner, 22 Dec 2026).
The slug is also the FTP folder name: <FTP_BASE_DIR>/<slug>/. A second story with the same slug shares that
folder; a file name already there gets _2, _3 ...
"""
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone

from app.services.translit import has_devanagari, transliterate

IST = timezone(timedelta(hours=5, minutes=30))
# Same list as app.models.STORY_TYPES (the items check constraint); kept here so this module stays
# free of the database. tests/test_slug.py checks the two match.
STORY_TYPES = ("AV", "AVB", "PKG", "SF", "WT", "PTC", "BYTE", "LIVE", "TEXT", "BRIEF", "121",  # 121 = one to one
               "VO", "VOXPOP", "SPL", "GFX")
TYPES_MAX = 4  # one story can have several, joined in the slug in the order picked: ..._AV_AVB_RAM (owner, 28 Dec 2026)
NO_VISUALS = "NONE"  # a story type of the desk only (models.STORY_TYPES): never written in a slug
SUBJECT_MAX_CHARS = 30
# items.slug and stories.slug are varchar(160) (0021; 96 before). The slug is the FTP folder name and the Octopus title,
# whole: it is never cut to fit (owner, 8 Dec 2026); a longer one is refused and the desk types a shorter one. A house
# slug is some 60 characters, more when it ends with the reporter's full name.
SLUG_MAX = 160

SLUG_RE = re.compile(r"^\d{6}_[A-Z]{2,5}_[A-Z0-9]+(?:_[A-Z0-9]+)*_(?:" + "|".join(STORY_TYPES)
                     + r")_[A-Z0-9]+(?:_\d+)?$", re.ASCII)  # ASCII: \d must not match Devanagari digits

# The same with the reporter's full name at the end; group 1 is the subject
_HOUSE = re.compile(r"\d{6}_[A-Z]{2,5}_([A-Z0-9]+(?:_[A-Z0-9]+)*)_(?:" + "|".join(STORY_TYPES)
                    + r")_[A-Z0-9]+(?:_[A-Z0-9]+){0,5}", re.ASCII)

_FULL_NAME = re.compile(r"[A-Za-z]+(?:_[A-Za-z]+)+", re.ASCII)

_SAFE = re.compile(r"[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*", re.ASCII)
_RESERVED = re.compile(r"CON|PRN|AUX|NUL|(?:COM|LPT)\d", re.I | re.A)  # Windows cannot make a folder of these names
SLUG_MIN = 3

# Words that carry no subject. Hindi ones are removed before transliteration.
_HINDI_STOPWORDS = {
    "में", "की", "का", "के", "से", "को", "ने", "पर", "और", "है", "हैं", "था", "थी", "थे", "एक", "यह", "वह",
    "इस", "उस", "लिए", "तक", "भी", "ही", "तो", "गया", "गई", "गए", "हुआ", "हुई", "हुए", "कर", "किया", "रहा",
    "रही", "रहे", "साथ", "बाद", "द्वारा", "नहीं", "जा", "हो",
}
_ENGLISH_STOPWORDS = {"THE", "A", "AN", "OF", "IN", "ON", "AT", "TO", "FOR", "AND", "IS", "ARE", "WITH", "BY", "FROM"}


class SlugError(ValueError):
    """Raised when a slug cannot be built; the message is shown to the desk as is."""


def code(value: str | None) -> str:
    """Uppercase letters and digits only: ' udr ' -> 'UDR'."""
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def subject_words(text: str, max_words: int = 3) -> list[str]:
    """Keywords for the SUBJECT part, from English text or a Hindi headline."""
    words = []
    text = unicodedata.normalize("NFKC", text or "")  # full-width ＦＵＬＬ -> FULL
    for raw in re.split(r"[\s,.;:!?।|/\\()\[\]\"'“”‘’\-–—]+", text):
        if not raw:
            continue
        if has_devanagari(raw):
            if raw in _HINDI_STOPWORDS:
                continue
            raw = transliterate(raw)
        for word in re.split(r"[^A-Z0-9]+", raw.upper()):
            if word and word not in _ENGLISH_STOPWORDS:
                words.append(word)
    picked: list[str] = []
    for word in words:
        if len(picked) == max_words:
            break
        if not picked and len(word) > SUBJECT_MAX_CHARS:  # one huge first word: keep its start, not nothing
            word = word[:SUBJECT_MAX_CHARS]
        if len("_".join(picked + [word])) > SUBJECT_MAX_CHARS:
            break
        picked.append(word)
    return picked


def date_part(received_at: datetime) -> str:
    if received_at.tzinfo is None:
        received_at = received_at.replace(tzinfo=timezone.utc)
    return received_at.astimezone(IST).strftime("%d%m%y")


def story_types(value: str | None) -> str | None:
    """The story's type as it is kept and written: "AV", "AV_AVB", "NONE"; None when a part is not a type, is there twice,
    or there are more than TYPES_MAX."""
    parts = (value or "").strip().upper().split("_")
    if parts == [NO_VISUALS]:
        return NO_VISUALS
    ok = len(parts) <= TYPES_MAX and len(set(parts)) == len(parts) and all(p in STORY_TYPES for p in parts)
    return "_".join(parts) if ok else None


def build_slug(received_at: datetime, city_code: str | None, subject: str, story_type: str | None,
               reporter_code: str | None, max_words: int = 3) -> str:
    city = code(city_code)
    # A full name keeps its _ (SUBHASH_TRIVEDI); anything else is one code
    reporter = reporter_code.upper() if _FULL_NAME.fullmatch(reporter_code or "") else code(reporter_code)
    kind = story_types(story_type)
    words = subject_words(subject, max_words)
    if kind == NO_VISUALS:  # the desk chose No Visuals: no AV or any other type in the slug (owner, 26 Dec 2026)
        kind = ""
    elif kind is None:
        raise SlugError(f"Story type must be one of {', '.join(STORY_TYPES)}.")
    if not words:
        raise SlugError("Add subject keywords: nothing usable in the headline.")
    # A city or a reporter code we do not have is left out: the slug still works (owner, 22 Dec 2026)
    slug = "_".join(part for part in (date_part(received_at), city, *words, kind, reporter) if part)
    error = slug_error(slug)
    if error:
        raise SlugError(error)
    return slug


_DATED = re.compile(r"(?<!\d)(?:0[1-9]|[12]\d|3[01])(?:0[1-9]|1[0-2])(?:20)?\d\d(?!\d)|"
                    r"(?<!\d)(?:0?[1-9]|[12]\d|3[01])_(?:0?[1-9]|1[0-2])_(?:20)?\d\d(?!\d)|"
                    r"(?<!\d)\d{1,2}_?(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(?:_|\d|$)", re.I)


def slug_day(slug: str | None) -> date | None:
    """The day a slug starts with (251226_...), None when it does not start with one."""
    m = re.match(r"(\d\d)(\d\d)(?:20)?(\d\d)(?!\d)", slug or "", re.ASCII)
    try:
        return date(2000 + int(m[3]), int(m[2]), int(m[1])) if m else None
    except ValueError:
        return None


def dated(slug: str, day: str) -> str:
    """The folder name outside a day folder: the slug, with the story's day (DDMMYY) in front when it has no date of its
    own, so the same words on another day are another folder (owner, 22 Dec 2026)."""
    return slug if _DATED.search(slug) else f"{day}_{slug}"


def renamed_folder(old: str, slug: str, day: str) -> str:
    """The folder a story moves to with a new slug: in the same place, and with its day when the old name had one put in
    front or no day folder is above it (dated)."""
    above, _, _ = old.rpartition("/")
    in_day_folder = bool(re.match(r"(?:\d{1,2}|\d{6})(?!\d)", above.rpartition("/")[2]))
    return f"{above}/{slug if in_day_folder else dated(slug, day)}"


def slug_error(slug: str) -> str | None:
    """Why this cannot be a slug, None when it can. Any form will do that can name a folder: Octopus takes any title, and
    reporters write their own forms (owner, 22 Dec 2026)."""
    if not slug:
        return "Slug is required."
    # fullmatch, not match: "$" also matches before a trailing newline, which would break the FTP commands
    if not isinstance(slug, str) or not _SAFE.fullmatch(slug):
        return "A slug may have only English letters, numbers and _."
    if len(slug) < SLUG_MIN or _RESERVED.fullmatch(slug):
        return "This slug is too short to name a folder. Add a word or two."
    if len(slug) > SLUG_MAX:
        return f"Slug is {len(slug)} characters; at most {SLUG_MAX}. Use fewer words."
    return None


def house_words(slug: str | None, story_type: str | None = None) -> str:
    """The subject words of a slug in our own form ("PARYATAN SEASON"), "" for any other form.
    story_type: the type the slug was made with; of several (AV_AVB) only the last is not read as a subject word."""
    found = _HOUSE.fullmatch(slug or "")
    if not found:
        return ""
    words, before = found[1].split("_"), (story_type or "").upper().split("_")[:-1]
    if before and len(words) > len(before) and words[-len(before):] == before:
        words = words[:-len(before)]
    return " ".join(words)


# Who a slug is by: the reporter's name as the reporters sign themselves (owner, 26 Dec 2026)
_TITLES = {"DR", "MR", "MRS", "MS", "SHRI", "SMT", "ADV", "PROF", "KAVI", "REPORTER", "JOURNALIST", "PATRAKAR",
           "MD", "MOHD", "PT", "SH"}
_HINDI_TITLES = re.compile(r"^(?:\s*(?:डॉ|डॉ|डा|श्रीमती|श्री|सुश्री|पंडित|पं|कवि|एडवोकेट|पत्रकार|रिपोर्टर)(?:\.|\s)\s*)+")
_NAME_WORDS_MAX = 6  # as many as _HOUSE reads back
_OUTLET = {"NEWS", "KHABAR", "EXPRESS", "MEDIA", "VIEWS", "TV", "SAMACHAR", "TIMES", "PATRIKA", "CHANNEL"}


def _name_words(name: str | None) -> list[str]:
    """SUBHASH TRIVEDI of "Dr. Subhash Trivedi Trivedi पत्रकार": English letters only (never a phone number), no titles,
    no word twice. A name that starts in Hindi is written in English letters."""
    text = _HINDI_TITLES.sub("", unicodedata.normalize("NFKC", name or ""))
    if (first := re.search(r"[^\W\d_]", text)) and has_devanagari(first[0]):
        text = transliterate(text)
    words = re.findall(r"[A-Z]+", text.upper())
    while words and (len(words[0]) < 2 or (words[0] in _TITLES and len(words) > 1)):
        words.pop(0)
    return list(dict.fromkeys(words))[:_NAME_WORDS_MAX]


def _signature(name: str | None, reporter_code: str | None) -> list[str]:
    """The words a reporter can be named with. An outlet ("News Pratapgarh", whose reporter signs SANJAY) has its code."""
    words = _name_words(name)
    at = next((i for i, w in enumerate(words) if w in _OUTLET), None)
    if at is not None:
        words = words[:at] if at and words[0] == code(reporter_code) else []
    return words or [w for w in [code(reporter_code)] if w]


def reporter_in_slug(name: str | None, reporter_code: str | None, others: list[tuple[str | None, str | None]]) -> str | None:
    """How a slug names its reporter: the first name, or the full name when another reporter has the same first name.
    others: (name, code) of the other active reporters."""
    words = _signature(name, reporter_code)
    if not words:
        return None
    shared = any(theirs[:1] == words[:1] for theirs in (_signature(*o) for o in others))
    return "_".join(words) if shared else words[0]
