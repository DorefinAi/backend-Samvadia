"""Find a story's video on the camera ingest drive (owner, 23 Dec 2026). Read-only: this module lists and opens files there
and never writes, renames or deletes one. The video stays where it is; the story keeps a link to it (camera_links).

The ingest team saves camera cards and Live U recordings in day folders, year / month / day, with no district and
almost never a slug:

    2026/DECEMBER/22 DEC/ADVOCATE_BITE_SURAKSHA_KAMALKANT_JI.MXF      one recording
    2026/DECEMBER/21 DEC/CS_SCHOOL_VISIT/00045.MTS                    a card: the folder is one video

So a story is matched on, best first:
    name    the reporter wrote the file's whole name next to the word ingest ("... KAMALKANT_JI के नाम से सेव है")
    slug    the file is named with the story's slug (or the slug and _1, _2 ...)
    named   words of the name stand in the ingest note, but not the whole name ("EMR sash ceremony ke naam se")
    likely  the reporter's name is in the file name and so are the story's words
    maybe   only the reporter, or only the words
Only name and slug attach by themselves, and only when exactly one video fits; the rest are suggestions for the desk.
"""
import logging
import os
import re
import threading
import time
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as Slow
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from app.config import get_settings
from app.services.footage import folder_roles
from app.services.slug import IST
from app.services.slug_subject import words_of

log = logging.getLogger("camera")

VIDEO_SUFFIXES = (".mxf", ".mpg", ".mpeg", ".mp4", ".mov", ".mts", ".m2ts", ".m2t", ".avi", ".mkv")
READ_TIMEOUT = 15  # seconds for one folder listing; a dead share otherwise holds the caller for minutes
DAYS_BEFORE, DAYS_AFTER = 2, 1  # a story is written up to two days after the shoot, or just before the card arrives
MIN_NAME = 10  # letters and digits a whole name needs to count as written in the message
NOTE_BEFORE, NOTE_AFTER = 120, 200
AUTO = ("name", "slug")
LEVELS = ("name", "slug", "named", "likely", "maybe")

# ingest, injest, injust, इंजेस्ट, इंजस्ट, इनजस्ट, इनजेस्ट, इंगेस्ट ...
INGEST = re.compile(r"in+[gj]+[aeiu]+st|इन्?[जग]े?स्ट|इं[जग]े?स्ट", re.I)
# Words that say nothing about which story it is
_NOISE = frozenset("""JI JII G SIR AV AVB AVBB PC PTC BYTE BITE BAIT WT VO LIVE PKG SPL GFX SHOT SHOTS NEWS DND NO CARD JPR JAIPUR
    KA KI KE KO ME MEI MAIN SE NE HAI HE AND OR OF THE IN TO FOR WITH AUR NAAM NAM SAVE FEED NOTE CAMERA KAMERA INGEST
    INJEST INJUST KIYA KIA VISUAL VISUALS WHATSAPP SENT FOLDER MUST""".split())
# What may stand right before a file name in the note; any other Latin word there means the name is longer than the file's
_BEFORE_NAME = frozenset("INGEST INJEST INJUST MEI ME MAIN IN AND OR AUR NOTE FEED THE AS IS".split())


class Unreachable(OSError):
    """The camera drive is not there or does not answer."""


@dataclass(frozen=True)
class Video:
    path: str  # from the drive's top, with /: 2026/DECEMBER/22 DEC/NAME.MXF
    name: str  # NAME.MXF, or the card folder's name
    day: date
    is_dir: bool
    size: int | None  # None for a card folder
    modified: datetime | None

    @property
    def stem(self) -> str:
        return self.name if self.is_dir else os.path.splitext(self.name)[0]


@dataclass(frozen=True)
class Hit:
    video: Video
    level: str  # one of LEVELS
    score: float


def enabled() -> bool:
    return bool(get_settings().camera_drive_dir.strip())


def shown_path(path: str) -> str:
    """The path an editor can open: the share's own address (CAMERA_DRIVE_SHOWN) and Windows slashes."""
    s = get_settings()
    return (s.camera_drive_shown.strip() or s.camera_drive_dir.strip()).rstrip("\\/") + "\\" + path.replace("/", "\\")


# --- reading the drive -------------------------------------------------------------------------------------

_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="camera")
_lock = threading.Lock()
_running: dict[str, Future] = {}
_cache: dict[str, tuple[float, list[tuple[str, bool, int, float]]]] = {}


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def _read(folder: str) -> list[tuple[str, bool, int, float]]:
    with os.scandir(folder) as entries:
        out = []
        for e in entries:
            try:
                is_dir = e.is_dir()
                st = e.stat()  # from the listing itself on Windows: no extra call per file
            except OSError:
                continue
            out.append((e.name, is_dir, st.st_size, st.st_mtime))
        return out


def _entries(rel: str, fresh: bool = False) -> list[tuple[str, bool, int, float]]:
    """One folder's (name, is folder, size, modified), kept CAMERA_LIST_CACHE_SECONDS. A folder is read once at a time:
    callers share it, so a share that hangs never collects waiting threads."""
    with _lock:
        hit = _cache.get(rel)
        if hit and not fresh and time.monotonic() - hit[0] < get_settings().camera_list_cache_seconds:
            return hit[1]
        job = _running.get(rel)
        if job is None:
            job = _running[rel] = _pool.submit(_read, os.path.join(get_settings().camera_drive_dir.strip(), rel))
            job.add_done_callback(lambda _: _running.pop(rel, None))
    try:
        found = job.result(timeout=READ_TIMEOUT)
    except Slow as e:
        raise Unreachable("the camera drive does not answer") from e
    except OSError as e:
        raise Unreachable(f"the camera drive cannot be read: {type(e).__name__}") from e
    with _lock:
        if len(_cache) > 500:
            _cache.clear()
        _cache[rel] = (time.monotonic(), found)
    return found


def _day_folders(days: set[date], fresh: bool) -> list[tuple[str, date]]:
    out = []
    for name, is_dir, _, _ in _entries("", fresh):
        years = {d.year for d in days} & {r.year for r in folder_roles(name) if r.kind == "year"} if is_dir else ()
        for year in years:
            for month, month_dir, _, _ in _entries(name, fresh):
                months = {r.month for r in folder_roles(month) if r.kind == "month" and r.year in (None, year)} \
                    if month_dir else set()
                wanted = {d for d in days if d.year == year and d.month in months}
                if not wanted:
                    continue
                for day, day_dir, _, _ in _entries(f"{name}/{month}", fresh):
                    if not day_dir:
                        continue
                    for r in folder_roles(day):
                        at = next((d for d in wanted if r.kind == "day" and r.day == d.day and r.month in (None, d.month)
                                   and r.year in (None, d.year)), None)
                        if at:
                            out.append((f"{name}/{month}/{day}", at))
                            break
    return out


def videos(days: Iterable[date], fresh: bool = False) -> list[Video]:
    """Every recording and card folder in these days' folders, newest first. Raises Unreachable."""
    out = []
    for folder, day in _day_folders(set(days), fresh):
        for name, is_dir, size, modified in _entries(folder, fresh):
            if name.startswith((".", "@", "$")) or not (is_dir or name.lower().endswith(VIDEO_SUFFIXES)):
                continue
            out.append(Video(f"{folder}/{name}", name, day, is_dir, None if is_dir else size,
                             datetime.fromtimestamp(modified, timezone.utc)))
    return sorted(out, key=lambda v: (v.day, v.modified), reverse=True)


def video_at(path: str, fresh: bool = False) -> Video | None:
    """The video at a path videos() gave, or None. Only a name that is really listed in a day folder is accepted, so a
    path from a browser can never lead anywhere else."""
    parts = path.split("/")
    if len(parts) != 4 or any(p in ("", ".", "..") or re.search(r'[\\:*?"<>|\x00-\x1f]', p) for p in parts):
        return None
    year = next((r.year for r in folder_roles(parts[0]) if r.kind == "year"), None)
    month = next((r.month for r in folder_roles(parts[1]) if r.kind == "month"), None)
    day = next((r.day for r in folder_roles(parts[2]) if r.kind == "day"), None)
    try:
        at = date(year, month, day)
    except (TypeError, ValueError):
        return None
    return next((v for v in videos({at}, fresh) if v.path == path), None)


def file_to_play(video: Video) -> Path | None:
    """The recording itself, or the biggest one in a card folder (CONTENTS/VIDEO/..., PRIVATE/AVCHD/BDMV/STREAM/...)."""
    top = Path(get_settings().camera_drive_dir.strip()) / video.path
    if not video.is_dir:
        return top
    best, size, todo, seen = None, -1, [(video.path, 0)], 0
    while todo and seen < 60:
        rel, depth = todo.pop(0)
        seen += 1
        for name, is_dir, bytes_, _ in _entries(rel):
            if is_dir and depth < 5:
                todo.append((f"{rel}/{name}", depth + 1))
            elif not is_dir and name.lower().endswith(VIDEO_SUFFIXES) and bytes_ > size:
                best, size = Path(get_settings().camera_drive_dir.strip()) / rel / name, bytes_
    return best


# --- matching ------------------------------------------------------------------------------------------------

@lru_cache(maxsize=20_000)
def key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def notes(text: str) -> list[str]:
    """The parts of a message around each mention of ingest; [] when it says nothing about it."""
    flat = re.sub(r"\s+", " ", text or "")
    out, end = [], -1
    for m in INGEST.finditer(flat):
        if m.start() < end:  # inside the part before
            continue
        end = m.end() + NOTE_AFTER
        out.append(flat[max(0, m.start() - NOTE_BEFORE):end])
    return out


def _written_in(stem: str, note: str) -> bool:
    """The whole file name stands in the note, as a name of its own: not the tail or the start of a longer one."""
    parts = re.findall(r"[a-z0-9]+", stem.lower())
    if len(parts) < 2 or len("".join(parts)) < MIN_NAME:
        return False
    for m in re.finditer(r"(?<![a-z0-9])" + r"[\W_]*".join(map(re.escape, parts)) + r"(?P<rest>[a-z0-9]*)", note.lower()):
        after = note[m.end():m.end() + 1]
        if len(m["rest"]) > 1 or (after == "_" and re.match(r"_+\s*[A-Za-z0-9]", note[m.end():])):
            continue  # KAMALKANT_JII is still JI; SURAKSHA_2 or SURAKSHA_KAMALKANT is another file
        before = re.search(r"([^\W_]+)([\W_]*)$", note[:m.start()])
        if before and re.fullmatch(r"[A-Za-z]+", before[1]) and before[1].upper() not in _BEFORE_NAME:
            # "HIGH COURT_KAMALKANT_JI" names a longer file than COURT_KAMALKANT_JI. A sentence before it ends in
            # punctuation or a line ("... Mohit PC 1.PTC ...")
            if "_" in before[2] or not before[2].strip():
                continue
        return True
    return False


@lru_cache(maxsize=100_000)
def _near(a: str, b: str) -> bool:
    return a == b or (min(len(a), len(b)) >= 5 and SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.82)


@lru_cache(maxsize=5_000)
def _words(text: str) -> tuple[str, ...]:
    return tuple(w for _, w in words_of((text or "").replace("_", " ")) if len(w) > 1 and not w.isdigit())


def _is_slug_name(stem: str, slugs: set[str]) -> bool:
    if key(stem) in slugs:
        return True
    m = re.fullmatch(r"(.+?)[\s_\-(]+\d{1,2}\)?", stem)  # SLUG_1, SLUG (2)
    return bool(m) and key(m[1]) in slugs


def exact(found: list[Video], *, text: str, slugs: Iterable[str | None], headline: str = "") -> list[Hit]:
    """Only the videos whose whole name is the story's slug or stands in its ingest note."""
    slug_keys = {key(s) for s in slugs if s and len(key(s)) >= MIN_NAME}
    said = notes(f"{headline}\n{text}")
    if not slug_keys and not said:
        return []
    hits = []
    for v in found:
        if _is_slug_name(v.stem, slug_keys):
            hits.append(Hit(v, "slug", 5.0))
        elif any(_written_in(v.stem, n) for n in said):
            hits.append(Hit(v, "name", 4.0))
    return hits


def match(found: list[Video], *, text: str, slugs: Iterable[str | None], reporter: str | None, headline: str = "") -> list[Hit]:
    """The videos that may belong to a story, best first. text: the message; slugs: its slug and the reporter's own."""
    slugs = [s for s in slugs if s]
    hits = exact(found, text=text, slugs=slugs, headline=headline)
    done = {h.video.path for h in hits}
    said = notes(f"{headline}\n{text}")
    note_words = set(_words(" ".join(said))) - _NOISE
    opening = " ".join([*slugs, headline or "", (text or "")[:300]])
    names = {w for w in _words(reporter or "") if len(w) > 2}
    story_words = set(_words(opening)) - _NOISE - names
    for v in found:
        if v.path in done:
            continue
        words = [w for w in dict.fromkeys(_words(v.stem)) if w not in _NOISE]
        joined = key(v.stem).upper()
        full = "".join(_words(reporter or "")[:2])
        who = [w for w in words if any(_near(w, n) for n in names)]
        theirs = bool(who) or (len(full) >= 6 and full in joined)
        own = [w for w in words if w not in who and not (theirs and w in full)]
        if not own:  # only the reporter's name, or nothing to go by
            if theirs:
                hits.append(Hit(v, "maybe", 0.2))
            continue
        in_note = sum(any(_near(w, x) for x in note_words) for w in own) / len(own)
        in_story = [w for w in own if any(_near(w, x) for x in story_words)]
        share = len(in_story) / len(own)
        if in_note >= 0.5 and (theirs or in_note == 1 or in_note * len(own) >= 2):
            hits.append(Hit(v, "named", 2 + in_note + 0.3 * theirs))
        elif theirs and share >= 0.4:
            hits.append(Hit(v, "likely", 1 + share))
        elif theirs or share >= 0.6 and len(in_story) >= 2:
            hits.append(Hit(v, "maybe", 0.3 + share / 2))
    return sorted(hits, key=lambda h: (-h.score, -h.video.day.toordinal(), h.video.name))


def days_for(received_at: datetime, parsed: dict | None) -> set[date]:
    centres = {received_at.astimezone(IST).date()}
    try:
        centres.add(date.fromisoformat((parsed or {}).get("date") or ""))
    except (TypeError, ValueError, AttributeError):
        pass
    return {c + timedelta(days=n) for c in centres for n in range(-DAYS_BEFORE, DAYS_AFTER + 1)}


def sure(hits: list[Hit]) -> list[Hit]:
    """The hits that may attach by themselves: whole names and slugs, each fitting one video only. A name found in two
    day folders (FAMILY COURT _KAMALKANT JI on 2 and 3 December) is left to the desk."""
    whole = [h for h in hits if h.level in AUTO]
    count: dict[str, int] = {}
    for h in whole:
        count[key(h.video.stem)] = count.get(key(h.video.stem), 0) + 1
    return [h for h in whole if count[key(h.video.stem)] == 1]
