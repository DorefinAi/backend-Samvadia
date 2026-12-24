"""Merge stories by hand (desk module B, app/services/merge.py): POST /desk/items/merge and /desk/items/{id}/unmerge,
reject and approve on a merged story, the desk list, duplicates. Real API, migrations and Postgres; no FTP is touched
(uploads go to a local folder)."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from tests.integration.test_desk_decisions import desk  # noqa: F401  (a fixture)
from tests.integration.test_upload_on_approve import _run, local_ftp  # noqa: F401

pytestmark = pytest.mark.usefixtures("slug_date_always_trusted")

NOW = datetime.now(timezone.utc)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "storage_backend", "local")
    monkeypatch.setattr(get_settings(), "local_storage_dir", str(tmp_path / "storage"))
    return tmp_path / "storage"


def _reporter(code="RAM", phone="919800001111"):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Reporter
    with session_scope() as db:
        r = Reporter(org_id=get_settings().org_id, name=code.title(), slug_code=code, city_code="JPR",
                     district_code="JPR", phone=phone)
        db.add(r)
        db.flush()
        return r.id


def _story(body, *, minutes_ago, reporter_id=None, sender="919800001111", source="whatsapp", headline=None,
           slug="081226_JPR_BUS_HADSA_AV_RAM", reporter_slug=None, review_state="pending", intake_state="ready",
           files=1, storage_dir=None, conversation_key=None):
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item, Media, Message
    at = NOW - timedelta(minutes=minutes_ago)
    with session_scope() as db:
        item = Item(org_id=get_settings().org_id, source=source, reporter_id=reporter_id, sender_contact=sender,
                    conversation_key=conversation_key or sender, headline=headline or body[:30], body=body, slug=slug,
                    reporter_slug=reporter_slug, slug_key=(reporter_slug or "").lower().replace("_", "") or None,
                    intake_state=intake_state, review_state=review_state, kind="story", received_at=at,
                    last_message_at=at)
        db.add(item)
        db.flush()
        msg = Message(item_id=item.id, source=source, external_id=f"m-{uuid.uuid4()}", sender_contact=sender,
                      text=body, received_at=at)
        db.add(msg)
        db.flush()
        for n in range(files):
            mid = uuid.uuid4()
            key = f"items/{item.id}/{mid}"
            db.add(Media(id=mid, item_id=item.id, message_id=msg.id, source=source, original_name=f"{body[:8]}{n}.jpg",
                         content_type="image/jpeg", kind="image", state="in_storage", storage_key=key, size_bytes=5,
                         received_at=at))
            if storage_dir is not None:
                path = storage_dir / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"photo")
        return str(item.id)


def _get(desk, item_id):  # noqa: F811
    r = desk.get(f"/desk/items/{item_id}")
    assert r.status_code == 200, r.text
    return r.json()["item"]


def _refs(desk, *ids):  # noqa: F811
    return {"items": [{"id": i, "version": _get(desk, i)["version"]} for i in ids]}


def _merge(desk, *ids, status=200):  # noqa: F811
    r = desk.post("/desk/items/merge", json=_refs(desk, *ids))
    assert r.status_code == status, r.text
    return r.json()


def _audit(action, target_id=None):
    from app.db import session_scope
    from app.models import Audit
    with session_scope() as db:
        q = select(Audit).where(Audit.action == action)
        if target_id:
            q = q.where(Audit.target_id == target_id)
        return [(a.target_id, a.before, a.after) for a in db.scalars(q.order_by(Audit.id))]


def _count(model, **where):
    from sqlalchemy import func

    from app.db import session_scope
    with session_scope() as db:
        q = select(func.count()).select_from(model)
        for k, v in where.items():
            q = q.where(getattr(model, k) == v)
        return db.scalar(q)


# --- merge ----------------------------------------------------------------------------------------------------

def test_two_stories_become_the_earlier_one(desk):  # noqa: F811
    from app.models import Decision, Event
    rid = _reporter()
    a = _story("पहला हिस्सा: बस पलटी", minutes_ago=20, reporter_id=rid, headline="बस हादसा")
    b = _story("दूसरा हिस्सा: पांच घायल", minutes_ago=10, reporter_id=rid, files=2)
    before_a, before_b = _get(desk, a), _get(desk, b)

    out = _merge(desk, b, a)  # any order: the earliest is the target
    item = out["item"]
    assert out["merged"] == [b] and item["id"] == a
    assert item["headline"] == "बस हादसा"  # the target's
    assert item["body"] == "पहला हिस्सा: बस पलटी\n\nदूसरा हिस्सा: पांच घायल"  # received_at order, a blank line between
    assert len(item["media"]) == 3 and len(item["messages"]) == 2
    assert sorted(m["origin_item_id"] or "" for m in item["media"]) == ["", b, b]
    assert [m["origin_item_id"] for m in item["messages"]] == [None, b]
    assert (item["merged_from"], item["merged_count"], item["merged_into"]) == ([b], 1, None)
    assert item["version"] == before_a["version"] + 1

    shown_b = _get(desk, b)
    assert (shown_b["review_state"], shown_b["merged_into"], shown_b["status"]) == ("merged", a, "reviewing")
    assert shown_b["version"] == before_b["version"] + 1 and shown_b["media"] == [] and shown_b["messages"] == []

    [(target, before, after)] = _audit("item.merge")
    assert target == a and before["body"] == "पहला हिस्सा: बस पलटी" and after["merged"] == [b]
    assert before["members"] == {a: {"review_state": "pending", "version": before_a["version"]},
                                 b: {"review_state": "pending", "version": before_b["version"]}}
    assert "footage_status" in before
    assert [(t, bf["review_state"]) for t, bf, _ in _audit("item.merged_into")] == [(b, "pending")]
    assert _count(Decision) == 0  # not a desk decision: no training label
    from app.db import session_scope
    with session_scope() as db:
        changed = {e.payload["item_id"] for e in db.scalars(select(Event).where(Event.type == "item.updated"))}
    assert {a, b} <= changed


def test_three_stories_in_time_order(desk):  # noqa: F811
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    c = _story("three", minutes_ago=10, reporter_id=rid)
    out = _merge(desk, c, a, b)
    assert out["item"]["id"] == a and sorted(out["merged"]) == sorted([b, c])
    assert out["item"]["body"] == "one\n\ntwo\n\nthree"
    assert len(out["item"]["media"]) == 3 and out["item"]["merged_count"] == 2


def test_merging_into_a_story_that_already_holds_others(desk):  # noqa: F811
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    c = _story("three", minutes_ago=10, reporter_id=rid)
    _merge(desk, a, b)
    out = _merge(desk, a, c)
    assert out["item"]["body"] == "one\n\ntwo\n\nthree" and sorted(out["item"]["merged_from"]) == sorted([b, c])


def test_a_newer_story_holding_others_cannot_be_merged_into_an_older_one(desk):  # noqa: F811
    rid = _reporter()
    old = _story("old", minutes_ago=40, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    c = _story("three", minutes_ago=10, reporter_id=rid)
    _merge(desk, b, c)
    out = _merge(desk, old, b, status=409)
    assert out["detail"]["code"] == "already_merged"


@pytest.mark.parametrize("body", ["none", "one", "twice"])
def test_422_for_fewer_than_two_or_a_story_twice(desk, body):  # noqa: F811
    a = _story("one", minutes_ago=10)
    v = _get(desk, a)["version"]
    payload = {"none": {"items": []}, "one": {"items": [{"id": a, "version": v}]},
               "twice": {"items": [{"id": a, "version": v}, {"id": a, "version": v}]}}[body]
    assert desk.post("/desk/items/merge", json=payload).status_code == 422


def test_404_for_an_unknown_story(desk):  # noqa: F811
    a = _story("one", minutes_ago=10)
    r = desk.post("/desk/items/merge", json={"items": [{"id": a, "version": 1}, {"id": str(uuid.uuid4()), "version": 1}]})
    assert r.status_code == 404
    assert _get(desk, a)["review_state"] == "pending"


def _set(item_id, **values):
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        for k, v in values.items():
            setattr(item, k, v)


def _media_on_ftp(item_id):
    from app.db import session_scope
    from app.models import Media
    with session_scope() as db:
        db.scalars(select(Media).where(Media.item_id == uuid.UUID(item_id))).first().state = "on_ftp"


def _story_in_feed(item_id):
    from app.db import session_scope
    from app.models import Item, Story, User
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(item_id))
        user = db.scalar(select(User).limit(1))
        sid = uuid.uuid4()
        db.add(Story(id=sid, org_id=item.org_id, item_id=item.id, version=1, kind="original", slug=item.slug,
                     title=item.slug, description="x", district="Jaipur", guid=f"vartmaan-{sid}-v1", read_seconds=3,
                     state="waiting", created_by=user.id))


@pytest.mark.parametrize("case, code", [
    ("stale", "stale"), ("other_reporter", "different_sender"), ("other_number", "different_sender"),
    ("rejected", "decided"), ("approved", "decided"), ("held", "held"), ("sent_back", "sent_back"),
    ("merged", "already_merged"), ("collecting", "collecting"),
    ("uploading", "on_ftp"), ("on_ftp", "on_ftp"), ("file_on_ftp", "on_ftp"), ("story", "on_ftp"),
])
def test_409_codes(desk, case, code):  # noqa: F811
    rid = None if case == "other_number" else _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    if case == "other_reporter":
        b = _story("two", minutes_ago=20, reporter_id=_reporter("SHYAM", "919800002222"), sender="919800002222")
    elif case == "other_number":
        b = _story("two", minutes_ago=20, sender="+91 98000 02222")
    else:
        b = _story("two", minutes_ago=20, reporter_id=rid)
    refs = _refs(desk, a, b)
    if case == "stale":
        refs["items"][1]["version"] -= 1
    elif case in ("rejected", "approved", "held", "sent_back"):
        _set(b, review_state=case)
    elif case == "merged":
        c = _story("three", minutes_ago=10, reporter_id=rid)
        _merge(desk, b, c)
        refs = _refs(desk, a, c)
    elif case in ("collecting", "uploading", "on_ftp"):
        _set(b, intake_state=case)
    elif case == "file_on_ftp":
        _media_on_ftp(b)
    elif case == "story":
        _story_in_feed(b)
    r = desk.post("/desk/items/merge", json=refs)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == code and r.json()["detail"]["message"]
    assert _get(desk, a)["merged_count"] == 0 and len(_get(desk, a)["media"]) == 1  # nothing moved


def test_one_unknown_sender_with_its_number_written_two_ways(desk):  # noqa: F811
    a = _story("one", minutes_ago=30, sender="919800003333")
    b = _story("two", minutes_ago=20, sender="+91 98000 03333")
    assert _merge(desk, a, b)["item"]["merged_count"] == 1


def test_d6_held_and_sent_back_stories_are_refused_in_the_documented_order(desk):  # noqa: F811
    """D6: only pending stories merge. held / sent_back come after decided and before collecting; held before
    sent_back. The message names the story, as the other 409s do."""
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid, intake_state="collecting")
    b = _story("two", minutes_ago=20, reporter_id=rid, review_state="sent_back")
    c = _story("three", minutes_ago=10, reporter_id=rid, review_state="held", slug="081226_JPR_HELD_AV_RAM")
    r = desk.post("/desk/items/merge", json=_refs(desk, a, b, c))
    assert r.status_code == 409
    assert r.json()["detail"] == {"code": "held", "message": "081226_JPR_HELD_AV_RAM is held; only pending stories "
                                                             "can be merged. Reopen it first."}
    _set(c, review_state="pending")
    r = desk.post("/desk/items/merge", json=_refs(desk, a, b, c))
    assert r.json()["detail"]["code"] == "sent_back" and "sent back to the reporter" in r.json()["detail"]["message"]
    _set(b, review_state="rejected")
    assert desk.post("/desk/items/merge", json=_refs(desk, a, b, c)).json()["detail"]["code"] == "decided"
    assert {_get(desk, i)["merged_count"] for i in (a, b, c)} == {0}


def test_a_story_held_after_its_merge_is_held_again_after_un_merge(desk):  # noqa: F811
    """A merged member keeps the review state it had at the merge (always pending now); an un-merge gives that back."""
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    _merge(desk, a, b)
    _set(a, review_state="held")  # the target can still be parked after the merge
    r = desk.post(f"/desk/items/{a}/unmerge", json={"version": _get(desk, a)["version"]})
    assert r.status_code == 200, r.text
    assert r.json()["restored"] == [{"id": b, "review_state": "pending"}]
    assert _get(desk, a)["review_state"] == "held"


# --- un-merge -----------------------------------------------------------------------------------------------

def test_un_merge_gives_every_story_back_exactly(desk):  # noqa: F811
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid, headline="Bus")
    b = _story("two", minutes_ago=20, reporter_id=rid, files=2)
    c = _story("three", minutes_ago=10, reporter_id=rid)
    keep = ("headline", "body", "review_state", "footage", "merged_into")
    was = {i: _get(desk, i) for i in (a, b, c)}
    _merge(desk, a, b)
    _merge(desk, a, c)
    v = _get(desk, a)["version"]
    edited = desk.patch(f"/desk/items/{a}", json={"version": v, "body": "desk rewrote it"})
    assert edited.status_code == 200

    r = desk.post(f"/desk/items/{a}/unmerge", json={"version": edited.json()["item"]["version"]})
    assert r.status_code == 200, r.text
    out = r.json()
    assert sorted(x["id"] for x in out["restored"]) == sorted([b, c])
    assert {x["review_state"] for x in out["restored"]} == {"pending"}
    assert "lost" in out["message"]  # desk edits made after the merge
    for i in (a, b, c):
        now = _get(desk, i)
        assert {k: now[k] for k in keep} == {k: was[i][k] for k in keep}, i
        assert sorted(m["id"] for m in now["media"]) == sorted(m["id"] for m in was[i]["media"])
        assert [m["id"] for m in now["messages"]] == [m["id"] for m in was[i]["messages"]]
        assert all(m["origin_item_id"] is None for m in now["media"] + now["messages"])
        assert now["merged_count"] == 0
    assert len(_audit("item.unmerge")) == 3  # the target and each story given back

    # merged again after an un-merge: a second un-merge goes back to the same text, not to the first merge's
    _merge(desk, a, b)
    r = desk.post(f"/desk/items/{a}/unmerge", json={"version": _get(desk, a)["version"]})
    assert r.status_code == 200 and _get(desk, a)["body"] == "one"


@pytest.mark.parametrize("case, code", [("plain", "not_merged"), ("stale", "stale"), ("approved", "decided"),
                                        ("story", "on_ftp"), ("uploading", "on_ftp")])
def test_un_merge_is_refused(desk, case, code):  # noqa: F811
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    if case != "plain":
        _merge(desk, a, b)
    version = _get(desk, a)["version"]
    if case == "stale":
        version -= 1
    elif case == "approved":
        _set(a, review_state="approved")
    elif case == "story":
        _story_in_feed(a)
    elif case == "uploading":
        _set(a, intake_state="uploading")
    r = desk.post(f"/desk/items/{a}/unmerge", json={"version": version})
    assert r.status_code == 409 and r.json()["detail"]["code"] == code
    if case != "plain":
        assert _get(desk, b)["review_state"] == "merged"


def test_un_merge_of_an_unknown_story_is_404(desk):  # noqa: F811
    assert desk.post(f"/desk/items/{uuid.uuid4()}/unmerge", json={"version": 1}).status_code == 404


# --- reject and approve on a merged story -----------------------------------------------------------------

def test_reject_on_a_merged_story_gives_the_others_back_pending(desk):  # noqa: F811
    from app.models import Decision
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    _merge(desk, a, b)
    from app.db import session_scope
    from app.models import Audit
    with session_scope() as db:  # an older merge row (before D6 a held story could be merged): still pending after
        row = db.scalar(select(Audit).where(Audit.action == "item.merged_into"))
        row.before = {**row.before, "review_state": "held"}
    r = desk.post(f"/desk/items/{a}/reject", json={"reason": "quality"})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["review_state"] == "rejected" and item["body"] == "one" and len(item["media"]) == 1
    shown_b = _get(desk, b)
    assert (shown_b["review_state"], shown_b["merged_into"], len(shown_b["media"])) == ("pending", None, 1)
    assert _count(Decision) == 1 and _count(Decision, item_id=uuid.UUID(a)) == 1  # only the target's reject


def test_approve_on_a_merged_story_uploads_every_file_and_makes_one_story(local_ftp, storage, desk):  # noqa: F811
    from app.models import Media, Story
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid, storage_dir=storage)
    b = _story("two", minutes_ago=20, reporter_id=rid, files=2, storage_dir=storage,
               slug="081226_JPR_BUS_HADSA_2_AV_RAM")
    _merge(desk, a, b)
    assert desk.post(f"/desk/items/{b}/approve", json={}).status_code == 409  # a merged story takes no decision
    r = desk.post(f"/desk/items/{a}/approve", json={})
    assert r.status_code == 200, r.text
    _run()
    item = _get(desk, a)
    assert item["intake_state"] == "on_ftp" and len(item["media"]) == 3
    assert all(m["state"] == "on_ftp" and m["ftp_path"].startswith(item["ftp_folder"]) for m in item["media"])
    folder = local_ftp / item["ftp_folder"].strip("/")
    assert len(list(folder.iterdir())) == 3
    assert _count(Story) == 1 and _count(Story, item_id=uuid.UUID(a)) == 1
    assert _count(Media, item_id=uuid.UUID(b)) == 0
    from app.db import session_scope
    with session_scope() as db:
        assert "one\n\ntwo" in db.scalar(select(Story)).description  # the merged text, in the one story


# --- the desk list, duplicates ---------------------------------------------------------------------------

def test_the_list_hides_merged_stories_and_counts_stay_right(desk):  # noqa: F811
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    c = _story("other", minutes_ago=10, sender="919800009999")
    _merge(desk, a, b)
    for full in ("false", "true"):
        page = desk.get("/desk/items", params={"full": full}).json()
        assert {i["id"] for i in page["items"]} == {a, c}
        assert page["counts"]["pending"] == 2 and page["counts"]["all"] == 2 and "merged" not in page["counts"]
        assert page["kind_counts"]["story"] == 2
        assert next(i for i in page["items"] if i["id"] == a)["merged_from"] == [b]
    # found through the story it is part of (its text is there now), never on its own
    assert [i["id"] for i in desk.get("/desk/items", params={"q": "two"}).json()["items"]] == [a]


def test_duplicates_between_merged_stories_are_cleared_and_the_target_is_checked_again(desk):  # noqa: F811
    from app.db import session_scope
    from app.models import DuplicateMatch, Item, Job
    from app.services import duplicates
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    c = _story("three", minutes_ago=10, reporter_id=rid)
    ids = {k: uuid.UUID(v) for k, v in (("a", a), ("b", b), ("c", c))}
    with session_scope() as db:
        for x, y in (("a", "b"), ("c", "a"), ("c", "b")):
            db.add(DuplicateMatch(item_id=ids[x], other_id=ids[y], score=0.9, level="possible", found_by="reporter"))
    _merge(desk, a, b)
    with session_scope() as db:
        pairs = {(m.item_id, m.other_id) for m in db.scalars(select(DuplicateMatch))}
        assert pairs == {(ids["c"], ids["a"]), (ids["c"], ids["b"])}  # a-b gone, the others kept
        assert [m["item_id"] for m in duplicates.matches_for(db, [ids["c"]])[ids["c"]]] == [a]  # b is part of a now
        jobs = [j.payload["item_id"] for j in db.scalars(select(Job).where(Job.type == "duplicate_check"))]
    assert jobs == [a]
    with session_scope() as db:  # and the check itself never pairs a story with a merged one
        db.execute(DuplicateMatch.__table__.delete())
        item_c = db.get(Item, ids["c"])
        same = "बस पलटी पांच घायल अस्पताल भर्ती चालक फरार पुलिस जांच " * 3
        item_c.body = db.get(Item, ids["b"]).body = same
        db.flush()
        assert [m.other_id for m in duplicates.check(db, item_c)] == []


def test_a_reporter_slug_is_copied_to_a_target_without_a_slug(desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Item, Job
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid, slug=None, intake_state="needs_desk")
    b = _story("two", minutes_ago=20, reporter_id=rid, reporter_slug="081226_JPR_BUS_HADSA_AV_RAM")
    _merge(desk, a, b)
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(a))
        assert item.reporter_slug == "081226_JPR_BUS_HADSA_AV_RAM" and item.slug_key == "081226jprbushadsaavram"
        assert db.scalar(select(Job).where(Job.type == "finalize_item")).payload["item_id"] == a
    desk.post(f"/desk/items/{a}/unmerge", json={"version": _get(desk, a)["version"]})
    with session_scope() as db:
        assert db.get(Item, uuid.UUID(a)).reporter_slug is None  # what the merge copied goes again


def test_footage_files_are_combined_without_repeats_unless_picked_by_hand(desk):  # noqa: F811
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    files_a = [{"name": "a.mp4", "size": 10, "modified": None}]
    files_b = [{"name": "a.mp4", "size": 10, "modified": None}, {"name": "b.mp4", "size": 7, "modified": None}]
    _set(a, footage_status="found", footage_path="/Jaipur/DEC/081226/BUS", footage_files=files_a, footage_bytes=10)
    _set(b, footage_status="found", footage_path="/Jaipur/DEC/081226/BUS", footage_files=files_b, footage_bytes=17)
    foot = _merge(desk, a, b)["item"]["footage"]
    assert [f["name"] for f in foot["files"]] == ["a.mp4", "b.mp4"] and foot["bytes"] == 17
    desk.post(f"/desk/items/{a}/unmerge", json={"version": _get(desk, a)["version"]})
    assert [f["name"] for f in _get(desk, a)["footage"]["files"]] == ["a.mp4"]  # given back

    _set(a, footage_status="manual")
    foot = _merge(desk, a, b)["item"]["footage"]
    assert [f["name"] for f in foot["files"]] == ["a.mp4"] and foot["status"] == "manual"


def test_footage_taken_off_stays_off_after_a_merge(desk):  # noqa: F811
    rid = _reporter()
    path = "/Jaipur/DEC/081226/BUS"
    files = [{"name": "a.mp4", "size": 10, "modified": None}, {"name": "b.mp4", "size": 7, "modified": None}]
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    _set(b, footage_status="found", footage_path=path, footage_files=files, footage_left_out={"path": path, "names": ["b.mp4"]})
    assert _merge(desk, a, b)["item"]["footage"]["left_out"] == ["b.mp4"]  # taken over with the folder
    desk.post(f"/desk/items/{a}/unmerge", json={"version": _get(desk, a)["version"]})
    assert "left_out" not in _get(desk, a)["footage"] and _get(desk, b)["footage"]["left_out"] == ["b.mp4"]
    _set(a, footage_status="manual", footage_path=path, footage_files=files, footage_left_out={"path": path, "names": ["a.mp4"]})
    assert _merge(desk, a, b)["item"]["footage"]["left_out"] == ["a.mp4", "b.mp4"]  # the same folder: both choices
    desk.post(f"/desk/items/{a}/unmerge", json={"version": _get(desk, a)["version"]})
    assert _get(desk, a)["footage"]["left_out"] == ["a.mp4"]  # given back


def test_an_email_reply_to_a_merged_thread_starts_a_new_story(desk):  # noqa: F811
    from app.db import session_scope
    from app.intake import add_message
    a = _story("one", minutes_ago=30, source="outlook", sender="ram@example.com", conversation_key="thread-a")
    b = _story("two", minutes_ago=20, source="outlook", sender="RAM@example.com", conversation_key="thread-b")
    _merge(desk, a, b)
    with session_scope() as db:
        item, _, created = add_message(db, source="outlook", external_id="reply-1", sender_contact="ram@example.com",
                                       sender_name="Ram", text="more", received_at=NOW, raw={},
                                       conversation_key="thread-b", reporter=None)
        assert created and str(item.id) not in (a, b)
        item, _, created = add_message(db, source="outlook", external_id="reply-2", sender_contact="ram@example.com",
                                       sender_name="Ram", text="more for a", received_at=NOW, raw={},
                                       conversation_key="thread-a", reporter=None)
        assert not created and str(item.id) == a  # the target's own thread still takes replies


# --- review fixes (9 Dec 2026) -------------------------------------------------------------------------------

def _reply(external_id, text, conversation_key, sender="ram@example.com"):
    from app.db import session_scope
    from app.intake import add_message
    with session_scope() as db:
        item, message, created = add_message(db, source="outlook", external_id=external_id, sender_contact=sender,
                                             sender_name="Ram", text=text, received_at=datetime.now(timezone.utc),
                                             raw={}, conversation_key=conversation_key, reporter=None)
        return str(item.id), str(message.id), created


def test_p1_un_merge_keeps_an_email_reply_that_came_after_the_merge(desk):  # noqa: F811
    """P1: a reply in the target's thread after the merge is the reporter's text: an un-merge keeps it (after the
    restored body, on the target), while the desk's own edit after the merge is still lost (LOST_EDITS)."""
    a = _story("one", minutes_ago=30, source="outlook", sender="ram@example.com", conversation_key="thread-a")
    b = _story("two", minutes_ago=20, source="outlook", sender="ram@example.com", conversation_key="thread-b")
    _merge(desk, a, b)
    edited = desk.patch(f"/desk/items/{a}", json={"version": _get(desk, a)["version"], "body": "desk rewrote it"})
    assert edited.status_code == 200
    target, reply_id, created = _reply("reply-after-merge", "तीसरा हिस्सा: अस्पताल", "thread-a")
    assert (target, created) == (a, False)
    assert _get(desk, a)["body"] == "desk rewrote it\n\nतीसरा हिस्सा: अस्पताल"

    r = desk.post(f"/desk/items/{a}/unmerge", json={"version": _get(desk, a)["version"]})
    assert r.status_code == 200, r.text
    assert "lost" in r.json()["message"] and "kept" in r.json()["message"]
    shown_a, shown_b = _get(desk, a), _get(desk, b)
    assert shown_a["body"] == "one\n\nतीसरा हिस्सा: अस्पताल"  # the desk edit went, the reply stayed
    assert [m["text"] for m in shown_a["messages"]] == ["one", "तीसरा हिस्सा: अस्पताल"]
    assert reply_id in [m["id"] for m in shown_a["messages"]]
    assert shown_b["body"] == "two" and [m["text"] for m in shown_b["messages"]] == ["two"]

    # merged again: only what came after THIS merge is added again, the earlier reply is the target's own now
    _set(a, intake_state="ready")  # the reply reopened its intake; closed again (as finalize would)
    _merge(desk, a, b)
    desk.post(f"/desk/items/{a}/unmerge", json={"version": _get(desk, a)["version"]})
    assert _get(desk, a)["body"] == "one\n\nतीसरा हिस्सा: अस्पताल"


def test_p1_merge_records_the_targets_own_messages(desk):  # noqa: F811
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    _merge(desk, a, b)
    [(_, before, _)] = _audit("item.merge")
    assert before["messages"] == [m["id"] for m in _get(desk, a)["messages"] if m["origin_item_id"] is None]


def _portal_on(monkeypatch):
    from app.config import get_settings
    s = get_settings()
    monkeypatch.setattr(s, "portal_pull_enabled", True)
    monkeypatch.setattr(s, "portal_supabase_url", "http://portal.invalid")
    monkeypatch.setattr(s, "portal_service_key", "test-key")


def test_p4_a_merged_portal_story_shows_its_targets_status(desk, monkeypatch):  # noqa: F811
    from app.db import session_scope
    from app.models import Item, Job
    from app.services import portal_cloud
    _portal_on(monkeypatch)
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)  # WhatsApp, same reporter
    b = _story("two", minutes_ago=20, reporter_id=rid, source="portal", conversation_key="portal:sub-b", slug=None)
    _merge(desk, a, b)
    with session_scope() as db:
        member = db.get(Item, uuid.UUID(b))
        fields = portal_cloud.status_fields(db, member)
        assert (fields["status"], fields["status_note"], fields["slug"]) == (
            "with_desk", portal_cloud.MERGED_NOTE, "081226_JPR_BUS_HADSA_AV_RAM")  # the target's slug
        seen = portal_cloud._fingerprint(db, member)
        assert uuid.UUID(a) in seen
        db.execute(Job.__table__.delete())

    r = desk.post(f"/desk/items/{a}/approve", json={})  # a decision on the WhatsApp target
    assert r.status_code == 200, r.text
    with session_scope() as db:
        pushes = [j.payload["item_id"] for j in db.scalars(select(Job).where(Job.type == "portal_status"))]
        assert pushes == [b]  # the member's reporter hears of it
        member = db.get(Item, uuid.UUID(b))
        assert portal_cloud._fingerprint(db, member) != seen  # so a push running now goes again
        assert portal_cloud.status_fields(db, member)["status"] == "approved"
    assert _get(desk, b)["status"] == "published"  # the reporter portal API shows the target's status too


def test_p4_rejected_target_gives_the_member_back_with_its_own_status(desk, monkeypatch):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    from app.services import portal_cloud
    _portal_on(monkeypatch)
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid, source="portal", conversation_key="portal:sub-b2")
    _merge(desk, a, b)
    assert desk.post(f"/desk/items/{a}/reject", json={"reason": "quality"}).status_code == 200
    with session_scope() as db:
        fields = portal_cloud.status_fields(db, db.get(Item, uuid.UUID(b)))
    assert fields["status"] == "with_desk" and fields["status_note"] is None  # un-merged, pending again


def _actions_on(monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "desk_actions", "approve,reject,hold,needs_more,duplicate,reopen")


def test_p5_duplicate_is_refused_for_a_story_holding_merged_ones_and_for_a_merged_original(desk,  # noqa: F811
                                                                                             monkeypatch):
    _actions_on(monkeypatch)
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    other = _story("other", minutes_ago=10, sender="919800009999")
    _merge(desk, a, b)
    r = desk.post(f"/desk/items/{a}/duplicate", json={"duplicate_of": other})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "has_merged"
    r = desk.post(f"/desk/items/{other}/duplicate", json={"duplicate_of": b})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "target_merged"
    assert r.json()["detail"]["merged_into"] == a
    r = desk.post(f"/desk/items/{b}/duplicate", json={"duplicate_of": other})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "merged"
    assert _get(desk, a)["review_state"] == _get(desk, other)["review_state"] == "pending"
    r = desk.post(f"/desk/items/{other}/duplicate", json={"duplicate_of": a})  # the target itself is fine
    assert r.status_code == 200, r.text


def test_d2_the_list_window_and_order_use_a_merge_targets_newest_piece(desk):  # noqa: F811
    """D2: a merge target keeps its earliest received_at; the desk list places it by its newest merged piece. A target
    outside a 1-hour window whose later member is inside is listed (and counted); a plain story is placed as before."""
    rid = _reporter()
    a = _story("one", minutes_ago=90, reporter_id=rid)  # the target: outside the window
    b = _story("two", minutes_ago=20, reporter_id=rid)  # merged into a: inside it
    old = _story("old plain", minutes_ago=80, sender="919800007777")  # outside, nothing merged: stays out
    new = _story("new plain", minutes_ago=30, sender="919800008888")  # inside, as before
    newest = _story("newest plain", minutes_ago=10, sender="919800006666")
    _merge(desk, a, b)
    window = {"from": (NOW - timedelta(hours=1)).isoformat(), "to": (NOW + timedelta(minutes=1)).isoformat()}
    page = desk.get("/desk/items", params=window).json()
    assert [i["id"] for i in page["items"]] == [newest, a, new]  # a at b's time (20 min), between the two
    assert page["counts"]["pending"] == page["counts"]["all"] == 3 and page["kind_counts"]["story"] == 3
    # without a window: every story, newest piece first; the cursor continues on the same time
    page = desk.get("/desk/items", params={"limit": 2}).json()
    assert [i["id"] for i in page["items"]] == [newest, a]
    rest = desk.get("/desk/items", params={"limit": 2, "before": page["next_before"]}).json()
    assert [i["id"] for i in rest["items"]] == [new, old]
    # a window that holds only the target's own (earlier) time: it is placed later now, so not listed there
    early = {"from": (NOW - timedelta(minutes=100)).isoformat(), "to": (NOW - timedelta(minutes=70)).isoformat()}
    page = desk.get("/desk/items", params=early).json()
    assert [i["id"] for i in page["items"]] == [old] and page["counts"]["all"] == 1


def test_p7_the_reject_label_is_the_story_after_the_un_merge(desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Decision
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid, files=2)
    _merge(desk, a, b)
    _set(a, review_state="held")  # parked after the merge (a held story itself cannot be merged, D6)
    assert desk.post(f"/desk/items/{a}/reject", json={"reason": "quality"}).status_code == 200
    with session_scope() as db:
        snap = db.scalar(select(Decision)).snapshot
    assert snap["body"] == "one" and len(snap["media"]) == 1 and len(snap["messages"]) == 1
    assert snap["review_state"] == "held"  # as the desk saw it before the reject


@pytest.mark.parametrize("call", ["edit", "slug_reset", "district", "approve", "reject", "reopen", "footage",
                                  "recheck", "retry_media", "retry_ftp"])
def test_p9_a_merged_story_takes_no_change(desk, make_user, monkeypatch, call):  # noqa: F811
    from fastapi.testclient import TestClient

    from app.db import session_scope
    from app.main import app
    from app.models import Media
    from tests.integration.conftest import PASSWORD
    _actions_on(monkeypatch)  # reopen is switched off by default (and would answer that first)
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    _merge(desk, a, b)
    v = _get(desk, b)["version"]
    client = desk
    if call == "retry_ftp":  # admins only
        make_user("admin1", "admin")
        client = TestClient(app)
        login = client.post("/auth/login", json={"username": "admin1", "password": PASSWORD})
        client.headers["X-CSRF"] = login.json()["csrf_token"]
    if call == "retry_media":  # a file left on the merged story (never happens: a merge moves them all)
        with session_scope() as db:
            m = db.scalars(select(Media).where(Media.item_id == uuid.UUID(a))).first()
            m.item_id, m.origin_item_id, m.state = uuid.UUID(b), None, "failed"
            mid = str(m.id)
    r = {"edit": lambda: client.patch(f"/desk/items/{b}", json={"version": v, "body": "x"}),
         "slug_reset": lambda: client.post(f"/desk/items/{b}/slug/reset"),
         "district": lambda: client.post(f"/desk/items/{b}/district", json={"code": "JPR"}),
         "approve": lambda: client.post(f"/desk/items/{b}/approve", json={}),
         "reject": lambda: client.post(f"/desk/items/{b}/reject", json={"reason": "quality"}),
         "reopen": lambda: client.post(f"/desk/items/{b}/reopen", json={}),
         "footage": lambda: client.put(f"/desk/items/{b}/footage", json={"version": v, "path": None}),
         "recheck": lambda: client.post(f"/desk/items/{b}/footage/recheck"),
         "retry_media": lambda: client.post(f"/desk/media/{mid}/retry"),
         "retry_ftp": lambda: client.post(f"/desk/items/{b}/retry-ftp")}[call]()
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "merged" and r.json()["detail"]["merged_into"] == a
    shown = _get(desk, b)
    assert (shown["review_state"], shown["version"], shown["body"]) == ("merged", v, "two")


def test_m2_a_merged_story_always_has_its_target_and_the_target_cannot_be_deleted(desk):  # noqa: F811
    from sqlalchemy import delete
    from sqlalchemy.exc import IntegrityError

    from app.db import session_scope
    from app.models import Item
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    c = _story("three", minutes_ago=10, reporter_id=rid)
    for values in ({"review_state": "merged"}, {"merged_into": uuid.UUID(a)}):  # one without the other
        with pytest.raises(IntegrityError, match="items_merged_has_target"):
            _set(c, **values)
    _merge(desk, a, b)
    with pytest.raises(IntegrityError, match="items_merged_into_fkey"):
        with session_scope() as db:
            db.execute(delete(Item).where(Item.id == uuid.UUID(a)))
    assert _get(desk, b)["merged_into"] == a


def test_m5_the_downgrade_refuses_while_a_story_is_merged(desk):  # noqa: F811
    import logging

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    import app.db
    from tests.integration.conftest import ROOT
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    _merge(desk, a, b)
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    try:
        with pytest.raises(RuntimeError, match="1 stories are merged into others: un-merge them"):
            command.downgrade(cfg, "0020")
    finally:  # alembic.ini's logging config switches loggers off; later tests read them
        for logger in logging.root.manager.loggerDict.values():
            if isinstance(logger, logging.Logger):
                logger.disabled = False
    assert "merged_into" in {c["name"] for c in inspect(app.db.engine).get_columns("items")}  # nothing changed
    command.upgrade(cfg, "head")  # the newer steps above it had been taken back
    assert _get(desk, b)["review_state"] == "merged"


def test_m6_the_origin_indexes_are_declared_on_the_models():
    from app.models import Media, Message
    for model, name in ((Message, "ix_messages_origin_item"), (Media, "ix_media_origin_item")):
        index = next(i for i in model.__table__.indexes if i.name == name)
        assert [c.name for c in index.columns] == ["origin_item_id"]
        assert str(index.dialect_options["postgresql"]["where"]) == "origin_item_id IS NOT NULL"


def test_m7_the_ops_trace_of_a_merged_story_names_its_target(desk):  # noqa: F811
    from app import opsstatus
    from app.db import session_scope
    from app.jobs import now
    from app.models import Item
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid, slug="081226_JPR_BUS_HADSA_AV_RAM")
    b = _story("two", minutes_ago=20, reporter_id=rid, slug=None)
    _merge(desk, a, b)
    with session_scope() as db:
        [t] = opsstatus.traces(db, [db.get(Item, uuid.UUID(b))], now())
    steps = {s.stage: s for s in t.steps}
    assert steps["desk"].label == "Merged into 081226_JPR_BUS_HADSA_AV_RAM" and steps["desk"].state == "done"
    assert [steps[s].state for s in ("ftp", "feed", "octopus")] == ["skipped"] * 3
    assert t.state == "done" and not t.stuck


# --- round 2 (9 Dec 2026) -------------------------------------------------------------------------------------

def _client_as(make_user, username, role, deny=()):
    """A logged-in client for a new user; deny: permissions switched off for them (owner-console overrides)."""
    from fastapi.testclient import TestClient

    from app.db import session_scope
    from app.main import app
    from app.models import UserPermissionOverride
    from tests.integration.conftest import PASSWORD
    uid = make_user(username, role)
    with session_scope() as db:
        for key in deny:
            db.add(UserPermissionOverride(user_id=uid, permission=key, allowed=False))
    client = TestClient(app)
    login = client.post("/auth/login", json={"username": username, "password": PASSWORD})
    assert login.status_code == 200, login.text
    client.headers["X-CSRF"] = login.json()["csrf_token"]
    return client


def test_r1_reject_of_a_target_locks_it_and_its_members_together_in_id_order(desk, monkeypatch):  # noqa: F811
    from app.services import merge as merge_service
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    c = _story("three", minutes_ago=10, reporter_id=rid)
    _merge(desk, a, b, c)
    calls = []
    real = merge_service.lock
    monkeypatch.setattr(merge_service, "lock", lambda db, ids, org_id=None: calls.append(sorted(set(ids)))
                        or real(db, ids, org_id))
    r = desk.post(f"/desk/items/{a}/reject", json={"reason": "quality"})
    assert r.status_code == 200, r.text
    everyone = sorted(uuid.UUID(i) for i in (a, b, c))
    assert calls[0] == everyone  # the first lock the reject takes holds all three (then the un-merge's, the same)
    assert all(call == everyone for call in calls)
    assert r.json()["message"] == merge_service.LOST_EDITS  # it un-merged: the desk is told what that means


def test_r7_reject_of_a_target_whose_files_are_going_to_the_ftp_keeps_the_merge(desk):  # noqa: F811
    from app.services import merge as merge_service
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    _merge(desk, a, b)
    _set(a, intake_state="uploading")
    r = desk.post(f"/desk/items/{a}/reject", json={"reason": "quality"})
    assert r.status_code == 200, r.text
    assert r.json()["message"] == merge_service.KEPT_MERGED
    item = r.json()["item"]
    assert item["review_state"] == "rejected" and len(item["media"]) == 2  # nothing moved back
    assert _get(desk, b)["review_state"] == "merged" and _get(desk, b)["status"] == "rejected"
    # a plain un-merge is refused for a story with files on the FTP, as for one uploading
    c = _story("x", minutes_ago=40, reporter_id=rid)
    d = _story("y", minutes_ago=35, reporter_id=rid)
    _merge(desk, c, d)
    _media_on_ftp(c)
    r = desk.post(f"/desk/items/{c}/unmerge", json={"version": _get(desk, c)["version"]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "on_ftp"


def test_final1_a_merge_landing_between_the_read_and_the_lock_makes_reject_stale(desk, monkeypatch):  # noqa: F811
    """The reject read no members, then a merge committed before its lock: it must not reject the target alone and
    leave the member hidden as 'merged'. Simulated by the first members read answering from before the merge."""
    from app.services import merge as merge_service
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    _merge(desk, a, b)
    real, reads = merge_service.members_of, []
    monkeypatch.setattr(merge_service, "members_of",
                        lambda db, target_id: (reads.append(target_id), real(db, target_id))[1] if reads
                        else (reads.append(target_id), [])[1])
    r = desk.post(f"/desk/items/{a}/reject", json={"reason": "quality"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "stale", r.text
    assert len(reads) == 2  # read before the lock (stale), read again under it
    assert _get(desk, a)["review_state"] == "pending" and _get(desk, b)["review_state"] == "merged"
    monkeypatch.setattr(merge_service, "members_of", real)
    assert desk.post(f"/desk/items/{a}/reject", json={"reason": "quality"}).status_code == 200  # tried again: fine
    assert _get(desk, b)["review_state"] == "pending"


def test_final2_reject_keeps_the_merge_of_a_target_that_was_in_the_feed(desk):  # noqa: F811
    """A target with a story row (approved once, then back to undecided) cannot be un-merged (409 on_ftp); reject
    must not try to: it keeps the merge and succeeds."""
    from app.services import merge as merge_service
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    _merge(desk, a, b)
    _story_in_feed(a)
    r = desk.post(f"/desk/items/{a}/unmerge", json={"version": _get(desk, a)["version"]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "on_ftp"
    r = desk.post(f"/desk/items/{a}/reject", json={"reason": "quality"})
    assert r.status_code == 200, r.text
    assert r.json()["message"] == merge_service.KEPT_MERGED and r.json()["item"]["review_state"] == "rejected"
    assert _get(desk, b)["review_state"] == "merged" and _get(desk, b)["status"] == "rejected"


def test_r4_last_piece_at_is_kept_by_merge_and_un_merge_and_shown_as_list_at(desk):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    c = _story("three", minutes_ago=10, reporter_id=rid)
    plain = _get(desk, c)
    assert plain["list_at"] == plain["received_at"]  # nothing merged: its own time
    _merge(desk, a, b)
    _merge(desk, a, c)  # a second merge moves it on to the newest piece
    with session_scope() as db:
        assert db.get(Item, uuid.UUID(a)).last_piece_at == db.get(Item, uuid.UUID(c)).received_at
    assert _get(desk, a)["list_at"] == plain["received_at"]
    desk.post(f"/desk/items/{a}/unmerge", json={"version": _get(desk, a)["version"]})
    shown = _get(desk, a)
    assert shown["list_at"] == shown["received_at"]
    with session_scope() as db:
        assert db.get(Item, uuid.UUID(a)).last_piece_at is None


def test_r4_paging_by_list_at_as_the_desk_does_misses_nothing(desk):  # noqa: F811
    """The desk pages with before = a millisecond past the oldest list_at it has (not received_at): every story comes
    once, a merge target included, and the counts match the list."""
    rid = _reporter()
    target = _story("target", minutes_ago=120, reporter_id=rid)
    member = _story("member", minutes_ago=15, reporter_id=rid)
    plain = [_story(f"plain {n}", minutes_ago=m, sender=f"91980000{n:04d}") for n, m in enumerate((5, 10, 20, 30, 60))]
    _merge(desk, target, member)
    seen, before = [], None
    while True:
        params = {"limit": 2, **({"before": before} if before else {})}
        page = desk.get("/desk/items", params=params).json()
        new = [i for i in page["items"] if i["id"] not in seen]
        seen += [i["id"] for i in new]
        if len(page["items"]) < 2:
            break
        oldest = min(datetime.fromisoformat(i["list_at"]) for i in page["items"])
        before = (oldest + timedelta(milliseconds=1)).isoformat()
        if not new:
            break
    assert seen == [plain[0], plain[1], target, plain[2], plain[3], plain[4]]  # target at member's 15 minutes
    assert page["counts"]["all"] == 6


def test_r5_a_message_joins_the_story_whose_window_holds_it(desk, monkeypatch):  # noqa: F811
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "whatsapp_merge_seconds", 300)  # the automatic window (off by default since 19 Dec)
    from app.db import session_scope
    from app.intake import add_message
    from app.models import Item
    start = NOW - timedelta(hours=1)

    def wa(text, at):
        with session_scope() as db:
            item, _, _ = add_message(db, source="whatsapp", external_id=f"w-{uuid.uuid4()}", sender_contact="9198",
                                     sender_name="Ram", text=text, received_at=at, raw={}, conversation_key="9198",
                                     reporter=None)
            return item.id

    first = wa("first", start)
    second = wa("second", start + timedelta(minutes=6))  # outside the first's window: its own story
    assert first != second
    with session_scope() as db:  # the second story was delivered first but sent later: both still collecting
        assert {i.intake_state for i in db.query(Item)} == {"collecting"}
    # 4 minutes after the first: inside the first's window, and within one window before the second
    assert wa("between", start + timedelta(minutes=4)) == first
    # 30 s before the second, 5.5 minutes after the first: only the second can take it (stamped before it)
    assert wa("just before second", start + timedelta(minutes=5, seconds=30)) == second


def test_r6_merge_is_refused_while_another_story_is_a_duplicate_of_a_member(desk, monkeypatch):  # noqa: F811
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid, slug="081226_JPR_TWO_AV_RAM")
    copy = _story("copy", minutes_ago=10, sender="919800005555", slug="081226_JPR_COPY_AV_RAM")
    _set(copy, review_state="duplicate", duplicate_of=uuid.UUID(b))
    out = _merge(desk, a, b, status=409)
    assert out["detail"]["code"] == "has_duplicates"
    assert "081226_JPR_COPY_AV_RAM is marked a duplicate of 081226_JPR_TWO_AV_RAM" in out["detail"]["message"]
    # a duplicate of the target is fine: the target stays a story in the list
    _set(copy, duplicate_of=uuid.UUID(a))
    assert _merge(desk, a, b)["merged"] == [b]


def test_r8_merged_is_not_a_desk_state_in_meta_counts_or_filters(desk):  # noqa: F811
    meta = desk.get("/desk/meta").json()
    assert "merged" not in meta["review_states"] and "pending" in meta["review_states"]
    assert desk.get("/desk/items", params={"review_state": "merged"}).status_code == 422
    assert "merged" not in desk.get("/desk/items").json()["counts"]


def test_s1_a_story_of_another_organisation_is_just_not_found(desk):  # noqa: F811
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    _set(b, org_id=uuid.uuid4())
    out = _merge(desk, a, b, status=404)
    assert out["detail"] == "Story not found."
    r = desk.post(f"/desk/items/{b}/unmerge", json={"version": 1})
    assert r.status_code == 404 and r.json()["detail"] == "Story not found."
    assert _get(desk, a)["merged_count"] == 0


def test_s2_merge_messages_name_a_story_by_slug_or_short_id_never_its_text(desk):  # noqa: F811
    rid = _reporter()
    a = _story("पहला हिस्सा", minutes_ago=30, reporter_id=rid, slug=None, headline="गोपनीय सूत्र का नाम")
    b = _story("two", minutes_ago=20, reporter_id=rid)
    _set(a, review_state="held")
    out = _merge(desk, a, b, status=409)
    assert out["detail"]["message"].startswith(f"story {a[:8]} is held")
    assert "गोपनीय" not in out["detail"]["message"]


def test_s3_merge_fields_only_for_callers_who_may_open_the_inbox(desk, make_user):  # noqa: F811
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid)
    b = _story("two", minutes_ago=20, reporter_id=rid)
    _merge(desk, a, b)
    viewer = _client_as(make_user, "dash1", "assignment_desk", deny=("page.inbox",))
    page = viewer.get("/desk/items").json()
    row = next(i for i in page["items"] if i["id"] == a)
    assert not {"merged_into", "merged_from", "merged_count"} & row.keys()
    assert row["list_at"]  # the paging field is there for everyone who lists
    assert next(i for i in desk.get("/desk/items").json()["items"] if i["id"] == a)["merged_from"] == [b]
    # the 409 for a merged story: which story it was merged into only for the inbox
    r = viewer.post(f"/desk/items/{b}/slug/reset")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "merged" and "merged_into" not in r.json()["detail"]
    r = desk.post(f"/desk/items/{b}/slug/reset")
    assert r.json()["detail"]["merged_into"] == a


def test_s6_a_phone_entry_longer_than_20_characters_is_refused(desk, make_user):  # noqa: F811
    from app.cli import _row_phones
    admin = _client_as(make_user, "admin2", "admin")
    body = {"name": "Ram Lal", "slug_code": "RAML", "phones": ["+91 98000 11111", "9" * 21]}
    r = admin.post("/desk/reporters", json=body)
    assert r.status_code == 422 and "20" in r.text
    body["phones"] = ["+91 98000 11111", "+91 98000 22222"]
    assert admin.post("/desk/reporters", json=body).status_code == 200
    good, bad = _row_phones({"phones": "9800033333; " + "9" * 21})
    assert good == ["919800033333"] and bad == ["9" * 21]


def test_r2_a_story_without_a_district_is_measured_with_the_longest_district_folder(monkeypatch):
    from types import SimpleNamespace

    from app.config import get_settings
    from app.db import session_scope
    from app.intake import save_path_note
    from app.services import districts as district_service
    from app.services import ftp
    s = get_settings()
    monkeypatch.setattr(s, "ftp_host", "ftp.invalid")
    monkeypatch.setattr(s, "ftp_district_writes", True)
    monkeypatch.setattr(s, "ftp_upload_dir", "")
    with session_scope() as db:
        folders = [d.ftp_folder for d in district_service.load(db) if d.ftp_folder]
        # a slug one character too long under the longest district's day folder, which fits under FTP_BASE_DIR
        worst = ftp.likely_folder(None, "X", folders)
        assert worst.endswith("/SEPTEMBER/DDMMYY/X") and len(worst) > len(ftp.likely_folder(None, "X"))
        slug = "S" * (s.ftp_path_max + 1 - ftp.disk_path_length(worst) + 1)
        assert ftp.disk_path_length(ftp.likely_folder(None, slug, folders)) == s.ftp_path_max + 1
        assert ftp.path_too_long(ftp.likely_folder(None, slug)) is None  # FTP_BASE_DIR: fits
        story = SimpleNamespace(district=None)
        monkeypatch.setattr(s, "district_at_approve", True)
        assert "characters" in save_path_note(db, story, slug)  # picked at Approve: the worst case is measured
        monkeypatch.setattr(s, "district_at_approve", False)
        assert save_path_note(db, story, slug) is None  # no district coming: FTP_BASE_DIR, as before


def test_r2_files_already_in_the_folder_mean_a_warning_not_a_park(desk, monkeypatch):  # noqa: F811
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item, Media
    from app.tasks import _park_long_path
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid, files=2, intake_state="uploading")
    folder = "/Vartamaan_DND/081226_JPR_BUS_HADSA_AV_RAM"
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(a))
        item.ftp_folder = folder
        first = db.query(Media).filter(Media.item_id == item.id).first()
        first.state, first.ftp_path = "on_ftp", f"{folder}/x.jpg"
    monkeypatch.setattr(get_settings(), "ftp_path_max", 60)  # now every path is "too long"
    with session_scope() as db:
        item = db.get(Item, uuid.UUID(a))
        assert _park_long_path(db, item) is False and _park_long_path(db, item) is False
        assert (item.intake_state, item.ftp_folder) == ("uploading", folder)  # kept: paths there already work
        assert item.intake_note.startswith("Warning: The FTP path would be") and item.intake_note.count("Warning") == 1


def test_r2_a_slug_edit_whose_renamed_folder_is_too_long_is_refused(desk, monkeypatch):  # noqa: F811
    from app.config import get_settings
    rid = _reporter()
    a = _story("one", minutes_ago=30, reporter_id=rid, intake_state="ready")
    _set(a, ftp_folder="/Jaipur/DEC/081226/081226_JPR_BUS_HADSA_AV_RAM")
    monkeypatch.setattr(get_settings(), "ftp_disk_root", "D:\\" + "R" * 60)
    long_slug = "081226_JPR_" + "A" * 130 + "_AV_RAM"
    v = _get(desk, a)["version"]
    r = desk.patch(f"/desk/items/{a}", json={"version": v, "slug": long_slug})
    assert r.status_code == 422 and "Type a shorter slug" in r.text and "Nothing was saved" not in r.text
    assert _get(desk, a)["slug"] == "081226_JPR_BUS_HADSA_AV_RAM"
    r = desk.patch(f"/desk/items/{a}", json={"version": v, "slug": "081226_JPR_BUS_PALTI_AV_RAM"})
    assert r.status_code == 200  # a short one renames as before


def test_r3_migration_0021_is_safe_to_run_again_and_leaves_everything_valid(stack):
    import logging

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    import app.db
    from tests.integration.conftest import ROOT
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    try:
        command.downgrade(cfg, "0020")
        command.upgrade(cfg, "head")
        with app.db.engine.begin() as conn:  # step 1 run again on top of itself (as after a timed-out step 2)
            conn.execute(text("UPDATE alembic_version SET version_num = '0020'"))
        command.upgrade(cfg, "head")
    finally:
        for logger in logging.root.manager.loggerDict.values():
            if isinstance(logger, logging.Logger):
                logger.disabled = False
    with app.db.engine.connect() as conn:
        bad = conn.execute(text(
            "SELECT conname FROM pg_constraint WHERE conname IN ('items_merged_into_fkey', "
            "'items_not_merged_into_self', 'items_merged_has_target', 'items_review_state_check', "
            "'messages_origin_item_id_fkey', 'media_origin_item_id_fkey') AND NOT convalidated")).all()
        indexes = dict(conn.execute(text(
            "SELECT c.relname, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname IN "
            "('items_merged_into_idx', 'ix_messages_origin_item', 'ix_media_origin_item', 'items_list_at_idx')")).all())
        fks = conn.execute(text("SELECT count(*) FROM pg_constraint WHERE contype = 'f' AND conrelid = 'items'::regclass "
                                "AND conname LIKE '%merged_into%'")).scalar()
    assert bad == [] and fks == 1
    assert indexes == {"items_merged_into_idx": True, "ix_messages_origin_item": True, "ix_media_origin_item": True,
                       "items_list_at_idx": True}
