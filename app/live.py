"""Live people: who is on the desk, in this process's memory only (no table, no history, no log).

Browsers beat with POST /live/here (app/api/live.py, worker threads). Four times a second one task in the event loop turns
the beats into a snapshot, and each open /events stream works out for itself what its browser has not seen yet. Nothing
is queued per stream, so a slow browser misses cursor movement, never a story event.
"""
import asyncio
import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from uuid import UUID

from app.jobs import now

log = logging.getLogger(__name__)
TICK_SECONDS = 0.25  # presence and activity go out at most this often
BEAT_SECONDS = 15
GONE_SECONDS = 40.0  # no beat for this long: the tab is gone
TABS_PER_USER = 20
TABS_MAX = 300
REQUESTS_PER_SECOND = 10  # per session
PATHS_MAX = 10  # cursor paths of one tab waiting for the next tick

PRESENCE_KEYS = ("client_id", "user_id", "name", "role", "page", "item_id", "chat_key", "mode", "hidden")
LIVE_PAGE = "/live"  # shows everybody, whatever page they are on
ACTIVITY_KEYS = ("client_id", "user_id", "name", "role", "page", "item_id", "mode", "hidden", "since", "action",
                 "action_at", "screen", "cursor", "anchor")
# What everyone on the desk gets, as in a shared document: where the others are. What they did last stays with page.live
SHARED_KEYS = ("client_id", "user_id", "name", "role", "page", "item_id", "mode", "hidden", "screen", "cursor", "anchor")
DRAWN = {"screen": None, "cursor": None, "anchor": None}  # kept only while somebody else looks


class TooManyTabs(Exception):
    pass


class TabTaken(Exception):
    """Another user's tab has this client_id: ids are seen by the whole desk, so they must not open someone's tab."""


@dataclass
class Tab:
    user_id: str
    session_id: UUID
    row: dict  # every key of PRESENCE_KEYS and ACTIVITY_KEYS
    seen: float = 0.0
    watch: bool = False
    paths: list[list[dict]] = field(default_factory=list)


@dataclass(frozen=True)
class Snapshot:
    """What the streams read. Never changed once made, so they need no lock."""
    version: int = 0
    people: list[dict] = field(default_factory=list)  # the same list object as long as presence is the same
    activity: dict[str, dict] = field(default_factory=dict)
    paths: dict[str, list[list[dict]]] = field(default_factory=dict)  # drawn since the version before
    watchers: frozenset[str] = frozenset()


def _frame(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"  # no id: Last-Event-ID stays a story's


class Board:
    def __init__(self):
        self.lock = threading.Lock()  # guards tabs, requests and changed; held for microseconds, also in the event loop
        self.tabs: dict[str, Tab] = {}
        self.requests: dict[UUID, deque[float]] = {}
        self.changed = False
        self.snapshot = Snapshot()
        self.listeners: set[Listener] = set()  # event loop only
        self.task: asyncio.Task | None = None

    # --- worker threads ---

    def allow(self, session_id: UUID) -> bool:
        """False past REQUESTS_PER_SECOND of this session."""
        t = time.monotonic()
        with self.lock:
            if len(self.requests) > TABS_MAX:
                self.requests = {k: q for k, q in self.requests.items() if t - q[-1] < 1}
            times = self.requests.setdefault(session_id, deque(maxlen=REQUESTS_PER_SECOND))
            if len(times) == REQUESTS_PER_SECOND and t - times[0] < 1:
                return False
            times.append(t)
            return True

    def here(self, client_id: str, session_id: UUID, person: dict, *, watch: bool, action: str | None,
             screen: dict | None, cursor: list[dict], anchor: dict | None = None, **state) -> bool:
        """One beat of one tab. True when somebody else sees its cursor."""
        with self.lock:
            t = time.monotonic()
            self._settle(t)
            tab = self.tabs.get(client_id)
            if tab is None:
                if len(self.tabs) >= TABS_MAX or \
                        sum(x.user_id == person["user_id"] for x in self.tabs.values()) >= TABS_PER_USER:
                    raise TooManyTabs
                row = dict.fromkeys(ACTIVITY_KEYS) | {"client_id": client_id, "since": now().isoformat()}
                tab = self.tabs[client_id] = Tab(person["user_id"], session_id, row)
            elif tab.user_id != person["user_id"]:
                raise TabTaken
            tab.seen, tab.session_id, tab.watch = t, session_id, watch
            tab.row |= person | state
            if action:
                tab.row |= {"action": action, "action_at": now().isoformat()}
            watched = self._seen_by_others(tab)
            if watched:  # else neither is kept
                if screen:
                    tab.row["screen"] = screen
                if anchor or cursor:  # a cursor that left every row has no anchor any more
                    tab.row["anchor"] = anchor
                if cursor:
                    tab.row["cursor"] = {"x": cursor[-1]["x"], "y": cursor[-1]["y"]}
                    tab.paths = [*tab.paths, cursor][-PATHS_MAX:]
            self._settle(t)  # this beat may have ended the watching
            self.changed = True
            return watched

    def leave(self, client_id: str, user_id: str) -> bool:
        with self.lock:
            tab = self.tabs.get(client_id)
            if tab is not None and tab.user_id == user_id:
                self._remove([client_id])
            self._settle(time.monotonic())
            return False  # gone: nothing of it is wanted any more

    def drop_session(self, session_id: UUID) -> None:
        """Signed out: do not wait for the beats to stop."""
        with self.lock:
            self._remove([c for c, tab in self.tabs.items() if tab.session_id == session_id])

    # --- with the lock held ---

    def _seen_by_others(self, tab: Tab) -> bool:
        """Somebody else has the same page on screen, or the Live page. Only then does a browser send its cursor, so a
        person working alone on a page costs one call in BEAT_SECONDS."""
        return any(t.watch and t.user_id != tab.user_id and t.row["page"] in (tab.row["page"], LIVE_PAGE)
                   for t in self.tabs.values())

    def _remove(self, client_ids: list[str]) -> None:
        for client_id in client_ids:
            del self.tabs[client_id]
            self.changed = True

    def _settle(self, t: float) -> None:
        """Forget the tabs that stopped beating, and a screen and cursor once nobody else watches."""
        self._remove([c for c, tab in self.tabs.items() if t - tab.seen > GONE_SECONDS])
        for tab in self.tabs.values():
            if (tab.paths or any(tab.row[k] for k in DRAWN)) and not self._seen_by_others(tab):
                tab.row |= DRAWN
                tab.paths = []
                self.changed = True

    # --- event loop ---

    def tick(self) -> None:
        with self.lock:
            self._settle(time.monotonic())
            if not self.changed:
                return
            self.changed = False
            people = [{k: tab.row[k] for k in PRESENCE_KEYS} for tab in self.tabs.values()]
            old = self.snapshot
            self.snapshot = Snapshot(
                old.version + 1, old.people if people == old.people else people,
                {c: {k: tab.row[k] for k in ACTIVITY_KEYS} for c, tab in self.tabs.items()},
                {c: tab.paths for c, tab in self.tabs.items() if tab.paths},
                frozenset(tab.user_id for tab in self.tabs.values() if tab.watch))
            for tab in self.tabs.values():
                tab.paths = []
        for listener in self.listeners:
            listener.wake()

    def listen(self, queue: asyncio.Queue, user_id: str, may_watch: bool) -> "Listener":
        if self.task is None or self.task.done():
            self.tick()  # nobody listened, so the snapshot is old
            self.task = asyncio.create_task(self._run())
        listener = Listener(self, queue, user_id, may_watch)
        self.listeners.add(listener)
        return listener

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            if not self.listeners:
                return
            try:
                self.tick()
            except Exception:
                log.exception("live people: tick failed")
                await asyncio.sleep(BEAT_SECONDS)  # do not fill the log


class Listener:
    """One desk stream: remembers what its browser was sent."""

    def __init__(self, board: Board, queue: asyncio.Queue, user_id: str, may_watch: bool):
        self.board, self.queue, self.user_id = board, queue, user_id
        self.may_watch = may_watch  # page.live, set again at every permission re-check of the stream
        self.full = may_watch  # what self.sent was made with
        self.version = -1
        self.people: list[dict] | None = None
        self.sent: dict[str, dict] | None = None  # activity; None = not watching

    def wake(self) -> None:
        # A stream with stories waiting looks here after each of them anyway, so there is never more than one None
        if self.queue.empty():
            self.queue.put_nowait(None)

    def close(self) -> None:
        self.board.listeners.discard(self)

    def frames(self) -> list[str]:
        snap, out = self.board.snapshot, []
        if snap.people is not self.people:
            self.people = snap.people
            out.append(_frame("presence", {"people": snap.people}))
        if self.full != self.may_watch:
            self.full, self.sent = self.may_watch, None
        if self.user_id not in snap.watchers:
            self.sent = None
        elif self.sent is None:
            self.sent = self._seen(snap)
            out.append(_frame("activity", {"people": list(self.sent.values())}))
        elif snap.version != self.version:
            activity = self._seen(snap)
            out += [_frame("activity", {"client_id": c, "gone": True}) for c in self.sent if c not in activity]
            for c, row in activity.items():
                before = self.sent.get(c, {})
                change = {k: v for k, v in row.items() if k not in before or before[k] != v}
                paths = snap.paths.get(c, [])
                if paths:
                    change["cursor_path"] = paths[0]
                if change:
                    out.append(_frame("activity", {"client_id": c, **change}))
                # each path counts its t from its own start, so two of them are never joined
                out += [_frame("activity", {"client_id": c, "cursor_path": p}) for p in paths[1:]]
            self.sent = activity
        self.version = snap.version
        return out

    def _seen(self, snap: Snapshot) -> dict[str, dict]:
        """Everything for page.live; for the others without what each person did last and since when they are here."""
        return snap.activity if self.full else {c: {k: row[k] for k in SHARED_KEYS} for c, row in snap.activity.items()}


board = Board()
