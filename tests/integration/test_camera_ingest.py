"""Camera ingest (app/services/camera.py, camera_links.py, app/api/camera.py) on a made-up drive. Names follow the real ones of
December 2026."""
import os
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from tests.integration.test_desk_decisions import desk  # noqa: F401

NOON = datetime(2026, 12, 22, 6, 30, tzinfo=timezone.utc)
DAY = "2026/DECEMBER/22 DEC"


@pytest.fixture
def drive(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.services import camera, camera_links
    s = get_settings()
    top = tmp_path / "CAMERA INGEST"
    monkeypatch.setattr(s, "camera_drive_dir", str(top))
    monkeypatch.setattr(s, "camera_drive_shown", r"\\ingest\CAMERA INGEST")
    monkeypatch.setattr(s, "camera_list_cache_seconds", 0)
    monkeypatch.setattr(s, "camera_still_dir", str(tmp_path / "stills"))
    monkeypatch.setattr(camera_links, "now", lambda: NOON + timedelta(hours=1))
    camera.clear_cache()

    def put(name, day="22 DEC", month="DECEMBER", folder=False):
        d = top / "2026" / month / day
        d.mkdir(parents=True, exist_ok=True)
        if folder:
            (d / name / "CONTENTS" / "VIDEO").mkdir(parents=True)
            (d / name / "CONTENTS" / "VIDEO" / "A1.MXF").write_bytes(b"xxxx")
        else:
            (d / name).write_bytes(b"xx")
    put.top = top
    return put


def _reporter(name="Kamal Kant Vyas"):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Reporter
    with session_scope() as db:
        r = Reporter(org_id=get_settings().org_id, name=name, slug_code=name.split()[0].upper())
        db.add(r)
        db.flush()
        return r.id


def _story(body, slug=None, reporter_id=None, at=NOON, key="c1", **more):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        item = Item(org_id=get_settings().org_id, source="whatsapp", headline=body[:60], body=body, slug=slug,
                    reporter_id=reporter_id, intake_state="on_ftp", review_state="pending", conversation_key=key,
                    received_at=at, last_message_at=at, **more)
        db.add(item)
        db.flush()
        return str(item.id)


def _scan():
    from app.db import SessionLocal
    from app.services import camera_links
    with SessionLocal() as db:
        return camera_links.scan(db)


def _linked(desk, iid):  # noqa: F811
    return [x["path"].rsplit("/", 1)[-1] for x in desk.get(f"/desk/items/{iid}").json()["item"]["camera"]]


NOTE = "जयपुर नोट:-इस खबर की फीड कैमराइंजेस्ट में {} के नाम से सेव है..... हाईकोर्ट"


def test_the_whole_name_in_the_message_attaches_by_itself(desk, drive):  # noqa: F811
    drive("ADVOCATE_BITE_SURAKSHA_KAMALKANT_JI.MXF")
    drive("ADVOCATE_BITE_IAS_KAMALKANT_JI.MXF")
    iid = _story(NOTE.format("ADVOCATE_BITE_SURAKSHA_KAMALKANT_JI"))
    assert _scan() == 1 and _scan() == 0
    assert _linked(desk, iid) == ["ADVOCATE_BITE_SURAKSHA_KAMALKANT_JI.MXF"]
    got = desk.get(f"/desk/items/{iid}").json()["item"]["camera"][0]
    assert got["how"] == "name" and desk.get(f"/desk/items/{iid}").json()["item"]["camera_note"] is True
    assert got["shown_path"] == r"\\ingest\CAMERA INGEST\2026\DECEMBER\22 DEC\ADVOCATE_BITE_SURAKSHA_KAMALKANT_JI.MXF"
    page = desk.get("/desk/items", params={"full": "true", "from": "2026-12-01T00:00:00Z"}).json()["items"]
    assert [len(x["camera"]) for x in page if x["id"] == iid] == [1]


def test_two_names_in_one_message_both_attach(desk, drive):  # noqa: F811
    drive("HIGH_COURT_LIVE_KAMALKANT_JI.MXF")
    drive("ADVOCATE_BITE_KAMALKANT_JI.MXF")
    iid = _story(NOTE.format("HIGH_COURT_LIVE_KAMALKANT_JI और ADVOCATE_BITE_KAMALKANT_JI"))
    assert _scan() == 2 and len(_linked(desk, iid)) == 2


@pytest.mark.parametrize("files, said", [
    ([("FAMILY_COURT_KAMALKANT_JI.mpg", "21 DEC"), ("FAMILY_COURT_KAMALKANT_JI.mpg", "22 DEC")], "FAMILY_COURT_KAMALKANT_JI"),
    ([("COURT_KAMALKANT_JI.MXF", "22 DEC")], "HIGH_COURT_KAMALKANT_JI"),  # another, longer name
    ([("COURT_CHUNAV.MXF", "22 DEC")], "COURT_CHUNAV_2_KAMALKANT"),
    ([("FAMILY_COURT_KAMALKANT_JI.MXF", "22 DEC")], "family_court"),       # not the whole name
    ([("KAMALKANT.MXF", "22 DEC")], "KAMALKANT"),                         # only a person
])
def test_anything_less_sure_is_left_to_the_desk(desk, drive, files, said):  # noqa: F811
    for name, day in files:
        drive(name, day)
    iid = _story(NOTE.format(said), reporter_id=_reporter())
    assert _scan() == 0
    assert _linked(desk, iid) == []


def test_a_name_without_the_word_ingest_is_not_a_note(desk, drive):  # noqa: F811
    drive("HIGH_COURT_CHUNAV.MXF")
    _story("High court chunav today in Jaipur")
    assert _scan() == 0


def test_the_slug_as_file_or_folder_name_attaches(desk, drive):  # noqa: F811
    drive("221226_JPR_CS_VISIT_AVB_RITURAJ", folder=True)
    drive("221226_JPR_CS_VISIT_AVB_RITURAJ_1.MXF")
    drive("221226_JPR_CS_VISIT_OTHER.MXF")
    iid = _story("Story text", slug="221226_JPR_CS_VISIT_AVB_RITURAJ")
    assert _scan() == 2
    assert sorted(_linked(desk, iid)) == ["221226_JPR_CS_VISIT_AVB_RITURAJ", "221226_JPR_CS_VISIT_AVB_RITURAJ_1.MXF"]


def test_what_the_desk_takes_off_stays_off_until_the_desk_puts_it_back(desk, drive):  # noqa: F811
    drive("HIGH_COURT_LIVE_KAMALKANT_JI.MXF")
    iid = _story(NOTE.format("HIGH_COURT_LIVE_KAMALKANT_JI"))
    path = f"{DAY}/HIGH_COURT_LIVE_KAMALKANT_JI.MXF"
    assert _scan() == 1
    r = desk.post(f"/desk/items/{iid}/camera/remove", json={"path": path})
    assert r.status_code == 200 and r.json()["item"]["camera"] == []
    assert _scan() == 0 and _linked(desk, iid) == []
    assert desk.post(f"/desk/items/{iid}/camera/remove", json={"path": path}).status_code == 404
    r = desk.post(f"/desk/items/{iid}/camera", json={"path": path})
    assert [x["how"] for x in r.json()["item"]["camera"]] == ["desk"]


def test_suggestions_by_reporter_and_words(desk, drive):  # noqa: F811
    drive("TIGER_FESTIVAL_KESHAV_G.MXF")
    drive("PTC_MINES_REVENUE_KESHAV_G.MXF")
    drive("MURDER_MAMLA_PC_SATYA JI.MXF")
    iid = _story("इस खबर की फीड कैमरा इंजस्ट में है। हैडर: - जेकेके में टाइगर फेस्टिवल का आगाज", reporter_id=_reporter("Keshav Testwala"),
                 slug="221226_JPR_TIGER_FESTIVAL_AVBB_KESHAV")
    assert _scan() == 0
    r = desk.get(f"/desk/items/{iid}/camera").json()
    assert [(x["name"], x["match"]) for x in r["suggestions"]] == [("TIGER_FESTIVAL_KESHAV_G.MXF", "named")]
    assert "इंजस्ट" in r["note"] and r["missing"] == []


def test_a_note_sent_as_a_message_of_its_own_helps_the_story_beside_it(desk, drive):  # noqa: F811
    drive("DND_CHAUPAL_BITE_KESHAV_G.MXF")
    who = _reporter("Keshav Testwala")
    iid = _story("Rural evening programme in Jaipur, minister met farmers", reporter_id=who)
    assert desk.get(f"/desk/items/{iid}/camera").json()["suggestions"] == []
    _story("chaupal bite camera ingest mein hai", reporter_id=who, at=NOON + timedelta(minutes=20), key="c2")
    assert [x["name"] for x in desk.get(f"/desk/items/{iid}/camera").json()["suggestions"]] == ["DND_CHAUPAL_BITE_KESHAV_G.MXF"]


def test_the_picker_searches_and_marks_what_is_used(desk, drive):  # noqa: F811
    drive("BJP_PC_MOHIT JI.MXF")
    drive("CONGRESS_PC_ROHAN JI.MXF")
    drive("OLD_PC_ROHAN JI.MXF", "21 DEC")
    drive("SIDE.ewc2")
    first, second = _story("One", slug="221226_JPR_ONE"), _story("Two", key="c2")
    url = f"/desk/items/{second}/camera/videos"
    got = desk.get(url).json()
    assert got["day"] == "2026-12-22" and {x["name"] for x in got["results"]} == {"BJP_PC_MOHIT JI.MXF", "CONGRESS_PC_ROHAN JI.MXF"}
    assert {x["name"] for x in desk.get(url, params={"q": "rohan", "days": "1"}).json()["results"]} == \
        {"CONGRESS_PC_ROHAN JI.MXF", "OLD_PC_ROHAN JI.MXF"}
    assert desk.get(url, params={"q": "!!"}).json()["results"] == []
    assert [x["name"] for x in desk.get(url, params={"day": "2026-12-21"}).json()["results"]] == ["OLD_PC_ROHAN JI.MXF"]
    assert desk.get(url, params={"day": "0001-01-01"}).status_code == 422
    assert desk.post(f"/desk/items/{first}/camera", json={"path": f"{DAY}/BJP_PC_MOHIT JI.MXF"}).status_code == 200
    used = {x["name"]: x["used_by"] for x in desk.get(url).json()["results"]}
    assert used["BJP_PC_MOHIT JI.MXF"] == ["221226_JPR_ONE"]
    assert [x["name"] for x in desk.get(url, params={"unused": "true"}).json()["results"]] == ["CONGRESS_PC_ROHAN JI.MXF"]
    # a used video can still be picked
    assert desk.post(f"/desk/items/{second}/camera", json={"path": f"{DAY}/BJP_PC_MOHIT JI.MXF"}).status_code == 200


@pytest.mark.parametrize("path", [
    "2026/DECEMBER/22 DEC/../../../../secret.MXF", "../x/y/z.MXF", r"2026/DECEMBER/22 DEC/..\..\x.MXF", "C:/a/b/c.MXF",
    "2026/DECEMBER/22 DEC/NOT_THERE.MXF", "2026/DECEMBER/22 DEC/SIDE.ewc2", "2026/DECEMBER/22 DEC", "a", "2026/DECEMBER/22 DEC/x:ads"])
def test_a_path_that_is_not_a_listed_video_is_refused(desk, drive, path):  # noqa: F811
    drive("REAL.MXF")
    drive("SIDE.ewc2")
    iid = _story("One")
    assert desk.post(f"/desk/items/{iid}/camera", json={"path": path}).status_code == 404
    assert desk.get("/desk/camera/still", params={"path": path}).status_code == 404


def test_only_the_desk_may_change_and_see_it(anon, make_user, drive):
    from tests.integration.conftest import PASSWORD
    drive("REAL.MXF")
    iid = _story("One")
    assert anon.get(f"/desk/items/{iid}/camera").status_code == 401
    assert anon.get("/desk/camera/still", params={"path": f"{DAY}/REAL.MXF"}).status_code == 401
    make_user("rep1", "reporter")
    anon.headers["X-CSRF"] = anon.post("/auth/login", json={"username": "rep1", "password": PASSWORD}).json()["csrf_token"]
    assert anon.get(f"/desk/items/{iid}/camera").status_code == 403
    assert anon.post(f"/desk/items/{iid}/camera", json={"path": f"{DAY}/REAL.MXF"}).status_code == 403
    assert anon.get("/desk/camera/clip", params={"path": f"{DAY}/REAL.MXF"}).status_code == 403


def test_the_feed_text_names_the_video(desk, drive):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    from app.stories import story_text
    drive("REAL.MXF")
    iid = _story("Story", slug="221226_JPR_ONE")
    desk.post(f"/desk/items/{iid}/camera", json={"path": f"{DAY}/REAL.MXF"})
    with session_scope() as db:
        text = story_text(db, db.get(Item, iid), "original", None)
        kill = story_text(db, db.get(Item, iid), "kill", "X")
    assert "\nCamera ingest: " + r"\\ingest\CAMERA INGEST\2026\DECEMBER\22 DEC\REAL.MXF" in text[text.index("(("):]
    assert "Camera ingest" not in kill


def test_a_merged_storys_video_shows_on_the_story_it_went_into(desk, drive):  # noqa: F811
    from sqlalchemy import text

    from app.db import session_scope
    drive("REAL.MXF")
    into, part = _story("One"), _story("Two", key="c2")
    desk.post(f"/desk/items/{part}/camera", json={"path": f"{DAY}/REAL.MXF"})
    with session_scope() as db:
        db.execute(text("UPDATE items SET merged_into = :a, review_state = 'merged' WHERE id = :b"), {"a": into, "b": part})
    assert _linked(desk, into) == ["REAL.MXF"]
    assert desk.get(f"/desk/items/{into}/camera/videos").json()["results"][0]["used_by"] == []
    assert desk.post(f"/desk/items/{into}/camera/remove", json={"path": f"{DAY}/REAL.MXF"}).json()["item"]["camera"] == []
    with session_scope() as db:  # its name is in the merged text: taken off, the scan does not put it back
        db.execute(text("UPDATE items SET body = body || ' REAL' WHERE id = :a"), {"a": into})
    assert _scan() == 0 and _linked(desk, into) == []


def test_the_reporter_portal_and_the_decision_record_never_get_the_camera_paths(desk, drive):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    from app.serialize import item_out
    drive("REAL.MXF")
    iid = _story("One")
    desk.post(f"/desk/items/{iid}/camera", json={"path": f"{DAY}/REAL.MXF"})
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(iid))
        assert "camera" in item_out(item, full=True, desk=True) and "camera" not in item_out(item, full=True)


def test_a_drive_that_is_away_is_said_and_stops_nothing(desk, drive, monkeypatch, caplog):  # noqa: F811
    from app.db import SessionLocal
    from app.services import camera
    from app.tasks import camera_scan
    drive("REAL.MXF")
    iid = _story(NOTE.format("X_Y_LONG_NAME_HERE"))
    desk.post(f"/desk/items/{iid}/camera", json={"path": f"{DAY}/REAL.MXF"})
    os.rename(drive.top, str(drive.top) + "-away")
    camera.clear_cache()
    assert desk.get(f"/desk/items/{iid}/camera").status_code == 502
    assert _linked(desk, iid) == ["REAL.MXF"]  # the story opens as before
    with SessionLocal() as db:
        camera_scan(db, {})
    assert "camera ingest not checked" in caplog.text


def test_a_linked_video_gone_from_the_drive_is_said(desk, drive):  # noqa: F811
    drive("REAL.MXF")
    drive("OTHER.MXF")
    iid = _story("One")
    desk.post(f"/desk/items/{iid}/camera", json={"path": f"{DAY}/REAL.MXF"})
    (drive.top / DAY / "REAL.MXF").unlink()
    assert desk.get(f"/desk/items/{iid}/camera").json()["missing"] == [f"{DAY}/REAL.MXF"]


def test_off_without_a_drive(desk):  # noqa: F811
    iid = _story("One")
    assert "camera" not in desk.get(f"/desk/items/{iid}").json()["item"]
    assert desk.get(f"/desk/items/{iid}/camera").status_code == 404
    assert _scan() == 0


@pytest.mark.parametrize("day", ["22", "22 DEC", "22.12.2026", "22  DEC"])
def test_day_folder_spellings(drive, day):
    from app.services import camera
    drive("REAL.MXF", day)
    drive("WRONG.MXF", "23")
    assert [v.name for v in camera.videos({date(2026, 12, 22)})] == ["REAL.MXF"]
    assert camera.video_at(f"2026/DECEMBER/{day}/REAL.MXF").day == date(2026, 12, 22)


def test_a_picture_and_a_clip_of_a_real_recording(desk, drive):  # noqa: F811
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is not installed")
    drive("CARD", folder=True)
    drive("BROKEN.MXF")
    src = drive.top / DAY / "CARD" / "CONTENTS" / "VIDEO" / "B2.mpg"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=d=5:s=640x360:r=25", str(src)], check=True)
    before = {p: p.stat().st_mtime_ns for p in drive.top.rglob("*")}
    for kind, start in (("still", b"\xff\xd8"), ("clip", b"\x00\x00\x00")):
        r = desk.get(f"/desk/camera/{kind}", params={"path": f"{DAY}/CARD"})
        assert r.status_code == 200 and r.content.startswith(start), r.text[:200]
    assert desk.get("/desk/camera/still", params={"path": f"{DAY}/BROKEN.MXF"}).status_code == 404
    assert {p: p.stat().st_mtime_ns for p in drive.top.rglob("*")} == before  # nothing written on the drive


def test_clearing_old_pictures_never_deletes_a_video(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.services import camera_stills
    monkeypatch.setattr(get_settings(), "camera_still_mb", 0)
    mine, theirs = tmp_path / ("a" * 40 + ".jpg"), tmp_path / "REAL_RECORDING.mp4"
    mine.write_bytes(b"x")
    theirs.write_bytes(b"x")
    camera_stills._prune(tmp_path, keep=tmp_path / "new.jpg")
    assert theirs.exists() and not mine.exists()
