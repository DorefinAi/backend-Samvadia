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
                Jaipur Rural style (tehsil folders in the month): the tehsil the slug names, else Vartamaan_DND;
                  a new month of such a district keeps the tehsil layout.
              A day folder with a wrong date in its name (Alwar's 031126 for 3 Dec) is not used: the right one is made.
              Checked against the live FTP's folders of 28 Nov - 7 Dec 2026 (7 Dec 2026):
                Jhunjhunu keeps everything one level down, in a folder named like the district (Jhunjhunu/Jhunjhunu/2026);
                a new month in a district with year folders goes into the new year's folder (2026 -> 2027), made
                  when missing;
                a new day folder takes the style most of that month's day folders have (Ajmer: 071226, not 07 Dec).
    like()    renames an example folder for another date, keeping its separators, letter case and spelling style.
"""
import logging
import posixpath
import re
from dataclasses import dataclass
from datetime import date

from app.services import ftp
from app.services.footage import Lister, _month_of, folder_roles
from app.services.slug import dated

log = logging.getLogger("save_place")

MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")
_TOKEN = re.compile(r"[A-Za-z]+|\d+")


@dataclass
class Place:
    folder: str  # the story's folder: <...>/<SLUG>
    how: str  # day | new_day | new_month | month | tehsil | place | fallback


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


# Folder names that are not places, seen or likely inside a month folder
_NOT_TEHSILS = {"video", "videos", "photo", "photos", "pic", "pics", "byte", "bytes", "visual", "visuals", "newfolder",
                "misc", "other", "others", "old", "new", "temp", "feed", "script", "scripts", "story", "stories"}


def _tehsils(lister: Lister, month_path: str) -> list[str]:
    return [e.name for e in _entries(lister, month_path) if not re.search(r"\d", e.name) and not folder_roles(e.name)
            and _letters(e.name) not in _NOT_TEHSILS]


def _letters(name: str) -> str:
    return re.sub(r"[^a-z]", "", name.lower())


def _district_root(lister: Lister, root: str) -> str:
    """Jhunjhunu keeps its folders one level down, in a folder named like the district (/Jhunjhunu/Jhunjhunu/2026):
    that inner folder is the district's root when the top folder holds no year or month folder of its own."""
    for _ in range(2):  # never deeper than that
        entries = _entries(lister, root)
        if any(r.kind in ("year", "month") for e in entries for r in folder_roles(e.name)):
            return root
        inner = [e.name for e in entries if _letters(e.name) and _letters(e.name) == _letters(posixpath.basename(root))]
        if not inner:
            return root
        root = posixpath.join(root, inner[0])
    return root


def _year_parent(lister: Lister, month_path: str, was: date, want: date) -> str:
    """The folder a new month goes in. The example month's own parent, unless that parent is a year folder of another
    year (Bikaner 2026/DECEMBER -> January goes in 2027/): then the district's folder for the wanted year, existing or
    named like the old one."""
    parent = posixpath.dirname(month_path)
    years = [r.year for r in folder_roles(posixpath.basename(parent)) if r.kind == "year"]
    if not years or years[0] == want.year:
        return parent
    grand = posixpath.dirname(parent)
    for e in _entries(lister, grand):
        if any(r.kind == "year" and r.year == want.year for r in folder_roles(e.name)):
            return posixpath.join(grand, e.name)
    name = like(posixpath.basename(parent), date(was.year, 1, 1), date(want.year, 1, 1)) or str(want.year)
    return posixpath.join(grand, name)


def _shape(name: str) -> str:
    """The look of a day folder's name: 071226 -> 999999, 07 Dec -> 99 a."""
    return re.sub(r"[A-Za-z]+", "a", re.sub(r"\d", "9", name))


def _usual_day(days: list[tuple[date, str]]) -> tuple[date, str] | None:
    """The newest day folder in the style most of them have (Ajmer's December: 011226 ... 061226 with a few 03 Dec,
    5-Dec among them: a new day is 081226). A tie goes to the newest one's style."""
    if not days:
        return None
    counts: dict[str, int] = {}
    for _, name in days:
        counts[_shape(name)] = counts.get(_shape(name), 0) + 1
    newest = max(days)
    best = max(counts, key=lambda k: (counts[k], k == _shape(newest[1])))
    return max(d for d in days if _shape(d[1]) == best)


def _by_tehsil(lister: Lister, month_path: str) -> list[str] | None:
    """The month's tehsil folders when the district sorts by tehsil (Jaipur Rural), else None."""
    names = [e.name for e in _entries(lister, month_path)]
    if any(r.kind == "day" for n in names for r in folder_roles(n)):  # any day folder, whatever date it names
        return None
    tehsils = _tehsils(lister, month_path)
    if tehsils and len(tehsils) >= len(names) / 2:
        return tehsils
    return None


def _picked(tehsils: list[str], wanted: str | None) -> str | None:
    """The tehsil folder the desk picked, spelled as on the drive; None when it is not one of them."""
    if not wanted:
        return None
    return next((t for t in tehsils if t.casefold() == wanted.casefold()), None)


def tehsils(lister: Lister, district_folder: str, want: date) -> list[str] | None:
    """The tehsil folders a story of this day can be saved in, when the district is sorted by tehsil (Jaipur Rural): the
    month's own, or the month before's when the month is not there yet. None for any other district."""
    top = "/" + district_folder.strip("/")
    name = posixpath.basename(top).casefold()
    if not any(e.name.casefold() == name for e in _entries(lister, posixpath.dirname(top))):
        return None
    root = _district_root(lister, top)
    month_path, before = _month_for(lister, root, date(want.year, want.month, 1))
    path = month_path or (before[1] if before else None)
    return _by_tehsil(lister, path) if path else None


def tehsil_name(folder: str) -> str:
    """How the desk shows a tehsil folder: CHOMU(JAIPUR) -> Chomu, shahpura jaipur -> Shahpura Jaipur."""
    return re.sub(r"\s*\(.*?\)?\s*$", "", folder).strip().title() or folder


def _tehsil_for(tehsils: list[str], slug_words: str) -> str | None:
    words = re.sub(r"[^a-z]", " ", slug_words.lower()).split()
    for t in tehsils:
        key = re.sub(r"\(.*?\)|[^a-z]", "", t.lower())
        if key and any(w == key or (len(w) >= 4 and key.startswith(w)) for w in words):
            return t
    return None


def refusal(item, location, day: date, sub: str | None = None) -> str | None:
    """Why this story's files cannot be saved in this district's own folder, in words for the desk; None when they can
    (SAVE_IN_DISTRICTS_ONLY, asked at Approve). A drive that is away is no refusal: the save waits for it."""
    from app.services import ftp

    if location is None or not location.ftp_folder:
        return "Pick the story's district: its files are saved only in a district's folder."
    top = ftp._write_root_for(location.ftp_folder)
    if top is None:
        return f"The {location.name} folder's name cannot be used. Pick another district."
    try:
        remote = ftp.connect()
    except Exception as e:  # noqa: BLE001  the save itself waits for the drive and tells the desk
        log.warning("slug %s: folder not checked before Approve: %s", item.slug, e)
        return None
    try:
        words = " ".join(x for x in (item.reporter_slug, item.slug, (item.parsed or {}).get("city_token")) if x)
        spot = place(Lister(remote), top[1:], day, item.slug, slug_words=words, sub=sub)
    except ftp.DriveUnreachable:
        return None
    except Exception:  # noqa: BLE001  logged; the desk can still send the story to another district
        log.exception("slug %s: the %s folder could not be read", item.slug, location.name)
        return f"The {location.name} folder could not be read. Pick another district, or try again."
    finally:
        remote.close()
    if spot.how != "fallback":
        return None
    if sub:
        return f"The folder {sub} is not in {location.name} on the newsroom drive. Pick another place."
    return (f"No folder for this story in {location.name}: it is missing, or it is sorted by tehsil and the slug names none "
            "of them. Pick the tehsil in Place, put it in the slug, or pick another district.")


def _in_place(lister: Lister, root: str, want: date, slug: str, alone: str) -> Place:
    """Inside a place's own folder, the way that place keeps it (Jhunjhunu, 24 Dec 2026): a day folder where it has a folder
    for the month (udaipurwati/DEC/241226), else the story's folder straight in the year (NAWALAGARH/2026/<slug>) or in
    the place itself (CHIRAWA/<slug>). No new month or year folder is made: these places hardly use them."""
    month_of = date(want.year, want.month, 1)
    month_path, _ = _month_for(lister, root, month_of)
    if month_path:
        days = _days(lister, month_path, month_of)
        same = next((name for d, name in days if d == want), None)
        if same:
            return Place(posixpath.join(month_path, same, slug), "day")
        example = _usual_day(days)
        if example is None and any(_story_like(e.name) for e in _entries(lister, month_path)):
            return Place(posixpath.join(month_path, alone), "month")
        day_name = (like(example[1], example[0], want) if example else None) or want.strftime("%d%m%y")
        return Place(posixpath.join(month_path, day_name, slug), "new_day")
    for e in _entries(lister, root):
        if any(r.kind == "year" and r.year == want.year for r in folder_roles(e.name)):
            return Place(posixpath.join(root, e.name, alone), "place")
    return Place(posixpath.join(root, alone), "place")


def place(lister: Lister, district_folder: str | None, want: date, slug: str, slug_words: str = "",
          fallback_root: str = "/Vartamaan_DND", sub: str | None = None) -> Place:
    """The folder for an approved story's files (see the module text). district_folder: the district's top folder on
    the FTP (Location.ftp_folder), None when the district is unknown. slug_words: the slug and city, to find a tehsil.
    sub: a place's folder inside the district's (Jhunjhunu/CHIRAWA), picked by the desk; in a district sorted by tehsil
    (Jaipur Rural) it may be one of the month's tehsil folders instead (CHOMU(JAIPUR), picked in the desk's Place list,
    26 Dec 2026): it comes before the tehsil the slug names."""
    alone = dated(slug, want.strftime("%d%m%y"))  # its folder's name where no day folder is above it
    if not district_folder:
        return Place(posixpath.join(fallback_root, alone), "fallback")
    top = "/" + district_folder.strip("/")
    # Letter case aside, as on the newsroom's Windows FTP (JHALAWAD in the table, Jhalawad on the server). The path keeps
    # the table's spelling, which the upload's write root comes from too; the server takes either.
    name = posixpath.basename(top).casefold()
    if not any(e.name.casefold() == name for e in _entries(lister, posixpath.dirname(top))):
        # a district folder name that is not on the FTP (a typo, a renamed folder): never make a new top folder there
        log.warning("district folder %r is not on the FTP; slug %s goes to %s", district_folder, slug, fallback_root)
        return Place(posixpath.join(fallback_root, alone), "fallback")
    tehsil_pick = None
    if sub:
        found = next((e.name for e in _entries(lister, top) if e.name.casefold() == sub.casefold()), None)
        if found is not None:
            return _in_place(lister, posixpath.join(top, found), want, slug, alone)
        tehsil_pick = sub  # not a place of the district's own: a tehsil folder, if the district is sorted by tehsil
    root = _district_root(lister, top)
    month_of = date(want.year, want.month, 1)
    month_path, before = _month_for(lister, root, month_of)
    created_month = False
    if month_path is None:
        if before is None:  # nothing to copy a style from
            month_path = posixpath.join(root, want.strftime("%b").upper())
        else:
            name = like(posixpath.basename(before[1]), before[0], month_of)
            parent = _year_parent(lister, before[1], before[0], want)
            month_path = posixpath.join(parent, name or want.strftime("%b").upper())
            tehsils = _by_tehsil(lister, before[1])
            if tehsils is not None:  # Jaipur Rural's new month: still by tehsil
                t = _picked(tehsils, tehsil_pick) or (None if tehsil_pick else _tehsil_for(tehsils, slug_words))
                if t:
                    return Place(posixpath.join(month_path, t, alone), "tehsil")
                return Place(posixpath.join(fallback_root, alone), "fallback")
        created_month = True
    days = [] if created_month else _days(lister, month_path, month_of)
    if tehsil_pick and (created_month or days or _by_tehsil(lister, month_path) is None):
        # the district is not sorted by tehsil, and the pick is not one of its places
        log.warning("place folder %r is not in %s; slug %s", tehsil_pick, top, slug)
        return Place(posixpath.join(fallback_root, alone), "fallback")
    for d, name in days:
        if d == want:
            return Place(posixpath.join(month_path, name, slug), "day")
    if not created_month and not days:
        tehsils = _by_tehsil(lister, month_path)
        if tehsils is not None:  # Jaipur Rural: sorted by tehsil
            t = _picked(tehsils, tehsil_pick) or (None if tehsil_pick else _tehsil_for(tehsils, slug_words))
            if t:
                return Place(posixpath.join(month_path, t, alone), "tehsil")
            return Place(posixpath.join(fallback_root, alone), "fallback")
        if any(_story_like(e.name) for e in _entries(lister, month_path)):  # Bhilwara, Barmer: straight in the month
            return Place(posixpath.join(month_path, alone), "month")
    # a new day folder, in the usual style of this month's day folders (or of the month before)
    example = _usual_day(days)
    if example is None and before is not None:
        example = _usual_day(_days(lister, before[1], before[0]))
    day_name = (like(example[1], example[0], want) if example else None) or want.strftime("%d%m%y")
    return Place(posixpath.join(month_path, day_name, slug), "new_month" if created_month else "new_day")
