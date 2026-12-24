"""A message the reporter edits in WhatsApp shows with its new text, marked edited, and no card of its own; a deleted one
is marked. Real API code, migrations and Postgres."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from test_desk_two_actions import desk  # noqa: F401

NOW = datetime.now(timezone.utc)


def _raw(kind, body, sender, at, mid=None):
    return {"id": mid or f"wamid.{uuid.uuid4().hex}", "from": sender, "timestamp": str(int(at.timestamp())), "type": kind, kind: body}


def _give(*raws, field="messages"):
    from app.api.webhooks import _store
    key = "messages" if field == "messages" else "message_echoes"
    _store({"entry": [{"changes": [{"field": field, "value": {"contacts": [], key: list(raws)}}]}]})


def _edit(orig, new, sender=None, at=None, mid=None):
    inner = new if isinstance(new, dict) else {"type": "text", "text": {"body": new}}
    return _raw("edit", {"original_message_id": orig["id"], "message": inner}, sender or orig["from"], at or NOW, mid)


@pytest.fixture
def sender():
    return "9198" + str(uuid.uuid4().int)[:8]


def _items(sender):
    from sqlalchemy import select

    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        return [str(i) for i in db.scalars(select(Item.id).where(Item.conversation_key == sender).order_by(Item.received_at))]


def _get(desk, iid):  # noqa: F811
    return desk.get(f"/desk/items/{iid}").json()["item"]


def _set(iid, **values):
    from app.db import session_scope
    from app.models import Item
    with session_scope() as db:
        for k, v in values.items():
            setattr(db.get(Item, uuid.UUID(iid)), k, v)


def _first(sender, text="कोटा में सड़क हादसा, दो घायल", minutes=5):
    m = _raw("text", {"body": text}, sender, NOW - timedelta(minutes=minutes))
    _give(m)
    return m


def test_an_edit_takes_the_messages_place(desk, sender):  # noqa: F811
    a = _first(sender)
    iid, = _items(sender)
    before = _get(desk, iid)
    edit = _edit(a, "कोटा में सड़क हादसा, तीन घायल, एक की मौत")
    _give(edit)
    _give(edit)  # Meta may deliver it twice
    assert _items(sender) == [iid]  # no card of its own
    now = _get(desk, iid)
    m, = now["messages"]
    assert m["text"] == now["body"] == now["headline"] == "कोटा में सड़क हादसा, तीन घायल, एक की मौत"
    assert m["edited_at"] and [e["text"] for e in m["edits"]] == ["कोटा में सड़क हादसा, दो घायल"] and not m["edit_left_out"]
    assert now["version"] == before["version"] + 1
    _give(_edit(a, "पुराना", at=NOW - timedelta(minutes=3)))  # an earlier edit that came late
    assert _get(desk, iid)["body"] == now["body"]


def test_only_the_edited_piece_changes_and_words_the_desk_changed_stay(desk, sender):  # noqa: F811
    a, b = _first(sender, "पहला हिस्सा", 6), _first(sender, "दूसरा हिस्सा", 5)
    from app.config import get_settings
    ids = _items(sender)
    if get_settings().whatsapp_merge_seconds and len(ids) == 1:
        _give(_edit(b, "दूसरा नया"))
        assert _get(desk, ids[0])["body"] == "पहला हिस्सा\n\nदूसरा नया"
    _set(ids[0], body="डेस्क ने लिखा")
    _give(_edit(a, "पहला नया"))
    now = _get(desk, ids[0])
    assert now["body"] == "डेस्क ने लिखा"
    first = now["messages"][0]
    assert first["text"] == "पहला नया" and first["edit_left_out"]


def test_a_decided_story_is_left_alone(desk, sender):  # noqa: F811
    a = _first(sender)
    iid, = _items(sender)
    _set(iid, review_state="approved")
    _give(_edit(a, "नया पाठ"))
    now = _get(desk, iid)
    assert now["body"] == "कोटा में सड़क हादसा, दो घायल" and now["messages"][0]["edit_left_out"]


def test_a_caption_is_edited_and_the_video_stays(desk, sender):  # noqa: F811
    v = _raw("video", {"id": "777", "mime_type": "video/mp4", "caption": "पुराना कैप्शन"}, sender, NOW - timedelta(minutes=4))
    _give(v)
    _give(_edit(v, {"type": "video", "video": {"id": "778", "mime_type": "video/mp4", "caption": "नया कैप्शन"}}))
    iid, = _items(sender)
    now = _get(desk, iid)
    assert now["body"] == "नया कैप्शन" and len(now["media"]) == 1


def test_a_corrected_slug_is_read_again(desk, sender):  # noqa: F811
    day = NOW.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime("%d%m%y")
    a = _first(sender, f"{day}_JPR_HADSA_AV_RAM\nखबर")
    iid, = _items(sender)
    assert _get(desk, iid)["reporter_slug"] == f"{day}_JPR_HADSA_AV_RAM"
    _set(iid, slug=f"{day}_JPR_HADSA_AV_RAM", intake_state="ready")
    _give(_edit(a, f"{day}_KOTA_HADSA_AV_RAM\nखबर"))
    now = _get(desk, iid)
    assert now["reporter_slug"] == f"{day}_KOTA_HADSA_AV_RAM" and now["slug"] is None  # built again by its job
    _set(iid, slug="DESK_SLUG", slug_edited=True, intake_state="ready")
    _give(_edit(a, f"{day}_AJMER_HADSA_AV_RAM\nखबर", at=NOW + timedelta(seconds=5)))
    assert _get(desk, iid)["slug"] == "DESK_SLUG"


def test_an_edit_whose_original_is_not_here_is_a_message_and_the_original_adds_nothing(desk, sender):  # noqa: F811
    a = _raw("text", {"body": "पहले का"}, sender, NOW - timedelta(minutes=2))
    _give(_edit(a, "बाद का"))
    _give(a)
    iid, = _items(sender)
    now = _get(desk, iid)
    assert now["body"] == "बाद का" and [m["text"] for m in now["messages"]] == ["बाद का"] and now["messages"][0]["edited_at"]


def test_someone_else_cannot_change_a_message(desk, sender):  # noqa: F811
    a = _first(sender)
    _give(_edit(a, "झूठ", sender="919811111111"))
    assert _get(desk, _items(sender)[0])["body"] == "कोटा में सड़क हादसा, दो घायल"


def test_a_deleted_message_is_marked_and_makes_no_card(desk, sender):  # noqa: F811
    a = _first(sender)
    _give(_raw("revoke", {"original_message_id": a["id"]}, sender, NOW), _raw("revoke", {"original_message_id": "wamid.gone"}, sender, NOW))
    iid, = _items(sender)
    now = _get(desk, iid)
    assert now["messages"][0]["deleted_at"] and now["body"] and len(now["messages"]) == 1


def test_the_album_label_makes_no_card_and_a_poll_says_so(desk, sender):  # noqa: F811
    _give(_raw("unsupported", {"type": "album", "raw_type": "album"}, sender, NOW))
    assert _items(sender) == []
    _give(_raw("unsupported", {"type": "unknown"}, sender, NOW))
    now = _get(desk, _items(sender)[0])
    assert "Ask the reporter to send it again" in now["messages"][0]["text"] and now["body"] == ""


def test_the_newsrooms_own_edit_changes_the_conversation_only(desk, sender):  # noqa: F811
    _first(sender)
    iid, = _items(sender)
    out = {**_raw("text", {"body": "फोटो भेजो"}, "919100000001", NOW - timedelta(minutes=1)), "to": sender}
    _give(out, field="smb_message_echoes")
    _give({**_edit(out, "वीडियो भेजो"), "to": sender}, field="smb_message_echoes")
    now = _get(desk, iid)
    assert [m["text"] for m in now["messages"] if m["direction"] == "out"] == ["वीडियो भेजो"]
    assert now["body"] == "कोटा में सड़क हादसा, दो घायल"


def test_an_edit_after_a_merge_reaches_both_stories(desk, sender):  # noqa: F811
    from app.db import session_scope
    from app.models import Item
    a, other = _first(sender, "पहली खबर", 9), "9198" + str(uuid.uuid4().int)[:8]
    b = _first(other, "दूसरी खबर", 8)
    (x,), (y,) = _items(sender), _items(other)
    _set(x, intake_state="needs_desk", sender_contact=sender)
    _set(y, intake_state="needs_desk", sender_contact=sender)
    r = desk.post("/desk/items/merge", json={"items": [{"id": i, "version": _get(desk, i)["version"]} for i in (x, y)]})
    assert r.status_code == 200, r.text
    _give(_edit(b, "दूसरी नई"))
    assert _get(desk, x)["body"] == "पहली खबर\n\nदूसरी नई"
    assert desk.post(f"/desk/items/{x}/unmerge", json={"version": _get(desk, x)["version"]}).status_code == 200
    with session_scope() as db:
        assert db.get(Item, uuid.UUID(y)).body == "दूसरी नई"
    assert a


def test_an_edit_is_unread_again(sender, make_user):
    from app.db import session_scope
    from app.services import reads
    user = make_user(f"ed{uuid.uuid4().hex[:8]}", "assignment_desk")
    a = _first(sender)
    iid = uuid.UUID(_items(sender)[0])
    with session_scope() as db:
        reads.mark_read(db, user, iid)
    _give(_edit(a, "नया"))
    with session_scope() as db:
        assert reads.unread_counts(db, user, [iid])[iid] == 1


def test_repair_puts_the_old_notes_right(desk, sender):  # noqa: F811
    from app.db import session_scope
    from app.intake import add_message
    from app.services import message_edits

    a = _first(sender)
    iid, = _items(sender)
    lone = _raw("text", {"body": "x"}, sender, NOW)  # its original never came
    other = sender[:-1] + ("1" if sender[-1] != "1" else "2")
    old = [(sender, _edit(a, "सही पाठ")), (other, _raw("unsupported", {"type": "album"}, other, NOW)), (sender + "9", _edit(lone, "अकेला पाठ"))]
    with session_scope() as db:
        for who, raw in old:
            add_message(db, source="whatsapp", external_id=raw["id"], sender_contact=raw["from"], sender_name=None,
                        text=f"[WhatsApp {raw['type']} message: its content did not come through]", received_at=NOW, raw=raw,
                        conversation_key=who, reporter=None, in_body=False)
    dry = message_edits.repair(save=False)
    assert dry["edited"] >= 1 and _get(desk, iid)["body"] != "सही पाठ"  # only counted
    done = message_edits.repair(save=True)
    assert done["edited"] >= 1 and done["own_text"] >= 1 and done["cards_moved"] >= 1
    assert _get(desk, iid)["body"] == "सही पाठ"
    assert _get(desk, _items(other)[0])["kind"] == "not_a_story" and _get(desk, _items(other)[0])["messages"] == []
    assert _get(desk, _items(sender + "9")[0])["body"] == "अकेला पाठ"
    again = message_edits.repair(save=True)
    assert again["edited"] == again["own_text"] == again["cards_moved"] == 0


# --- review findings, 24 Dec 2026 ---------------------------------------------------------------------------------

def _merge_two(desk, a_text="पहली खबर", b_text="दूसरी खबर"):  # noqa: F811
    who, other = ("9198" + str(uuid.uuid4().int)[:8] for _ in range(2))
    a, b = _first(who, a_text, 9), _first(other, b_text, 8)
    (x,), (y,) = _items(who), _items(other)
    _set(x, intake_state="needs_desk", sender_contact=who)
    _set(y, intake_state="needs_desk", sender_contact=who)
    r = desk.post("/desk/items/merge", json={"items": [{"id": i, "version": _get(desk, i)["version"]} for i in (x, y)]})
    assert r.status_code == 200, r.text
    return a, b, x, y


def test_an_unmerge_keeps_an_edit_made_after_the_merge(desk):  # noqa: F811
    a, _, x, _ = _merge_two(desk, "दो घायल")
    _give(_edit(a, "दो घायल, एक की मौत", at=NOW))
    _give(_edit(a, "दो घायल, तीन की मौत", at=NOW + timedelta(seconds=9)))
    assert desk.post(f"/desk/items/{x}/unmerge", json={"version": _get(desk, x)["version"]}).status_code == 200
    now = _get(desk, x)
    assert now["body"] == now["headline"] == "दो घायल, तीन की मौत" and not now["messages"][0]["edit_left_out"]


def test_old_words_that_come_back_are_told_even_inside_the_new_ones(desk, sender):  # noqa: F811
    a = _first(sender, "दो घायल")
    iid, = _items(sender)
    _give(_edit(a, "दो घायल, एक की मौत"))
    _set(iid, body="दो घायल")
    assert _get(desk, iid)["messages"][0]["edit_left_out"]


def test_the_notice_goes_once_the_new_words_are_in(desk, sender):  # noqa: F811
    a = _first(sender)
    iid, = _items(sender)
    _set(iid, body="डेस्क का पाठ")
    _give(_edit(a, "नए शब्द"))
    assert _get(desk, iid)["messages"][0]["edit_left_out"]
    _set(iid, body="डेस्क का पाठ।\nनए  शब्द और")
    assert not _get(desk, iid)["messages"][0]["edit_left_out"]


def test_approve_is_refused_when_the_reporter_changed_it_meanwhile(desk, sender):  # noqa: F811
    a = _first(sender)
    iid, = _items(sender)
    for change in (_edit(a, "तीन की मौत"), _raw("revoke", {"original_message_id": a["id"]}, sender, NOW)):
        read = _get(desk, iid)["version"]
        _give(change)
        r = desk.post(f"/desk/items/{iid}/approve", json={"version": read})
        assert r.status_code == 409 and "changed after you read it" in r.text
    r = desk.post(f"/desk/items/{iid}/approve", json={"version": _get(desk, iid)["version"]})
    assert "changed after you read it" not in r.text


def test_later_changes_reach_the_edit_that_stands_for_its_original(desk, sender):  # noqa: F811
    a = _raw("text", {"body": "पहला"}, sender, NOW - timedelta(minutes=2))
    one = _edit(a, "दूसरा")
    _give(one)
    _give(one)
    _give(_edit(a, "तीसरा", at=NOW + timedelta(seconds=5)))
    _give(_raw("revoke", {"original_message_id": a["id"]}, sender, NOW + timedelta(seconds=9)))
    iid, = _items(sender)
    now = _get(desk, iid)
    m, = now["messages"]
    assert now["body"] == m["text"] == "तीसरा" and m["deleted_at"]


def test_a_delete_that_came_first_marks_the_message(desk, sender):  # noqa: F811
    a = _raw("text", {"body": "हटाया गया"}, sender, NOW - timedelta(minutes=2))
    _give(_raw("revoke", {"original_message_id": a["id"]}, sender, NOW))
    assert _items(sender) == []
    _give(a)
    assert _get(desk, _items(sender)[0])["messages"][0]["deleted_at"]


def test_a_reply_edited_with_no_story_does_not_swallow_the_reply(desk, sender):  # noqa: F811
    out = {**_raw("text", {"body": "फोटो भेजो"}, "919100000001", NOW - timedelta(minutes=1)), "to": sender}
    _give({**_edit(out, "वीडियो भेजो"), "to": sender}, field="smb_message_echoes")
    _first(sender)
    _give(out, field="smb_message_echoes")
    assert [m["text"] for m in _get(desk, _items(sender)[0])["messages"] if m["direction"] == "out"] == ["फोटो भेजो"]


@pytest.mark.parametrize("inner", [{}, {"type": "unsupported", "unsupported": {"type": "unknown"}}])
def test_an_edit_without_its_text_says_so(desk, sender, inner):  # noqa: F811
    a = _first(sender)
    _give(_edit(a, inner))
    texts = [m["text"] for i in _items(sender) for m in _get(desk, i)["messages"]]
    assert len(texts) == 2 and any("did not pass on the new text" in t for t in texts)


def test_a_corrected_slug_searches_the_footage_again(desk, sender):  # noqa: F811
    day = NOW.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime("%d%m%y")
    a = _first(sender, f"{day}_JPR_HADSA_AV_RAM\nखबर")
    iid, = _items(sender)
    _set(iid, footage_status="not_found", intake_state="needs_desk")
    _give(_edit(a, f"{day}_KOTA_HADSA_AV_RAM\nखबर"))
    assert _get(desk, iid)["footage"]["status"] == "waiting"


def test_the_second_of_two_same_messages_is_the_one_edited():
    from app.services.message_edits import swap
    assert swap("क\n\nख\n\nक", "क", "ग", nth=1) == "क\n\nख\n\nग"
    assert swap("क\n\nख", "क", "ग", nth=1) == "ग\n\nख"
    assert swap("कख", "क", "ग") is None


def test_a_caption_added_later_stays_out_of_the_desks_own_text(desk, sender):  # noqa: F811
    v = _raw("video", {"id": "779", "mime_type": "video/mp4"}, sender, NOW - timedelta(minutes=4))
    _give(v)
    iid, = _items(sender)
    _set(iid, body="डेस्क ने लिखा")
    _give(_edit(v, {"type": "video", "video": {"id": "780", "mime_type": "video/mp4", "caption": "कैप्शन"}}))
    now = _get(desk, iid)
    assert now["body"] == "डेस्क ने लिखा" and now["messages"][0]["edit_left_out"]


def test_the_reporter_app_and_the_statistics_never_see_it(desk, sender):  # noqa: F811
    from app.db import session_scope
    from app.intake import add_message, reporter_copy
    from app.models import Item
    from app.serialize import item_out
    raw = _raw("unsupported", {"type": "album"}, sender, NOW - timedelta(minutes=9))
    with session_scope() as db:
        item, _, _ = add_message(db, source="whatsapp", external_id=raw["id"], sender_contact=sender, sender_name=None,
                                 text="[WhatsApp unsupported message: its content did not come through]", raw=raw,
                                 received_at=NOW - timedelta(minutes=9), conversation_key=sender, reporter=None, in_body=False)
        add_message(db, source="whatsapp", external_id="t" + raw["id"], sender_contact=sender, sender_name=None, text="खबर",
                    raw={}, received_at=NOW, conversation_key=sender, reporter=None)
        iid = item.id
    with session_scope() as db:
        item = db.get(Item, iid)
        if len(item.messages) == 2:
            assert reporter_copy(db, item) == ("खबर", "खबर")
        assert not {"edits", "edit_left_out", "changed_at"} & set(item_out(item, full=True)["messages"][0] if item_out(item, full=True)["messages"] else {})


def test_an_edit_that_takes_words_out_is_told_while_they_still_stand(desk, sender):  # noqa: F811
    a = _first(sender, "दो घायल, एक की मौत")
    iid, = _items(sender)
    _set(iid, body="कोटा: दो घायल, एक की मौत। पुलिस मौके पर।")
    _give(_edit(a, "दो घायल"))
    assert _get(desk, iid)["messages"][0]["edit_left_out"]
    _set(iid, body="कोटा: दो घायल। पुलिस मौके पर।")
    assert not _get(desk, iid)["messages"][0]["edit_left_out"]


def test_an_unmerge_gives_back_the_empty_headline_after_an_edit(desk):  # noqa: F811
    _, b, x, _ = _merge_two(desk, "", "पाठ वाली खबर")
    assert _get(desk, x)["headline"] == "पाठ वाली खबर"
    _give(_edit(b, "पाठ वाली नई खबर"))
    assert _get(desk, x)["headline"] == "पाठ वाली नई खबर"
    assert desk.post(f"/desk/items/{x}/unmerge", json={"version": _get(desk, x)["version"]}).status_code == 200
    assert _get(desk, x)["headline"] == ""


def test_a_slug_corrected_while_merged_is_there_after_the_unmerge(desk):  # noqa: F811
    day = NOW.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime("%d%m%y")
    _, b, x, y = _merge_two(desk, "पहली खबर", f"{day}_JPR_HADSA_AV_RAM\nखबर")
    _give(_edit(b, f"{day}_KOTA_HADSA_AV_RAM\nखबर"))
    assert desk.post(f"/desk/items/{x}/unmerge", json={"version": _get(desk, x)["version"]}).status_code == 200
    now = _get(desk, y)
    assert now["reporter_slug"] == f"{day}_KOTA_HADSA_AV_RAM" and now["district"]["code"] != "JPR"


def test_the_repairs_count_does_not_move_a_card_that_gets_its_text(sender):
    from app.db import session_scope
    from app.intake import add_message
    from app.services import message_edits
    raw = _edit(_raw("text", {"body": "x"}, sender, NOW), "अकेला पाठ")
    with session_scope() as db:
        add_message(db, source="whatsapp", external_id=raw["id"], sender_contact=sender, sender_name=None, received_at=NOW, raw=raw,
                    text="[WhatsApp edit message: its content did not come through]", conversation_key=sender, reporter=None, in_body=False)
    from app.models import Item
    with session_scope() as db:
        for i in db.query(Item).filter(Item.conversation_key == sender):
            i.intake_state = "needs_desk"
    dry, real = message_edits.repair(save=False), message_edits.repair(save=True)
    assert dry == real and dry["own_text"] == 1 and dry["cards_moved"] == 0
