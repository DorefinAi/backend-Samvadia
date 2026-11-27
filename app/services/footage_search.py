"""The desk's search for footage the matcher did not find, read-only.

It looks only where the matcher looks: one district's day and month folders around a story's dates
(footage.find_containers), never the whole FTP. It reads names; it does not open story folders.

With words typed, a name must hold every word, in any order, ignoring case, spaces and symbols. Hindi is compared
in Latin letters; when the word or the name is Hindi, "a" is also ignored and w equals v, because reporters spell it
their own way (जलभराव transliterates to jalabhrav, they type jalbharav; पटवारी to patvari, they type patwari).
With no words, everything in those folders is returned, names sharing the most words with the story's slug first.
"""
import logging
import posixpath
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta

from app.services import footage, ftp
from app.services.districts import District
from app.services.ftp import Entry
from app.services.slug import IST
from app.services.translit import has_devanagari, transliterate

log = logging.getLogger("footage")
MAX_RESULTS = 50
# Searches at once in one API process. The newsroom FTP account is shared with the footage scanner and the uploader,
# and a desk typing fast sends a search per pause: more than this wait, then get a 503.
MAX_PARALLEL_SEARCHES = 2
SEARCH_WAIT_SECONDS = 20
_searches = threading.BoundedSemaphore(MAX_PARALLEL_SEARCHES)
MIN_HINT_CHARS = 3  # shorter slug words (AV, 15) are in too many names to rank by
MIN_BARE_CHARS = 3  # a Hindi word without its "a"s needs this many letters, or it matches nearly anything


def normalise(text: str) -> str:
    """Latin lowercase letters and digits only, Hindi transliterated: 'AAG_KO kiya-kabu' -> 'aagkokiyakabu'."""
    return re.sub(r"[^a-z0-9]", "", transliterate(text or "").lower())


def _typed(text: str) -> list[tuple[str, bool]]:
    """[(normalised word, was it typed in Hindi)]."""
    return [(w, has_devanagari(raw)) for raw in re.split(r"[\s_\-.,/()|]+", text or "") if (w := normalise(raw))]


def _holds(name: str, name_is_hindi: bool, word: str, word_is_hindi: bool) -> bool:
    if word in name:
        return True
    if not (word_is_hindi or name_is_hindi):
        return False
    bare = _loose(word)
    return len(bare) >= MIN_BARE_CHARS and bare in _loose(name)


def _loose(text: str) -> str:
    return text.replace("a", "").replace("w", "v")


def search_dates(received_day: date, slug_date: str | None, days: int) -> set[date]:
    """The received day and the slug's day, each with `days` days before and after."""
    centres = [received_day]
    if isinstance(slug_date, str) and slug_date:  # parsed JSON: not trusted to be a string
        try:
            centres.append(date.fromisoformat(slug_date))
        except ValueError:
            pass
    return {c + timedelta(days=n) for c in centres for n in range(-days, days + 1)}


def search(lister: footage.Lister, district: District, *, dates: set[date], query: str = "",
           hint: str = "", limit: int = MAX_RESULTS) -> tuple[list[tuple[str, Entry]], int]:
    """([(path, entry)], total found). The list holds at most `limit`, best first."""
    if not district.ftp_folder:
        return [], 0
    wanted = _typed(query)
    if query.strip() and not wanted:
        return [], 0  # only symbols typed: nothing to compare, so do not list everything
    hints = {(w, hindi) for w, hindi in _typed(hint) if len(w) >= MIN_HINT_CHARS and not w.isdigit()}
    containers = footage.find_containers(lister, posixpath.join("/", district.ftp_folder), dates, district.folder_rules)
    found: dict[str, tuple[int, float, str, Entry]] = {}
    for container, _kind in containers:
        for e in lister.entries(container):
            path = posixpath.join(container, e.name)
            if e.name.endswith(footage.SKIP_SUFFIXES):
                continue
            # Date folders are never stories. Other folders are offered even when the walk also looks inside them:
            # a folder without digits in a month folder may be a tehsil or a story, and the name cannot tell.
            if e.is_dir and footage.folder_roles(e.name):
                continue
            name, hindi_name = normalise(e.name), has_devanagari(e.name)
            if not all(_holds(name, hindi_name, w, hindi) for w, hindi in wanted):
                continue
            score = sum(1 for w, hindi in hints if _holds(name, hindi_name, w, hindi))
            modified = e.modified.timestamp() if e.modified else 0.0
            found[path] = (score, modified, path, e)
    ranked = sorted(found.values(), key=lambda r: (-r[0], -r[1], r[2].lower()))
    return [(path, e) for _, _, path, e in ranked[:limit]], len(ranked)


def received_day_of(received_at: datetime) -> date:
    return received_at.astimezone(IST).date()


class LazyRemote:
    """An FTP remote that logs in on the first folder it has to read: a search answered from cached listings
    never logs in to the newsroom FTP at all."""

    def __init__(self, connect: Callable[[], ftp.Remote]):
        self._connect = connect
        self._remote: ftp.Remote | None = None

    @property
    def connected(self) -> bool:
        return self._remote is not None

    def scan(self, path: str) -> list[Entry]:
        if self._remote is None:
            self._remote = self._connect()
        return self._remote.scan(path)

    def close(self) -> None:
        """Never raises: a failed QUIT must not hide the search's own answer or error."""
        remote, self._remote = self._remote, None
        if remote is not None:
            try:
                remote.close()
            except Exception:
                log.warning("closing the FTP connection after a footage search failed", exc_info=True)


class Busy(Exception):
    """MAX_PARALLEL_SEARCHES are running and none finished within SEARCH_WAIT_SECONDS."""


@contextmanager
def slot(wait: float | None = None) -> Iterator[None]:
    """Hold one of the MAX_PARALLEL_SEARCHES places, waiting up to SEARCH_WAIT_SECONDS; Busy if none frees up."""
    if not _searches.acquire(timeout=SEARCH_WAIT_SECONDS if wait is None else wait):
        raise Busy()
    try:
        yield
    finally:
        _searches.release()
