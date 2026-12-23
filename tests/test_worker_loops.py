"""Heartbeats of the worker loops that run as threads (opslog.beat_loops): only a loop that really works beats."""
import threading
import time
from datetime import datetime, timezone

import pytest

from app import jobs, opslog


@pytest.fixture
def beats(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(opslog, "_beat", lambda system, process, info, started_at: seen.append(process))
    return seen


def test_only_live_loops_that_come_round_beat(beats):
    stop = threading.Event()
    alive = threading.Thread(target=stop.wait, daemon=True)
    hung = threading.Thread(target=stop.wait, daemon=True)
    long_job = threading.Thread(target=stop.wait, daemon=True)
    dead = threading.Thread(target=lambda: None)
    for t in (alive, hung, long_job, dead):
        t.start()
    dead.join()
    now = time.monotonic()
    jobs._loop_ticks.update({alive.ident: now - 5, hung.ident: now - 4000, long_job.ident: now - 4000})
    try:
        opslog.beat_loops("samvadia-worker", {"worker": (alive, 1800), "worker:hung": (hung, 1800),
                                              "worker:previews": (long_job, None), "worker:dead": (dead, None)},
                          datetime.now(timezone.utc))
    finally:
        stop.set()
        for t in (alive, hung, long_job):
            jobs._loop_ticks.pop(t.ident, None)
    assert beats == ["worker", "worker:previews"]


def test_one_failing_beat_does_not_stop_the_others(monkeypatch):
    seen = []

    def beat(system, process, info, started_at):
        if process == "a":
            raise RuntimeError("database away")
        seen.append(process)

    monkeypatch.setattr(opslog, "_beat", beat)
    me = threading.current_thread()
    opslog.beat_loops("samvadia-worker", {"a": (me, None), "b": (me, None)}, datetime.now(timezone.utc))
    assert seen == ["b"]


def test_work_forever_marks_every_round(monkeypatch):
    monkeypatch.setattr(jobs.Stop, "requested", False)

    def one(queues):
        assert jobs.loop_quiet_for(threading.get_ident()) < 5
        jobs.Stop.requested = True
        return True

    monkeypatch.setattr(jobs, "run_one", one)
    jobs.work_forever([], ["default"])
    assert jobs.loop_quiet_for(threading.get_ident()) is not None
    assert jobs.loop_quiet_for(-1) is None
