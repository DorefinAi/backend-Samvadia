"""The desk's footage search: name matching, the date window, and that it only reads the days asked for."""
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from app.api import desk
from app.services import footage, footage_search
from app.services.districts import District
from app.services.ftp import Entry

DAY = date(2026, 11, 25)
TREE = {
    "/D": ["NOV/"],
    "/D/NOV": ["251126/", "261126/", "201126/"],
    "/D/NOV/251126": ["251126_AJM_PATWARI_ACB_TRAP_AV_X/", "251126_AJM_HADSA_AV_Y/", "acb patwari byte.mp4",
                      "half.mp4.part", "पटवारी रिश्वत/"],
    "/D/NOV/261126": ["261126_AJM_MELA_AV_Z/"],
    "/D/NOV/201126": ["201126_AJM_PATWARI_OLD_AV_X/"],
}


class FakeRemote:
    """{path: [names]}; a name ending in / is a folder. Records which folders were read."""

    def __init__(self, tree):
        self.tree, self.read = tree, []

    def scan(self, path):
        self.read.append(path)
        return [Entry(n.rstrip("/"), n.endswith("/")) for n in self.tree.get(path, [])]


@pytest.fixture(autouse=True)
def _fresh_cache():
    footage.clear_cache()
    yield
    footage.clear_cache()


def _search(query="", days=1, hint="", limit=footage_search.MAX_RESULTS, folder="D"):
    remote = FakeRemote(TREE)
    district = District("T", "Test", "", (), folder, {})
    results, total = footage_search.search(footage.Lister(remote, ttl=0), district,
                                           dates=footage_search.search_dates(DAY, None, days), query=query,
                                           hint=hint, limit=limit)
    return [e.name for _, e in results], total, remote


def test_words_match_in_any_order_across_separators_and_case():
    names, total, _ = _search("acb PATWARI")
    assert sorted(names) == ["251126_AJM_PATWARI_ACB_TRAP_AV_X", "acb patwari byte.mp4"]
    assert total == 2


def test_every_word_must_be_in_the_name():
    assert _search("patwari hadsa")[0] == []


def test_hindi_query_matches_hindi_and_latin_names():
    assert sorted(_search("पटवारी")[0]) == sorted(
        ["पटवारी रिश्वत", "251126_AJM_PATWARI_ACB_TRAP_AV_X", "acb patwari byte.mp4"])


@pytest.mark.parametrize("hindi, latin", [("जलभराव", "PAVTA_JALBHARAV_AV"), ("पटवारी", "ajm_patwari_trap")])
def test_hindi_query_matches_a_latin_name_despite_the_vowel_spelling(hindi, latin):
    typed = footage_search._typed(hindi)
    assert all(footage_search._holds(footage_search.normalise(latin), False, w, h) for w, h in typed)


def test_latin_words_keep_their_vowels():
    assert not footage_search._holds("mela", False, "mal", False)


def test_only_the_asked_days_are_read():
    names, _, remote = _search("patwari old")
    assert names == []
    assert "/D/NOV/201126" not in remote.read


def test_widening_the_days_finds_older_folders():
    assert _search("patwari old", days=7)[0] == ["201126_AJM_PATWARI_OLD_AV_X"]


def test_never_opens_story_folders():
    _, _, remote = _search("patwari", days=7)
    assert not any(p.count("/") > 3 for p in remote.read)


def test_no_words_lists_everything_best_slug_match_first_without_part_files():
    names, total, _ = _search(hint="251126_AJM_HADSA_AV_Y")
    assert names[0] == "251126_AJM_HADSA_AV_Y"
    assert "half.mp4.part" not in names
    assert total == 5


def test_symbols_only_returns_nothing():
    assert _search("___")[:2] == ([], 0)


def test_limit_keeps_the_total():
    names, total, _ = _search(limit=2)
    assert len(names) == 2 and total == 5


def test_district_without_a_folder():
    assert _search(folder=None)[:2] == ([], 0)


def test_slug_date_adds_its_own_window():
    dates = footage_search.search_dates(DAY, "2026-11-20", 1)
    assert date(2026, 11, 19) in dates and date(2026, 11, 26) in dates and date(2026, 11, 23) not in dates


def test_bad_slug_date_is_ignored():
    assert footage_search.search_dates(DAY, "not-a-date", 0) == {DAY}


# --- review fixes -------------------------------------------------------------------------------------------

MONTH_TREE = {
    "/D": ["NOVEMBER 2026/"],
    "/D/NOVEMBER 2026": ["PATWARI_TRAP/", "251126/"],
    "/D/NOVEMBER 2026/PATWARI_TRAP": ["VID001.mp4"],
    "/D/NOVEMBER 2026/251126": [],
}


def _run(tree, **kwargs):
    district = District("T", "Test", "", (), "D", {})
    results, total = footage_search.search(footage.Lister(FakeRemote(tree), ttl=0), district,
                                           dates=footage_search.search_dates(DAY, None, 1), **kwargs)
    return [path for path, _ in results], total


def test_a_story_folder_without_digits_in_a_month_folder_is_found():
    assert _run(MONTH_TREE, query="patwari")[0] == ["/D/NOVEMBER 2026/PATWARI_TRAP"]


def test_date_folders_are_not_offered_as_results():
    assert "/D/NOVEMBER 2026/251126" not in _run(MONTH_TREE)[0]


def test_a_hindi_slug_ranks_a_latin_named_folder_first():
    others = [f"251126_OTHER_{i}/" for i in range(5)]
    tree = {"/D": ["NOV/"], "/D/NOV": ["251126/"],
            "/D/NOV/251126": [*others, "251126_AJM_PATWARI_JALBHARAV_AV/"]}
    paths, _ = _run(tree, hint="पटवारी जलभराव", limit=1)
    assert paths == ["/D/NOV/251126/251126_AJM_PATWARI_JALBHARAV_AV"]


@pytest.mark.parametrize("fresh, found", [(False, 0), (True, 1)])
def test_fresh_reads_the_ftp_again_instead_of_the_cache(monkeypatch, fresh, found):
    """The route: after an upload, only fresh=true sees it while the old listing is still cached."""
    tree = {"/D": ["NOV/"], "/D/NOV": ["251126/"], "/D/NOV/251126": []}
    remote = FakeRemote(tree)
    remote.close = lambda: None
    item = SimpleNamespace(district_code="T", parsed=None, reporter_slug=None, slug=None,
                           received_at=datetime(2026, 11, 25, 6, 0, tzinfo=timezone.utc))
    db = SimpleNamespace(get=lambda model, key: item, commit=lambda: None)
    monkeypatch.setattr(desk, "_connect", lambda: remote)
    monkeypatch.setattr(desk.district_service, "load", lambda _db: [District("T", "Test", "", (), "D", {})])
    ask = lambda again: desk.search_footage(uuid.uuid4(), q="patwari", days=1, district=None, fresh=again,
                                            caller=None, db=db)
    assert ask(False)["total"] == 0
    tree["/D/NOV/251126"] = ["251126_PATWARI/"]  # the reporter uploads
    assert ask(fresh)["total"] == found


# --- the route: logins, the parallel limit, errors (review fixes 2) -----------------------------------------

class CountingConnect:
    """desk._connect stand-in: counts FTP logins."""

    def __init__(self, tree, fail=None):
        self.tree, self.fail, self.logins = tree, fail, 0

    def __call__(self):
        self.logins += 1
        if self.fail:
            raise self.fail
        remote = FakeRemote(self.tree)
        remote.close = lambda: None
        return remote


def _route(monkeypatch, connect, *, district="T", item_district="T", parsed=None, item=True, fresh=False,
           received=datetime(2026, 11, 25, 6, 0, tzinfo=timezone.utc)):
    story = SimpleNamespace(district_code=item_district, parsed=parsed, reporter_slug=None, slug=None,
                            received_at=received)
    db = SimpleNamespace(get=lambda model, key: story if item else None, commit=lambda: None)
    monkeypatch.setattr(desk, "_connect", connect)
    monkeypatch.setattr(desk.district_service, "load",
                        lambda _db: [District("T", "Test", "", (), "D", {}), District("N", "No folder", "", (), None, {})])
    return desk.search_footage(uuid.uuid4(), q="patwari", days=1, district=district, fresh=fresh, caller=None, db=db)


def test_a_search_answered_from_the_cache_does_not_log_in(monkeypatch):
    connect = CountingConnect(TREE)
    first = _route(monkeypatch, connect)["total"]
    assert first > 0 and connect.logins == 1
    assert _route(monkeypatch, connect)["total"] == first  # every folder cached now
    assert connect.logins == 1


def test_fresh_logs_in_again(monkeypatch):
    connect = CountingConnect(TREE)
    _route(monkeypatch, connect)
    _route(monkeypatch, connect, fresh=True)
    assert connect.logins == 2


def test_too_many_searches_at_once_is_a_503(monkeypatch):
    from fastapi import HTTPException
    monkeypatch.setattr(footage_search, "_searches", footage_search.threading.BoundedSemaphore(1))
    monkeypatch.setattr(footage_search, "SEARCH_WAIT_SECONDS", 0.01)
    footage_search._searches.acquire()  # one search already running
    try:
        with pytest.raises(HTTPException) as e:
            _route(monkeypatch, CountingConnect(TREE))
        assert e.value.status_code == 503
    finally:
        footage_search._searches.release()


def test_the_slot_is_given_back_after_a_failure(monkeypatch):
    from fastapi import HTTPException
    monkeypatch.setattr(footage_search, "_searches", footage_search.threading.BoundedSemaphore(1))
    monkeypatch.setattr(footage_search, "SEARCH_WAIT_SECONDS", 0.01)
    for _ in range(3):  # a leaked place would make the second one a 503
        with pytest.raises(HTTPException) as e:
            _route(monkeypatch, CountingConnect(TREE, fail=OSError("refused")))
        assert e.value.status_code == 502


def test_a_failing_close_does_not_hide_the_answer(monkeypatch):
    remote = FakeRemote(TREE)

    def broken_close():
        raise EOFError("QUIT failed")
    remote.close = broken_close
    assert _route(monkeypatch, lambda: remote)["total"] > 0


@pytest.mark.parametrize("parsed", [["2026-11-20"], "2026-11-20", 5])
def test_a_stored_slug_that_is_not_an_object_is_ignored(monkeypatch, parsed):
    assert _route(monkeypatch, CountingConnect(TREE), parsed=parsed)["total"] > 0


def test_ftp_unreachable_keeps_its_own_502(monkeypatch):
    from fastapi import HTTPException

    def unreachable():
        raise HTTPException(502, "The FTP server cannot be reached: OSError.")
    with pytest.raises(HTTPException) as e:
        _route(monkeypatch, unreachable)
    assert (e.value.status_code, e.value.detail) == (502, "The FTP server cannot be reached: OSError.")


def test_a_failed_read_is_a_502_and_is_logged(monkeypatch, caplog):
    from fastapi import HTTPException

    class Broken(FakeRemote):
        def scan(self, path):
            raise EOFError("connection dropped")
    remote = Broken(TREE)
    remote.close = lambda: None
    with pytest.raises(HTTPException) as e:
        _route(monkeypatch, lambda: remote)
    assert e.value.status_code == 502 and "EOFError" in e.value.detail
    assert any("footage search failed" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("kwargs, status", [
    ({"item": False}, 404),
    ({"district": None, "item_district": None}, 422),  # the story has no district and none was chosen
    ({"district": "N"}, 422),  # a district with no FTP folder
    ({"district": "ZZ"}, 422),  # an unknown district
])
def test_route_refusals(monkeypatch, kwargs, status):
    from fastapi import HTTPException
    connect = CountingConnect(TREE)
    with pytest.raises(HTTPException) as e:
        _route(monkeypatch, connect, **kwargs)
    assert e.value.status_code == status
    assert connect.logins == 0  # refused before any FTP login


@pytest.mark.parametrize("value", [20261120, ["2026-11-20"], {"d": 1}, ""])
def test_a_slug_date_that_is_not_text_is_ignored(value):
    assert footage_search.search_dates(DAY, value, 0) == {DAY}


def test_received_day_is_the_ist_day():
    late = datetime(2026, 11, 25, 20, 0, tzinfo=timezone.utc)  # 01:30 on the 26th in India
    assert footage_search.received_day_of(late) == date(2026, 11, 26)


def test_a_two_letter_hindi_remainder_matches_nothing():
    assert not footage_search._holds("baba", True, "aav", False)  # "aav" without its a's is "v": too short
