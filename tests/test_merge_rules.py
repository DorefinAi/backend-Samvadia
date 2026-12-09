"""The merge service's rules that need no database (app/services/merge.py)."""
import uuid
from types import SimpleNamespace

from app.services.merge import MergeError, _combine_footage, _contact, _same_sender


def _item(reporter_id=None, sender=None):
    return SimpleNamespace(reporter_id=reporter_id, sender_contact=sender)


def test_one_sender():
    r1, r2 = uuid.uuid4(), uuid.uuid4()
    assert _same_sender([_item(r1, "919800000001"), _item(r1, "ram@example.com")])  # one reporter, two channels
    assert not _same_sender([_item(r1), _item(r2)])
    assert not _same_sender([_item(r1), _item(None, "919800000001")])  # a reporter and an unknown sender
    assert _same_sender([_item(None, "919800000001"), _item(None, "+91 98000 00001")])  # digits compared
    assert not _same_sender([_item(None, "919800000001"), _item(None, "919800000002")])
    assert _same_sender([_item(None, "Ram@Example.com"), _item(None, "ram@example.com ")])
    assert not _same_sender([_item(None, "a@x.com"), _item(None, "b@x.com")])  # not "no digits == no digits"
    assert not _same_sender([_item(None, None), _item(None, "")])  # nothing to compare: not one sender


def test_contact_forms():
    assert _contact(" +91-98000 00001 ") == "919800000001" and _contact("RAM@X.COM") == "ram@x.com"
    assert _contact(None) == ""


def test_error_detail_shape():
    assert MergeError(409, "stale", "Reload.").detail() == {"code": "stale", "message": "Reload."}
    assert MergeError(404, "not_found", "Story not found.").detail() == "Story not found."


def _foot(status, path=None, files=(), size=0):
    return SimpleNamespace(footage_status=status, footage_path=path, footage_files=list(files), footage_bytes=size,
                           footage_checked_at=None, footage_wait_until=None)


def test_footage_of_another_folder_is_left_out_and_a_story_without_takes_the_first():
    target = _foot("found", "/Jaipur/A", [{"name": "a.mp4", "size": 1}], 1)
    _combine_footage(target, [_foot("found", "/Jaipur/B", [{"name": "b.mp4", "size": 2}], 2)])
    assert [f["name"] for f in target.footage_files] == ["a.mp4"] and target.footage_bytes == 1

    none = _foot("not_found")
    _combine_footage(none, [_foot("found", "/Jaipur/B", [{"name": "b.mp4", "size": 2}], 2)])
    assert (none.footage_status, none.footage_path, none.footage_bytes) == ("found", "/Jaipur/B", 2)

    empty = _foot("manual")  # picked by hand: never changed
    _combine_footage(empty, [_foot("found", "/Jaipur/B", [{"name": "b.mp4", "size": 2}], 2)])
    assert empty.footage_files == []
