"""GET /owner/ops/analytics: what counts as a story, IST days, and every figure on the page."""
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from app.services.slug import IST

URL = "/owner/ops/analytics"
D1, D2 = date(2026, 11, 10), date(2026, 11, 11)
RANGE = f"{URL}?from={D1}&to={D2}"


def ist(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


@pytest.fixture
def world(make_user):
    """Two reporters (one silent), three senders without a reporter, and rows that must not count."""
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Decision, Item, Job, Location, Media, Reporter
    org, user = get_settings().org_id, make_user("deskwala", "assignment_desk", name="Desk Wala")
    sunita, silent = uuid.uuid4(), uuid.uuid4()

    with session_scope() as db:
        for code, name in (("ZZA", "Test Alpha"), ("ZZB", "Test Beta")):
            db.merge(Location(code=code, name=name, active=True))
        db.add_all([Reporter(id=sunita, org_id=org, name="Sunita", slug_code="SUNITA", active=True),
                    Reporter(id=silent, org_id=org, name="Quiet One", slug_code="QUIET", active=True)])
        db.flush()

        def item(at, source="whatsapp", kind="story", reporter=None, district=None, review="pending", contact=None):
            i = Item(id=uuid.uuid4(), org_id=org, source=source, headline="h", body="secret text", intake_state="on_ftp",
                     review_state=review, kind=kind, received_at=at, last_message_at=at, reporter_id=reporter,
                     district_code=district, sender_contact=contact, sender_name="n")
            db.add(i)
            db.flush()
            return i.id

        first = item(ist(D1, 0, 5), reporter=sunita, district="ZZA", review="approved")
        links_only = item(ist(D1, 23, 55), source="outlook", reporter=sunita, district="ZZA")
        merged = item(ist(D2, 9), source="portal", reporter=sunita, district="ZZB")
        item(ist(D2, 9, 30), contact="919800000001")
        item(ist(D2, 10), contact="919800000001")
        item(ist(D2, 11), source="outlook", contact="someone@example.com")
        # none of these is a story a reporter sent in the range
        typed = item(ist(D1, 12), source="desk", reporter=sunita, district="ZZB", review="approved")
        item(ist(D1, 12), kind="not_a_story", reporter=sunita)
        item(ist(D1 - timedelta(days=1), 23, 59), reporter=sunita)
        item(ist(D2 + timedelta(days=1), 0), reporter=sunita)
        for _ in range(2):  # two files are still one story with files, also when the desk took them off
            db.add(Media(item_id=first, source="whatsapp", state="on_ftp", size_bytes=1, file_name="a.mp4",
                         left_out_at=ist(D2, 1)))
        # merged into the first story: the file still counts for the story it came with
        db.add(Media(item_id=first, origin_item_id=merged, source="portal", state="on_ftp", file_name="b.mp4"))
        for state in ("link_only", "failed", "skipped"):  # no file ever arrived
            db.add(Media(item_id=links_only, source="outlook", state=state))
        for minute in (0, 30):  # approved twice on one day is one approval
            db.add(Decision(org_id=org, item_id=first, action="approve", user_id=user, snapshot={},
                            created_at=ist(D2, 0, minute)))
        db.add(Decision(org_id=org, item_id=typed, action="approve", user_id=user, snapshot={}, created_at=ist(D2, 1)))
        past = datetime.now(timezone.utc) - timedelta(minutes=6)
        for status in ("pending", "running", "done"):
            db.add(Job(type="t", queue="default", payload={}, status=status, attempts=0, run_after=past))
        db.add(Job(type="t", queue="default", payload={}, status="pending", attempts=0,
                   run_after=past + timedelta(minutes=3)))


def test_every_figure(owner, world):
    r = owner.get(RANGE)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    b = r.json()
    assert b["days"] == [
        {"date": "2026-11-11", "stories": 4, "whatsapp": 2, "outlook": 1, "portal": 1, "reporters": 1, "unmatched": 3,
         "districtKnown": 1, "approved": 1},
        {"date": "2026-11-10", "stories": 2, "whatsapp": 1, "outlook": 1, "portal": 0, "reporters": 1, "unmatched": 0,
         "districtKnown": 2, "approved": 0}]
    assert b["districts"] == [
        {"name": "Test Alpha", "stories": 2, "today": 0, "reporters": 1, "approved": 1},
        {"name": "Test Beta", "stories": 1, "today": 0, "reporters": 1, "approved": 0},
        {"name": None, "stories": 3, "today": 0, "reporters": 0, "approved": 0}]
    assert not {"Test Alpha", "Test Beta"} & set(b["emptyDistricts"])
    assert b["reporters"] == [{"name": "Sunita", "code": "SUNITA", "stories": 3, "today": 0, "daysActive": 2, "whatsapp": 1,
                               "outlook": 1, "portal": 1, "withFiles": 2, "mostlyFrom": "Test Alpha"}]
    assert b["silentReporters"] == ["Quiet One"]
    assert b["unmatched"] == [{"source": "whatsapp", "stories": 2, "senders": 1},
                              {"source": "outlook", "stories": 1, "senders": 1}]
    assert {h["hour"]: h["stories"] for h in b["hours"] if h["stories"]} == {0: 1, 9: 2, 10: 1, 11: 1, 23: 1}
    assert len(b["hours"]) == 24 and b["fullDays"] == 2
    assert b["load"]["lateJobs"] == 1 and b["load"]["databaseBytes"] > 0


def test_no_contacts_or_text(owner, world):
    text = owner.get(RANGE).text
    assert "919800000001" not in text and "example.com" not in text and "secret text" not in text


def test_empty_days_are_listed(owner, world):
    b = owner.get(f"{URL}?from=2026-10-01&to=2026-10-03").json()
    assert [d["date"] for d in b["days"]] == ["2026-10-03", "2026-10-02", "2026-10-01"]
    assert all(d["stories"] == 0 for d in b["days"]) and b["districts"] == [] and b["reporters"] == []


def test_default_range_and_today(owner, world):
    b = owner.get(URL).json()
    today = datetime.now(IST).date()
    assert (b["from"], b["to"], b["today"]) == (str(today - timedelta(days=29)), str(today), str(today))
    assert len(b["days"]) == 30 and b["fullDays"] == 29


def test_a_story_of_today(owner, world):
    from app.db import session_scope
    from app.models import Item, Reporter
    at = datetime.now(IST)
    with session_scope() as db:
        r = db.query(Reporter).filter_by(slug_code="SUNITA").one()
        db.add(Item(org_id=r.org_id, source="whatsapp", headline="h", body="b", intake_state="on_ftp", review_state="pending",
                    kind="story", received_at=at, last_message_at=at, reporter_id=r.id, district_code="ZZA", sender_name="n"))
    b = owner.get(f"{URL}?from={D1}").json()
    assert b["reporters"][0]["today"] == 1 and b["districts"][0]["name"] == "Test Alpha" and b["districts"][0]["today"] == 1
    assert b["days"][0]["stories"] == 1 and sum(d["stories"] for d in b["days"]) == 8
    assert sum(h["stories"] for h in b["hours"]) == 7  # today is not a full day


@pytest.mark.parametrize("query", ["from=2026-11-12&to=2026-11-11", "from=2025-01-01&to=2026-11-11", "from=x",
                                   "to=2026-13-01", "to=0001-01-01", "to=9999-12-31"])
def test_bad_range(owner, query):
    r = owner.get(f"{URL}?{query}")
    assert r.status_code == 400 and r.json()["error"] == "invalid"
