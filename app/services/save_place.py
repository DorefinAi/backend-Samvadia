"""Where an approved story's own files are saved: the district's folder for its date, named the way that district
already names its folders on the newsroom FTP (owner, 3 Dec 2026).

Surveyed on the live FTP: most districts keep <District>/<Month>/<Day>/<SLUG> (Jaipur DEC/031226, Didwana-Kuchaman
DEC_2026/03_DEC, Jodhpur DECEMBER 2026/03 DEC, Jhalawad DECEMBER -2026/3-12-26, Pratapgarh Dec 26/03), some with a year
folder above the month (Bikaner 2026/DECEMBER/031226), some put the story folder straight into the month (Bhilwara
DEC/031226_BHL 4_...), Jaipur Rural sorts by tehsil (December/CHOMU(JAIPUR)/...).

    place()   reads the district's folders (the same date reader the footage search uses, footage.folder_roles) and
              returns the folder for the story:
                the day folder for the date when it exists;
                else a new day folder in the month for the date, named like that month's other day folders;
                else a new month folder (named like the district's latest month folder) and a day folder in it;
                straight into the month when the district keeps no day folders there (Bhilwara, Barmer);
                Jaipur Rural style (tehsil folders in the month): the tehsil the slug names, else Vartamaan_DND.
              A day folder with a wrong date in its name (Alwar's 031126 for 3 Dec) is not used: the right one is made.
    like()    renames an example folder for another date, keeping its separators, letter case and spelling style.
"""
import posixpath
import re
from dataclasses import dataclass
from datetime import date

from app.services import ftp
from app.services.footage import Lister, _month_of, folder_roles

MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")
_TOKEN = re.compile(r"[A-Za-z]+|\d+")


@dataclass
class Place:
    folder: str  # the story's folder: <...>/<SLUG>
    how: str  # day | new_day | new_month | month | tehsil | fallback


def _case(example: str, text: str) -> str:
    if example.isupper():
        return text.upper()
    if example.islower():
        return text.lower()
    return text.capitalize()


def like(example: str, was: date, want: date) -> str | None:
    """`example` (a folder named for date `was`) renamed for `want`: every token that stood for the day, month or year
    is replaced in the same style (padding, two or four digits, month abbreviated or full, letter case); everything
    else is kept. None when the example says nothing about a date."""
    parts = _TOKEN.split(example)
    tokens = _TOKEN.findall(example)
    used: set[str] = set()
    out = []
    for tok in tokens:
        new = tok
        if tok.isdigit():
            n = int(tok)
            if "day" not in used and n == was.day and len(tok) <= 2:
                new, kind = (f"{want.day:02d}" if len(tok) == 2 else str(want.day)), "day"
            elif "month" not in used and n == was.month and len(tok) <= 2:
                new, kind = (f"{want.month:02d}" if len(tok) == 2 else str(want.month)), "month"
            elif "year" not in used and len(tok) == 4 and n == was.year:
                new, kind = str(want.year), "year"
            elif "year" not in used and len(tok) == 2 and n == was.year % 100:
                new, kind = f"{want.year % 100:02d}", "year"
            elif len(tok) in (6, 8) and "day" not in used:  # 031226 / 03122026 in one token
                y = f"{want.year % 100:02d}" if len(tok) == 6 else str(want.year)
                new, kind = f"{want.day:02d}{want.month:02d}{y}", "day"
                used.update(("month", "year"))
            else:
                kind = None
            if kind:
                used.add(kind)
        else:
            low = tok.lower()
            if "month" not in used and _month_of(low) == was.month:  # also DES, Novmbar
                name = MONTHS[want.month - 1]
                new = _case(tok, name[:3] if len(low) == 3 else name)
                used.add("month")
        out.append(new)
    if not used:
        return None
    return "".join(p + t for p, t in zip(parts, out)) + parts[-1]


def _entries(lister: Lister, path: str) -> list[ftp.Entry]:
    return [e for e in lister.entries(path) if e.is_dir]


def _months(lister: Lister, root: str) -> list[tuple[date, str]]:
    """[(first day of month, path)] for every month folder of a district, through a year folder when there is one."""
    found: list[tuple[date, str]] = []
    for e in _entries(lister, root):
        roles = folder_roles(e.name)
        path = posixpath.join(root, e.name)
        for r in roles:
            if r.kind == "year":
                for m in _entries(lister, path):
                    for rr in folder_roles(m.name):
                        if rr.kind == "month" and (rr.year in (None, r.year)):
                            found.append((date(r.year, rr.month, 1), posixpath.join(path, m.name)))
            elif r.kind == "month" and r.year:
                found.append((date(r.year, r.month, 1), path))
            elif r.kind == "month":
                found.append((None, path))  # a month without a year: placed later
    return found


def _month_for(lister: Lister, root: str, want: date) -> tuple[str | None, tuple[date, str] | None]:
    """(the month folder for `want`, the district's latest month folder before it as (month, path))."""
    exact, before = None, None
    for when, path in _months(lister, root):
        if when is None:  # "DEC": this year's
            roles = [r for r in folder_roles(posixpath.basename(path)) if r.kind == "month"]
            if not roles:
                continue
            when = date(want.year if roles[0].month <= want.month else want.year - 1, roles[0].month, 1)
        if (when.year, when.month) == (want.year, want.month):
            exact = exact or path
        elif when < date(want.year, want.month, 1) and (before is None or when > before[0]):
            before = (when, path)
    return exact, before


def _days(lister: Lister, month_path: str, month: date) -> list[tuple[date, str]]:
    out = []
    for e in _entries(lister, month_path):
        for r in folder_roles(e.name):
            if r.kind != "day":
                continue
            if (r.month or month.month) != month.month or (r.year or month.year) != month.year:
                continue  # 031126 inside DEC: a typo, not a December day
            try:
                out.append((date(month.year, month.month, r.day), e.name))
            except ValueError:
                continue
            break
    return out


def _story_like(name: str) -> bool:
    """A story folder (031226_BHL 4_PRADHAN_AV_ANIL), not a date folder."""
    return bool(re.match(r"\d{4,8}[_\- ]", name)) and not folder_roles(name)


def _tehsils(lister: Lister, month_path: str) -> list[str]:
    return [e.name for e in _entries(lister, month_path) if not re.search(r"\d", e.name) and not folder_roles(e.name)]


def place(lister: Lister, district_folder: str | None, want: date, slug: str, slug_words: str = "",
          fallback_root: str = "/Vartamaan_DND") -> Place:
    """The folder for an approved story's files (see the module text). district_folder: the district's top folder on
    the FTP (Location.ftp_folder), None when the district is unknown. slug_words: the slug and city, to find a tehsil."""
    if not district_folder:
        return Place(posixpath.join(fallback_root, slug), "fallback")
    root = "/" + district_folder.strip("/")
    month_path, before = _month_for(lister, root, date(want.year, want.month, 1))
    created_month = False
    if month_path is None:
        if before is None:  # nothing to copy a style from
            month_path = posixpath.join(root, want.strftime("%b").upper())
        else:
            name = like(posixpath.basename(before[1]), before[0], date(want.year, want.month, 1))
            month_path = posixpath.join(posixpath.dirname(before[1]), name or want.strftime("%b").upper())
        created_month = True
    month_of = date(want.year, want.month, 1)
    days = [] if created_month else _days(lister, month_path, month_of)
    for d, name in days:
        if d == want:
            return Place(posixpath.join(month_path, name, slug), "day")
    if not created_month and not days:
        names = [e.name for e in _entries(lister, month_path)]
        tehsils = _tehsils(lister, month_path)
        if tehsils and len(tehsils) >= len(names) / 2:  # Jaipur Rural: sorted by tehsil
            words = re.sub(r"[^a-z]", " ", slug_words.lower()).split()
            for t in tehsils:
                key = re.sub(r"\(.*?\)|[^a-z]", "", t.lower())
                if key and any(w == key or (len(w) >= 4 and key.startswith(w)) for w in words):
                    return Place(posixpath.join(month_path, t, slug), "tehsil")
            return Place(posixpath.join(fallback_root, slug), "fallback")
        if any(_story_like(n) for n in names):  # Bhilwara, Barmer: stories straight in the month
            return Place(posixpath.join(month_path, slug), "month")
    # a new day folder, named like the newest day folder of this month (or of the month before)
    example = max(days) if days else None
    if example is None and before is not None:
        prev = _days(lister, before[1], before[0])
        example = max(prev) if prev else None
    day_name = (like(example[1], example[0], want) if example else None) or want.strftime("%d%m%y")
    return Place(posixpath.join(month_path, day_name, slug), "new_month" if created_month else "new_day")
