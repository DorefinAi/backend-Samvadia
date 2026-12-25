"""The day an approved story's files are filed under: the slug's date when it is near the arrival day, else the
arrival day (reporters typo dates: 09012026 on 9 Dec would have made a JAN_2026 folder)."""
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest



@pytest.fixture(autouse=True)
def _own_settings(monkeypatch):
    """Never touch the real (cached) settings here: a test that reads them early fixes the database address for every
    later integration test."""
    from app import tasks
    monkeypatch.setattr(tasks, "get_settings", lambda: SimpleNamespace(slug_date_before_days=3, slug_date_after_days=1))


def _item(received_utc: datetime, typed: str | None):
    return SimpleNamespace(received_at=received_utc, parsed={"date": typed} if typed else {}, slug="S", reporter_slug=None, id="x")


@pytest.mark.parametrize("typed, want", [
    ("2026-12-09", date(2026, 12, 9)),   # today
    ("2026-12-07", date(2026, 12, 7)),   # sent late: keeps its own day
    ("2026-12-06", date(2026, 12, 6)),   # 3 days back is still trusted
    ("2026-12-05", date(2026, 12, 9)),   # 4 days back: the arrival day
    ("2026-12-10", date(2026, 12, 10)),  # a day ahead (typed after midnight)
    ("2026-12-11", date(2026, 12, 9)),
    ("2026-01-09", date(2026, 12, 9)),   # 09012026 typed on 9 Dec
    ("2026-10-04", date(2026, 12, 9)),
    (None, date(2026, 12, 9)),
    ("garbage", date(2026, 12, 9)),
])
def test_slug_date_trusted_only_when_near(typed, want):
    from app.tasks import _story_day
    assert _story_day(_item(datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc), typed)) == want


@pytest.mark.parametrize("slug, own, came, want", [
    ("121226_JPR_X_AV_A", None, 9, date(2026, 12, 12)),              # made at the desk three days after it came
    ("121226_JPR_X_AV_A", "121226_JPR_X_AV_A", 9, date(2026, 12, 9)),  # the reporter's own: too far from its day
    ("051226_JPR_X_AV_A", None, 9, date(2026, 12, 9)),               # too old to be trusted
    ("131226_JPR_X_AV_A", None, 9, date(2026, 12, 9))])              # tomorrow
def test_a_slug_made_at_the_desk_carries_its_own_day(monkeypatch, slug, own, came, want):
    from app import tasks
    monkeypatch.setattr(tasks, "now", lambda: datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc))
    item = SimpleNamespace(received_at=datetime(2026, 12, came, 6, 0, tzinfo=timezone.utc), parsed={}, slug=slug, reporter_slug=own, id="x")
    assert tasks._story_day(item) == want


def test_arrival_day_is_ist():
    from app.tasks import _story_day
    # 19:00 UTC on 8 Dec is 00:30 IST on 9 Dec
    assert _story_day(_item(datetime(2026, 12, 8, 19, 0, tzinfo=timezone.utc), None)) == date(2026, 12, 9)
