"""GET /owner/ops/* (dev-docs/ops-status-contract.md): auth, shapes, IST days, waiting and stuck, the story trace,
sign-in recording, and slugs on pipeline log lines."""
import logging
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from app.services.slug import IST

ENDPOINTS = ["/owner/ops/summary", "/owner/ops/stories", "/owner/ops/story/ANY_SLUG", "/owner/ops/logins",
             "/owner/ops/analytics"]
DAY = date(2026, 11, 10)
PASSWORD = "test-pass-123"  # tests/integration/conftest.py make_user


def ist(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


def ago(minutes: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(minutes=minutes)


# --- row builders ---------------------------------------------------------------------------------------------------

@pytest.fixture
def desk_user(make_user):
    return make_user("deskwala", "assignment_desk", name="Desk Wala")


@pytest.fixture
def rows(desk_user):
    """rows.item(...), rows.media(...), rows.story(...), ... write rows straight to the database."""
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Decision, FeedLog, Item, Job, Media, OpsHeartbeat, OpsLog, Story

    org = get_settings().org_id

    class Rows:
        def item(self, received_at, *, source="whatsapp", slug=None, headline="खबर", intake_state="on_ftp",
                 review_state="pending", kind="story", reviewed_at=None, intake_note=None, ftp_folder=None,
                 updated_at=None):
            with session_scope() as db:
                item = Item(id=uuid.uuid4(), org_id=org, source=source, slug=slug, headline=headline, body="text",
                            intake_state=intake_state, review_state=review_state, kind=kind,
                            received_at=received_at, last_message_at=received_at, reviewed_at=reviewed_at,
                            reviewed_by=desk_user if reviewed_at else None, intake_note=intake_note,
                            ftp_folder=ftp_folder, sender_name="Sunita")
                if updated_at:
                    item.updated_at = updated_at
                db.add(item)
                return item.id

        def media(self, item_id, *, state="on_ftp", size=2_500_000, updated_at=None):
            with session_scope() as db:
                m = Media(item_id=item_id, source="whatsapp", state=state, size_bytes=size, file_name="clip.mp4")
                if updated_at:
                    m.updated_at = updated_at
                db.add(m)

        def decision(self, item_id, action, at, reason=None):
            with session_scope() as db:
                db.add(Decision(org_id=org, item_id=item_id, action=action, reject_reason=reason,
                                user_id=desk_user, snapshot={}, created_at=at))

        def story(self, item_id, *, slug, state="ready", created_at, published_at=None, version=1, kind="original"):
            with session_scope() as db:
                sid = uuid.uuid4()
                db.add(Story(id=sid, org_id=org, item_id=item_id, version=version, kind=kind, slug=slug,
                             title=slug, description="d", district="Udaipur", guid=f"vartmaan-{sid}-v{version}",
                             read_seconds=10, state=state, published_at=published_at, created_by=desk_user,
                             created_at=created_at))

        def fetch(self, at, status=200):
            with session_scope() as db:
                db.add(FeedLog(at=at, client_ip="10.9.8.7", status=status, item_count=1))

        def job(self, type_, *, status, item_id=None, created_at, updated_at=None, attempts=1, last_error=None,
                queue="media"):
            with session_scope() as db:
                db.add(Job(type=type_, queue=queue, payload={"item_id": str(item_id)} if item_id else {},
                           status=status, attempts=attempts, last_error=last_error, created_at=created_at,
                           updated_at=updated_at or created_at, run_after=created_at))

        def log(self, at, level="error"):
            with session_scope() as db:
                db.add(OpsLog(at=at, system="samvadia-worker", level=level, logger="t", message="boom"))

        def beat(self):
            with session_scope() as db:
                db.add(OpsHeartbeat(process="worker", system="samvadia-worker", host="PC", pid=1,
                                    started_at=ago(60), beat_at=ago(0.2)))
    return Rows()


# --- auth (owner-console-contract.md section 2) ---------------------------------------------------------------------

@pytest.mark.parametrize("path", ENDPOINTS)
def test_refused_without_key(anon, path):
    r = anon.get(path, headers={"X-Owner-Actor": "vansh"})
    assert r.status_code == 401 and r.json()["error"] == "unauthorized"
    r = anon.get(path, headers={"Authorization": "Bearer wrong-key-wrong-key-wrong-key-wrong", "X-Owner-Actor": "v"})
    assert r.status_code == 401 and r.json()["error"] == "unauthorized"


@pytest.mark.parametrize("path", ENDPOINTS)
def test_refused_without_actor(owner, path):
    del owner.headers["X-Owner-Actor"]
    r = owner.get(path)
    assert r.status_code == 400 and r.json()["error"] == "invalid_actor"


@pytest.mark.parametrize("path", ENDPOINTS)
def test_off_without_owner_key(owner, path, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "owner_api_key", "")
    assert owner.get(path).status_code == 404


# --- summary --------------------------------------------------------------------------------------------------------

def test_summary_shape_when_empty(owner):
    r = owner.get("/owner/ops/summary")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert set(body) == {"generatedAt", "date", "phase", "processes", "checks", "stages", "flow", "hourly", "stuck",
                         "failures", "queues", "brain"}
    assert body["date"] == datetime.now(IST).date().isoformat()  # missing date = today in IST
    assert body["generatedAt"].endswith("+05:30")
    assert body["phase"] is None
    assert [s["id"] for s in body["stages"]] == ["intake", "desk", "ftp", "feed", "octopus"]
    for s in body["stages"]:
        assert s == {"id": s["id"], "count": 0, "waiting": 0, "oldestWaitingAt": None, "stuck": 0, "failed": 0,
                     "note": s["note"]}
    assert [h["hour"] for h in body["hourly"]] == list(range(24))
    assert all(h["storiesIn"] == 0 and h["errors"] == 0 for h in body["hourly"])
    assert body["flow"] == {"storiesIn": 0, "bySource": {"portal": 0, "outlook": 0, "whatsapp": 0, "share": 0},
                            "approved": 0, "rejected": 0, "inFeed": 0, "collected": 0, "medianMinutesToFeed": None,
                            "posts": 0, "recalled": 0}
    assert body["stuck"] == [] and body["failures"] == [] and body["processes"] == []
    assert [q["name"] for q in body["queues"]] == ["default", "media", "gpu", "cloud", "previews", "checks", "portal_media"]
    checks = {c["id"]: c for c in body["checks"]}
    assert set(checks) == {"db", "ftp", "outlook", "whatsapp", "octopus"}
    assert checks["db"]["ok"] is True
    # never checked (or not set up in the test env): ok is null
    assert all(checks[k]["ok"] is None for k in ("ftp", "outlook", "whatsapp", "octopus"))
    assert checks["ftp"]["detail"] == "FTP_HOST is not set: uploads wait"


def test_summary_day(owner, rows):
    # A: WhatsApp, approved, files on FTP, in the feed an hour after it came in, collected by Octopus
    a = rows.item(ist(DAY, 9), slug="101126_UDR_FIRE_AV_SUNITA", reviewed_at=ist(DAY, 9, 30), review_state="approved")
    rows.media(a, updated_at=ist(DAY, 9, 20))
    rows.decision(a, "approve", ist(DAY, 9, 30))
    rows.story(a, slug="101126_UDR_FIRE_AV_SUNITA", created_at=ist(DAY, 9, 30), published_at=ist(DAY, 10))
    rows.fetch(ist(DAY, 10, 1))
    # B: portal, still waiting for the desk and still uploading (an FTP job queued days ago)
    b = rows.item(ist(DAY, 11), source="portal", slug="101126_UDR_ROAD_AV_SUNITA", intake_state="uploading",
                  ftp_folder="/Vartamaan_DND/101126_UDR_ROAD_AV_SUNITA")
    rows.job("ftp_upload", status="pending", item_id=b, created_at=ist(DAY, 11, 5), attempts=0)
    # C: email, rejected
    c = rows.item(ist(DAY, 12), source="outlook", slug="101126_UDR_PR_AV_X", review_state="rejected",
                  reviewed_at=ist(DAY, 12, 10))
    rows.decision(c, "reject", ist(DAY, 12, 10), reason="pr_puff")
    # D: approved, story waiting for its files (FTP failed)
    d = rows.item(ist(DAY, 13), slug="101126_UDR_RAIN_AV_SUNITA", review_state="approved",
                  reviewed_at=ist(DAY, 13, 5), intake_state="ftp_failed", intake_note="FTP refused the upload")
    rows.decision(d, "approve", ist(DAY, 13, 5))
    rows.story(d, slug="101126_UDR_RAIN_AV_SUNITA", state="waiting", created_at=ist(DAY, 13, 5))
    rows.job("ftp_upload", status="failed", item_id=d, created_at=ist(DAY, 13), updated_at=ist(DAY, 13, 30),
             last_error="ConnectionRefusedError: down")
    # E: a bounce, left out of the summary everywhere
    rows.item(ist(DAY, 14), source="outlook", kind="not_a_story", intake_state="collecting")
    # the day before and the day after (IST edges) do not count
    rows.item(ist(DAY, 0, 0) - timedelta(minutes=1), review_state="rejected", reviewed_at=ist(DAY, 0))
    rows.item(ist(DAY, 23, 59) + timedelta(minutes=1), review_state="rejected", reviewed_at=ist(DAY, 0))
    rows.log(ist(DAY, 0, 10))
    rows.log(ist(DAY, 13, 30))
    rows.log(ist(DAY, 13, 31), level="warn")
    rows.beat()

    r = owner.get(f"/owner/ops/summary?date={DAY.isoformat()}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["date"] == "2026-11-10"
    stages = {s["id"]: s for s in body["stages"]}
    assert stages["intake"]["count"] == 4 and stages["intake"]["waiting"] == 0
    assert stages["intake"]["failed"] == 0
    assert stages["desk"]["count"] == 3  # 2 approved + 1 rejected
    assert stages["desk"]["waiting"] == 1 and stages["desk"]["oldestWaitingAt"] == ist(DAY, 11).isoformat()
    assert stages["ftp"]["count"] == 1 and stages["ftp"]["waiting"] == 1 and stages["ftp"]["failed"] == 1
    assert stages["ftp"]["oldestWaitingAt"] == ist(DAY, 11, 5).isoformat()
    assert stages["feed"]["count"] == 1 and stages["feed"]["waiting"] == 1
    assert stages["octopus"]["count"] == 1 and stages["octopus"]["waiting"] == 0

    flow = body["flow"]
    assert flow["storiesIn"] == 4
    assert flow["bySource"] == {"portal": 1, "outlook": 1, "whatsapp": 2, "share": 0}
    assert (flow["approved"], flow["rejected"], flow["inFeed"], flow["collected"]) == (2, 1, 1, 1)
    assert flow["medianMinutesToFeed"] == 60
    assert (flow["posts"], flow["recalled"]) == (0, 0)

    hourly = {h["hour"]: h for h in body["hourly"]}
    assert len(body["hourly"]) == 24
    assert hourly[9]["storiesIn"] == 1 and hourly[11]["storiesIn"] == 1
    assert hourly[0]["errors"] == 1 and hourly[13]["errors"] == 1 and sum(h["errors"] for h in body["hourly"]) == 2

    # B waits at the desk (since 11:00) and in FTP; D's story waits for the feed. Oldest first, one row per item.
    stuck = body["stuck"]
    assert [(s["slug"], s["stage"]) for s in stuck] == [("101126_UDR_ROAD_AV_SUNITA", "desk"),
                                                        ("101126_UDR_RAIN_AV_SUNITA", "feed")]
    assert stuck[0]["since"] == ist(DAY, 11).isoformat() and stuck[0]["minutes"] > 60 * 24
    assert body["failures"] == [{"label": "FTP upload", "count": 1}]
    media = {q["name"]: q for q in body["queues"]}["media"]
    assert media["pending"] == 1 and media["running"] == 0 and media["oldestPendingSec"] > 86400
    assert body["processes"] == [{"process": "worker", "system": "samvadia-worker", "host": "PC",
                                  "startedAt": body["processes"][0]["startedAt"],
                                  "beatAt": body["processes"][0]["beatAt"]}]
    checks = {c["id"]: c for c in body["checks"]}
    assert checks["octopus"]["ok"] is True and checks["octopus"]["lastOkAt"] == ist(DAY, 10, 1).isoformat()
    assert checks["whatsapp"]["ok"] is None  # not set up in the test env, even though messages exist

    # another day: the day's counts are 0, but waiting and stuck are always now
    other = owner.get("/owner/ops/summary?date=2026-11-09").json()
    assert [s["count"] for s in other["stages"]] == [1, 0, 0, 0, 0]  # the 23:59 IST one
    assert other["flow"]["storiesIn"] == 1 and other["flow"]["medianMinutesToFeed"] is None  # the 23:59 one
    assert {s["id"]: s["waiting"] for s in other["stages"]}["desk"] == 1
    assert len(other["stuck"]) == 2


def test_octopus_collection_across_days(owner, rows):
    a = rows.item(ist(DAY, 22), slug="A1", review_state="approved", reviewed_at=ist(DAY, 22))
    rows.story(a, slug="A1", created_at=ist(DAY, 22), published_at=ist(DAY, 23, 50))
    rows.fetch(ist(DAY, 23, 0))  # before it went live: not proof
    rows.fetch(ist(DAY, 23, 55), status=404)  # refused: not proof
    rows.fetch(ist(DAY + timedelta(days=1), 0, 5), status=304)
    day1 = {s["id"]: s for s in owner.get(f"/owner/ops/summary?date={DAY}").json()["stages"]}
    day2 = {s["id"]: s for s in owner.get(f"/owner/ops/summary?date={DAY + timedelta(days=1)}").json()["stages"]}
    assert day1["feed"]["count"] == 1 and day1["octopus"]["count"] == 0
    assert day2["feed"]["count"] == 0 and day2["octopus"]["count"] == 1
    assert day1["octopus"]["waiting"] == 0  # collected since


def test_octopus_waiting_and_stuck(owner, rows):
    a = rows.item(ago(60), slug="WAIT1", review_state="approved", reviewed_at=ago(50))
    rows.story(a, slug="WAIT1", created_at=ago(50), published_at=ago(40))
    rows.fetch(ago(45))  # the last collection was before it went live
    body = owner.get("/owner/ops/summary").json()
    octo = {s["id"]: s for s in body["stages"]}["octopus"]
    assert octo["waiting"] == 1
    assert [(s["slug"], s["stage"], s["minutes"]) for s in body["stuck"]] == [("WAIT1", "octopus", 40)]


@pytest.mark.parametrize("stage,minutes,stuck", [("desk", 29, False), ("desk", 31, True),
                                                 ("intake", 9, False), ("intake", 11, True)])
def test_stuck_limits(owner, rows, stage, minutes, stuck):
    from app.opsstatus import STUCK_MINUTES
    assert STUCK_MINUTES[stage] in (10, 30)
    rows.item(ago(minutes), slug="EDGE", intake_state="collecting" if stage == "intake" else "on_ftp")
    body = owner.get("/owner/ops/summary").json()
    assert [s["stage"] for s in body["stuck"]] == ([stage] if stuck else [])


def test_octopus_not_configured(owner, rows, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "feed_secret", "")
    a = rows.item(ago(60), slug="NOFEED", review_state="approved", reviewed_at=ago(50))
    rows.story(a, slug="NOFEED", created_at=ago(50), published_at=ago(40))
    body = owner.get("/owner/ops/summary").json()
    octo = {s["id"]: s for s in body["stages"]}["octopus"]
    assert octo["waiting"] == 0 and octo["oldestWaitingAt"] is None and body["stuck"] == []
    assert octo["note"] == "Octopus is not configured (FEED_SECRET is not set)"
    trace = owner.get("/owner/ops/story/NOFEED").json()
    assert trace["state"] == "on_track" and trace["steps"][4]["label"] == "Octopus is not configured"


def test_uncollected_only_looks_back_two_days(owner, rows):
    a = rows.item(ago(60 * 24 * 3), slug="OLD", review_state="approved", reviewed_at=ago(60 * 24 * 3))
    rows.story(a, slug="OLD", created_at=ago(60 * 24 * 3), published_at=ago(60 * 24 * 3))
    body = owner.get("/owner/ops/summary").json()
    assert {s["id"]: s for s in body["stages"]}["octopus"]["waiting"] == 0 and body["stuck"] == []


def test_stuck_limits_in_one_place():
    from app.opsstatus import PIPELINE, STUCK_MINUTES
    assert STUCK_MINUTES == {"intake": 10, "desk": 30, "ftp": 15, "feed": 10, "octopus": 30}
    assert tuple(STUCK_MINUTES) == PIPELINE


def test_stuck_count_is_true_and_the_list_shows_every_stage(owner, rows, monkeypatch):
    """A desk backlog longer than the list must not hide the one story stuck on its way to the feed."""
    from app import opsstatus
    monkeypatch.setattr(opsstatus, "STUCK_MAX", 4)
    for n in range(7):
        rows.item(ago(5000 - n), slug=f"DESK{n}")
    late = rows.item(ago(100), slug="FEEDLATE", review_state="approved", reviewed_at=ago(60))
    rows.story(late, slug="FEEDLATE", state="waiting", created_at=ago(60))
    body = owner.get("/owner/ops/summary").json()
    stages = {s["id"]: s for s in body["stages"]}
    assert (stages["desk"]["stuck"], stages["feed"]["stuck"], stages["ftp"]["stuck"]) == (7, 1, 0)
    assert [s["slug"] for s in body["stuck"]] == ["DESK0", "DESK1", "DESK2", "FEEDLATE"]


def test_held_and_sent_back_are_not_waiting(owner, rows):
    rows.item(ago(600), slug="H1", review_state="held", reviewed_at=ago(500))
    rows.item(ago(600), slug="S1", review_state="sent_back", reviewed_at=ago(500))
    body = owner.get("/owner/ops/summary").json()
    desk = {s["id"]: s for s in body["stages"]}["desk"]
    assert desk["waiting"] == 0 and body["stuck"] == []
    assert desk["note"] == "1 held, 1 sent back to reporters"


@pytest.mark.parametrize("value", ["2026-13-01", "2026-11-31", "yesterday", "20261110", "2026-11-10T00:00",
                                   "２０２６-11-10"])
@pytest.mark.parametrize("path", ["/owner/ops/summary", "/owner/ops/stories", "/owner/ops/logins"])
def test_bad_date(owner, path, value):
    r = owner.get(path, params={"date": value})
    assert r.status_code == 400 and r.json()["error"] == "invalid", r.text


def test_empty_date_is_today(owner):
    assert owner.get("/owner/ops/summary?date=").json()["date"] == datetime.now(IST).date().isoformat()


# --- stories --------------------------------------------------------------------------------------------------------

def test_stories_search(owner, rows):
    rows.item(ist(DAY, 8), slug="101126_UDR_FIRE_AV_SUNITA", headline="उदयपुर में आग")
    rows.item(ist(DAY, 9), slug="101126_AJM_ROAD_AV_RAM", headline="Road accident near Ajmer")
    rows.item(ist(DAY, 10), slug="101126_UDR_100%_AV", headline="Cent")
    rows.item(ist(DAY - timedelta(days=1), 10), slug="091126_UDR_FIRE_AV_SUNITA", headline="old fire")

    r = owner.get(f"/owner/ops/stories?date={DAY}")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    items = r.json()["items"]
    assert [i["slug"] for i in items] == ["101126_UDR_100%_AV", "101126_AJM_ROAD_AV_RAM", "101126_UDR_FIRE_AV_SUNITA"]
    assert set(items[0]) == {"id", "slug", "headline", "receivedAt", "stage", "state"}
    assert items[0]["receivedAt"] == ist(DAY, 10).isoformat()
    assert all(i["state"] in ("on_track", "stuck", "failed", "done") for i in items)

    def slugs(**params):
        return [i["slug"] for i in owner.get("/owner/ops/stories", params={"date": str(DAY), **params}).json()["items"]]
    assert slugs(q="udr_fire") == ["101126_UDR_FIRE_AV_SUNITA"]  # case-insensitive, that day only
    assert slugs(q="ajmer") == ["101126_AJM_ROAD_AV_RAM"]  # headline
    assert slugs(q="आग") == ["101126_UDR_FIRE_AV_SUNITA"]
    assert slugs(q="%") == ["101126_UDR_100%_AV"]  # wildcards are literal
    assert slugs(q="_AJM_") == ["101126_AJM_ROAD_AV_RAM"]
    assert slugs(limit="1") == ["101126_UDR_100%_AV"]
    assert slugs(q="nothing-like-this") == []


def test_stories_default_limit_and_today(owner, rows):
    for n in range(23):
        rows.item(ist(DAY, 12) - timedelta(minutes=n), slug=f"S{n:02d}")
    rows.item(ago(1), slug="NOW")
    items = owner.get(f"/owner/ops/stories?date={DAY}").json()["items"]
    assert len(items) == 20 and items[0]["slug"] == "S00"
    assert len(owner.get(f"/owner/ops/stories?date={DAY}&limit=50").json()["items"]) == 23
    assert [i["slug"] for i in owner.get("/owner/ops/stories").json()["items"]] == ["NOW"]  # no date: today


def test_stories_date_all(owner, rows):
    rows.item(ist(DAY, 8), slug="101126_UDR_FIRE_AV_SUNITA")
    rows.item(ist(DAY - timedelta(days=30), 8), slug="111026_UDR_FIRE_AV_SUNITA")
    rows.item(ago(1), slug="TODAY_ROAD")
    found = [i["slug"] for i in owner.get("/owner/ops/stories?date=all&q=fire").json()["items"]]
    assert found == ["101126_UDR_FIRE_AV_SUNITA", "111026_UDR_FIRE_AV_SUNITA"]
    assert len(owner.get("/owner/ops/stories?date=all").json()["items"]) == 3
    assert [i["slug"] for i in owner.get("/owner/ops/stories").json()["items"]] == ["TODAY_ROAD"]
    assert owner.get("/owner/ops/summary?date=all").status_code == 400  # only search takes all


@pytest.mark.parametrize("limit", ["0", "51", "abc", "-1", "1.5"])
def test_stories_bad_limit(owner, limit):
    r = owner.get("/owner/ops/stories", params={"limit": limit})
    assert r.status_code == 400 and r.json()["error"] == "invalid"


def test_stories_long_query(owner):
    assert owner.get("/owner/ops/stories", params={"q": "x" * 101}).status_code == 400


# --- story trace ----------------------------------------------------------------------------------------------------

def test_story_unknown_slug(owner):
    r = owner.get("/owner/ops/story/NO_SUCH_SLUG")
    assert r.status_code == 404 and r.json()["error"] == "not_found"
    assert owner.get("/owner/ops/story/" + "X" * 161).status_code == 404  # longer than items.slug (160)


def test_story_done(owner, rows):
    a = rows.item(ago(120), slug="201126_UDR_FIRE_AV_SUNITA", headline="आग", review_state="approved",
                  reviewed_at=ago(100), ftp_folder="/Vartamaan_DND/201126_UDR_FIRE_AV_SUNITA")
    rows.media(a, updated_at=ago(110), size=48_000_000)
    rows.media(a, updated_at=ago(109), size=2_000)
    rows.story(a, slug="201126_UDR_FIRE_AV_SUNITA", created_at=ago(100), published_at=ago(100))
    rows.fetch(ago(99))
    r = owner.get("/owner/ops/story/201126_udr_fire_av_sunita")  # any letter case
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["slug"] == "201126_UDR_FIRE_AV_SUNITA" and body["headline"] == "आग"
    assert body["reporter"] == "Sunita" and body["source"] == "whatsapp" and body["city"] is None
    assert body["state"] == "done" and body["stuckAt"] is None
    steps = body["steps"]
    assert [s["stage"] for s in steps] == ["intake", "desk", "ftp", "feed", "octopus"]
    assert all(s["state"] == "done" for s in steps)
    assert set(steps[0]) == {"stage", "label", "system", "state", "at", "detail"}
    assert steps[0]["label"] == "Received on WhatsApp" and steps[0]["detail"] == "2 files, 48 MB"
    assert steps[1]["label"] == "Approved by Desk Wala"
    assert steps[2]["system"] == "samvadia-worker" and steps[2]["detail"].endswith("2 files")
    assert steps[4]["at"].endswith("+05:30")


def test_story_stuck_at_desk(owner, rows):
    rows.item(ago(45), slug="STUCK_DESK", intake_state="needs_desk", intake_note="Unknown sender: pick a reporter")
    body = owner.get("/owner/ops/story/STUCK_DESK").json()
    assert body["state"] == "stuck" and body["stuckAt"] == "desk"
    steps = {s["stage"]: s for s in body["steps"]}
    assert steps["desk"]["state"] == "waiting" and "Unknown sender" in steps["desk"]["detail"]
    assert steps["ftp"]["state"] == "waiting" and steps["ftp"]["at"] is None  # not reached yet
    assert steps["feed"]["state"] == "waiting" and steps["octopus"]["at"] is None


def test_a_story_without_a_slug_is_found_by_its_id(owner, rows):
    rows.item(ago(300), slug=None, headline="नाव पलटी", intake_state="needs_desk")
    stuck = owner.get("/owner/ops/summary").json()["stuck"]
    assert [(s["slug"], s["headline"]) for s in stuck] == [(None, "नाव पलटी")]
    hit = owner.get("/owner/ops/stories", params={"date": "all", "q": "नाव"}).json()["items"][0]
    assert hit["slug"] is None and hit["id"] == stuck[0]["id"]
    body = owner.get(f"/owner/ops/story/{hit['id']}").json()
    assert (body["id"], body["slug"], body["state"]) == (hit["id"], None, "stuck")
    assert owner.get("/owner/ops/story/00000000-0000-0000-0000-00000000dead").status_code == 404


def test_log_lines_are_kept_ops_log_keep_days(rows, monkeypatch):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import OpsLog
    from app.tasks import cleanup
    monkeypatch.setattr(get_settings(), "ops_log_keep_days", 30)
    with session_scope() as db:
        for days in (29, 31):
            db.add(OpsLog(at=ago(days * 1440), system="samvadia-api", level="info", logger="t", message=f"{days} days old"))
        db.flush()
        cleanup(db, {})
        assert [r.message for r in db.query(OpsLog).filter(OpsLog.message.like("%days old"))] == ["29 days old"]


def test_story_failed_and_rejected(owner, rows):
    rows.item(ago(30), slug="FAILED", review_state="rejected", reviewed_at=ago(20), intake_state="ftp_failed",
              intake_note="error: password=hunter2 at ftp://u:p@host")
    body = owner.get("/owner/ops/story/FAILED").json()
    steps = {s["stage"]: s for s in body["steps"]}
    assert body["state"] == "failed" and body["stuckAt"] is None
    assert steps["desk"]["label"].startswith("Rejected") and steps["desk"]["state"] == "done"
    assert steps["ftp"]["state"] == "failed"
    assert "hunter2" not in steps["ftp"]["detail"] and "u:p@" not in steps["ftp"]["detail"]  # redacted
    assert steps["feed"]["state"] == "skipped" and steps["octopus"]["state"] == "skipped"

    rows.item(ago(30), slug="REJECTED", review_state="rejected", reviewed_at=ago(20))
    assert owner.get("/owner/ops/story/REJECTED").json()["state"] == "done"


def test_story_shared_slug_shows_newest(owner, rows):
    rows.item(ago(300), slug="SHARED", headline="first", review_state="rejected", reviewed_at=ago(290))
    rows.item(ago(5), slug="shared", headline="second", intake_state="collecting")
    body = owner.get("/owner/ops/story/SHARED").json()
    assert body["headline"] == "second" and body["state"] == "on_track"
    assert body["steps"][0]["state"] == "waiting"


# --- sign-ins -------------------------------------------------------------------------------------------------------

@pytest.fixture
def signin(anon):
    def do(username, password, **headers):
        return anon.post("/auth/login", json={"username": username, "password": password}, headers=headers)
    return do


def test_logins_recorded(owner, signin, make_user):
    make_user("desk1", "assignment_desk", name="Desk One")
    make_user("rep1", "reporter", name="Reporter One")
    make_user("gone", "assignment_desk", active=False)
    assert signin("Desk1", PASSWORD, **{"User-Agent": "Mozilla/" + "x" * 300}).status_code == 200
    assert signin("rep1", PASSWORD).status_code == 200
    assert signin("desk1", "wrong").status_code == 401
    assert signin("nobody", "whatever").status_code == 401
    assert signin("gone", PASSWORD).status_code == 401

    r = owner.get("/owner/ops/logins")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert set(body) == {"events", "activeSessions", "totals", "truncated"}
    assert body["totals"] == {"success": 2, "failed": 3} and body["truncated"] is False
    events = body["events"]
    assert [(e["user"], e["result"], e["app"]) for e in events] == [
        ("gone", "locked", "assignment-desk"),
        ("nobody", "unknown_user", "assignment-desk"),
        ("desk1", "bad_password", "assignment-desk"),
        ("rep1", "success", "reporter-portal"),
        ("Desk1", "success", "assignment-desk"),  # as typed
    ]
    first = events[-1]
    assert set(first) == {"id", "at", "app", "user", "name", "role", "ip", "userAgent", "result"}
    assert first["name"] == "Desk One" and first["role"] == "assignment_desk" and first["ip"] == "testclient"
    assert len(first["userAgent"]) == 200 and first["at"].endswith("+05:30")
    assert events[1]["name"] is None and events[1]["role"] is None
    assert "password" not in r.text.lower().replace("bad_password", "")

    sessions = body["activeSessions"]
    assert sorted((s["user"], s["app"]) for s in sessions) == [("desk1", "assignment-desk"),
                                                                ("rep1", "reporter-portal")]
    assert all(s["ip"] == "testclient" and s["lastSeen"] is None and s["since"] for s in sessions)

    assert owner.get("/owner/ops/logins?date=2026-01-01").json()["events"] == []


def test_logins_rate_limited_is_locked(owner, signin, make_user):
    make_user("desk1", "assignment_desk")
    for _ in range(10):
        assert signin("desk1", "wrong").status_code == 401
    for _ in range(5):  # a flood of refused requests is recorded once per lockout window
        assert signin("desk1", "wrong").status_code == 429
    results = [e["result"] for e in owner.get("/owner/ops/logins").json()["events"]]
    assert results[0] == "locked" and results.count("locked") == 1 and results.count("bad_password") == 10
    # a new lockout window (the old failures expired) is recorded again
    from app.security import login_limiter
    key = next(iter(login_limiter.failures))
    login_limiter.failures[key] = [t - 1000 for t in login_limiter.failures[key]]
    for _ in range(10):
        signin("desk1", "wrong")
    assert signin("desk1", "wrong").status_code == 429
    results = [e["result"] for e in owner.get("/owner/ops/logins").json()["events"]]
    assert results.count("locked") == 2


def test_login_input_capped(signin, make_user):
    make_user("desk1", "assignment_desk")
    assert signin("x" * 201, "pw").status_code == 422
    assert signin("desk1", "p" * 201).status_code == 422
    assert signin("x" * 200, "pw").status_code == 401


def test_recording_uses_the_request_connection(owner, signin, make_user, stack):
    """A pool of one connection: recording must not wait for a second one (it used to, and timed out)."""
    import time

    from sqlalchemy import create_engine

    import app.db
    from app.config import get_settings

    make_user("desk1", "assignment_desk")
    small = create_engine(get_settings().sqlalchemy_url, pool_size=1, max_overflow=0, pool_timeout=2)
    app.db.SessionLocal.configure(bind=small)
    try:
        started = time.monotonic()
        assert signin("desk1", "wrong").status_code == 401
        assert signin("desk1", PASSWORD).status_code == 200
        assert signin("nobody", "x").status_code == 401
        assert time.monotonic() - started < 2
    finally:
        app.db.SessionLocal.configure(bind=stack.engine)
        small.dispose()
    results = [e["result"] for e in owner.get("/owner/ops/logins").json()["events"]]
    assert results == ["unknown_user", "success", "bad_password"]


def test_logins_truncated(owner, monkeypatch):
    import app.opsstatus
    from app.db import session_scope
    from app.models import LoginEvent

    monkeypatch.setattr(app.opsstatus, "LOGINS_MAX", 5)
    with session_scope() as db:
        db.add_all([LoginEvent(at=ist(DAY, 1, n), app="assignment-desk", username=f"ok{n}", result="success")
                    for n in range(3)])
        db.add_all([LoginEvent(at=ist(DAY, 2, n), app="assignment-desk", username=f"bad{n}", result="bad_password")
                    for n in range(10)])
    body = owner.get(f"/owner/ops/logins?date={DAY}").json()
    assert body["totals"] == {"success": 3, "failed": 10} and body["truncated"] is True
    assert [e["user"] for e in body["events"]] == ["bad9", "bad8", "ok2", "ok1", "ok0"]


def test_unknown_user_from_portal_origin(owner, signin, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "reporter_portal_origins", "https://portal.example.com/")
    signin("stranger", "x", Origin="https://PORTAL.example.com")
    signin("stranger2", "x", Origin="https://desk.example.com")
    apps = {e["user"]: e["app"] for e in owner.get("/owner/ops/logins").json()["events"]}
    assert apps == {"stranger": "reporter-portal", "stranger2": "assignment-desk"}


def test_login_works_when_recording_fails(owner, signin, make_user, monkeypatch, caplog):
    import app.logins

    def broken(**_):
        raise RuntimeError("database is down")
    monkeypatch.setattr(app.logins, "LoginEvent", broken)
    make_user("desk1", "assignment_desk")
    with caplog.at_level(logging.WARNING, logger="logins"):
        assert signin("desk1", PASSWORD).status_code == 200
        assert signin("desk1", "wrong").status_code == 401
    assert "could not record a sign-in attempt" in caplog.text
    assert owner.get("/owner/ops/logins").json()["events"] == []


def test_logins_day_and_prune(owner, make_user):
    from app.db import session_scope
    from app.models import LoginEvent
    from app.tasks import cleanup

    with session_scope() as db:
        db.add_all([LoginEvent(at=ist(DAY, 0, 1), app="assignment-desk", username="a", result="success"),
                    LoginEvent(at=ist(DAY, 0, 0) - timedelta(seconds=1), app="assignment-desk", username="b",
                               result="success"),
                    LoginEvent(at=ago(60 * 24 * 91), app="assignment-desk", username="old", result="success"),
                    LoginEvent(at=ago(60 * 24 * 89), app="assignment-desk", username="kept", result="success")])
    assert [e["user"] for e in owner.get(f"/owner/ops/logins?date={DAY}").json()["events"]] == ["a"]
    with session_scope() as db:
        cleanup(db, {})
    with session_scope() as db:
        left = sorted(e.username for e in db.query(LoginEvent))
    assert "old" not in left and "kept" in left


# --- slugs on pipeline log lines (contract section 6) ---------------------------------------------------------------

def test_job_failure_log_has_slug(rows, monkeypatch, caplog):
    from app import jobs, tasks
    from app.db import session_scope
    from app.models import Media

    item_id = rows.item(ago(5), slug="LOGGED_SLUG")
    with session_scope() as db:
        media = Media(item_id=item_id, source="whatsapp", state="downloading", external_ref="m1")
        db.add(media)
        db.flush()
        media_id = media.id
        jobs.enqueue(db, "fetch_whatsapp_media", {"media_id": str(media_id)})

    def fail(db, payload):
        raise RuntimeError("Meta is down")
    monkeypatch.setitem(tasks.HANDLERS, "fetch_whatsapp_media", (fail, None))
    with caplog.at_level(logging.WARNING, logger="jobs"):
        assert jobs.run_one(["media", "default"])
    record = next(r for r in caplog.records if r.name == "jobs")
    assert record.slug == "LOGGED_SLUG" and record.item_id == str(item_id)

    from app.opslog import capture
    raw = capture(record)
    assert raw["slug"] == "LOGGED_SLUG" and raw["item_id"] == str(item_id)
    assert jobs.story_ids({"item_id": "not-a-uuid"}) == {"item_id": "not-a-uuid"}
    assert jobs.story_ids({}) == {}


def test_feed_and_ftp_log_lines_have_slug(rows, desk_user, caplog):
    from app.db import session_scope
    from app.models import Item, Story
    from app.stories import publish
    from app.tasks import ftp_upload_failed

    item_id = rows.item(ago(5), slug="FEED_SLUG", review_state="approved", reviewed_at=ago(4))
    rows.story(item_id, slug="FEED_SLUG", state="waiting", created_at=ago(4))
    with caplog.at_level(logging.INFO):
        with session_scope() as db:
            publish(db, db.query(Story).one())
        with session_scope() as db:
            ftp_upload_failed(db, {"item_id": str(item_id)}, "boom")
            assert db.get(Item, item_id).intake_state == "ftp_failed"
    tagged = [r for r in caplog.records if getattr(r, "slug", None) == "FEED_SLUG"]
    assert {r.name for r in tagged} == {"stories", "tasks"}
    assert all(r.item_id == str(item_id) for r in tagged)


def test_migration_0009_round_trip(stack):
    """0009 only adds login_event: down to 0008 drops just that table (and the later migrations' own tables:
    0011 footage_previews, 0012 item_reads, 0013 duplicate_matches, 0014 intake_failures,
    0016 story_events, ai_runs, producer_memory, model_registry, 0020 reporter_phones, known_numbers,
    0026 desk_uploads, 0027 contact_matches, message_days, brain_stories, 0028 camera_links),
    and back up restores them."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    import app.db
    from tests.integration.conftest import ROOT

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    before = set(inspect(app.db.engine).get_table_names())
    assert "login_event" in before
    try:
        command.downgrade(cfg, "0008")
        assert set(inspect(app.db.engine).get_table_names()) == before - {"login_event", "footage_previews",
                                                                           "item_reads", "duplicate_matches",
                                                                           "intake_failures", "story_events",
                                                                           "ai_runs", "producer_memory",
                                                                           "model_registry", "reporter_phones",
                                                                           "known_numbers", "desk_uploads",
                                                                           "contact_matches", "message_days",
                                                                           "brain_stories", "camera_links"}
        command.upgrade(cfg, "head")
        assert set(inspect(app.db.engine).get_table_names()) == before
    finally:  # alembic.ini's logging config switches loggers off; later tests read them (even if this one failed)
        for logger in logging.root.manager.loggerDict.values():
            if isinstance(logger, logging.Logger):
                logger.disabled = False


def test_log_template_in_fields():
    from app.opslog import capture, finish

    rec = logging.LogRecord("jobs", logging.WARNING, __file__, 1, "job %s %s failed: %s", (7, "ftp_upload", "x"),
                            None)
    rec.slug, rec.tmpl = "S1", "clobbered"
    raw = capture(rec)
    assert raw["message"] == "job 7 ftp_upload failed: x"
    assert raw["fields"] == {"tmpl": "job %s %s failed: %s"} and raw["slug"] == "S1"
    assert finish(raw, "samvadia-worker")["fields"]["tmpl"] == "job %s %s failed: %s"
    long = logging.LogRecord("t", logging.INFO, __file__, 1, "x" * 300 + " %s", ("v",), None)
    assert len(capture(long)["fields"]["tmpl"]) == 200
    plain = logging.LogRecord("t", logging.INFO, __file__, 1, "no values", None, None)
    assert capture(plain)["fields"] is None
