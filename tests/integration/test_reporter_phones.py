"""8 Dec 2026: a reporter can have several WhatsApp numbers, and useful numbers that are not reporters (desk,
offices, officials) are saved by name instead of showing as "Unknown sender"."""
import csv
from argparse import Namespace
from datetime import datetime, timezone


def _reporter(db, name, code, phones=(), email=None):
    from app.config import get_settings
    from app.models import Reporter, ReporterEmail, ReporterPhone
    r = Reporter(org_id=get_settings().org_id, name=name, slug_code=code, email=email)
    r.phones = [ReporterPhone(phone=p, position=i) for i, p in enumerate(phones)]
    r.phone = phones[0] if phones else None
    if email:
        r.emails = [ReporterEmail(email=email)]
    db.add(r)
    db.flush()
    return r


def test_a_message_from_any_of_the_reporters_numbers_finds_the_reporter():
    from app.db import session_scope
    from app.intake import find_reporter
    with session_scope() as db:
        r = _reporter(db, "Anil Rathi", "ANIL", ["919983153889", "919414000001"])
        assert find_reporter(db, phone="919414000001").id == r.id
        assert find_reporter(db, phone="+91 99831 53889").id == r.id
        assert find_reporter(db, phone="919000000009") is None


def test_the_importer_adds_numbers_and_never_steals_one(tmp_path):
    from app.cli import import_reporters
    from app.db import session_scope
    from app.intake import find_reporter
    from app.models import Reporter
    with session_scope() as db:
        _reporter(db, "Anil Rathi", "ANIL", ["919983153889"], email="anil@x.com")
        _reporter(db, "Amit Kumawat", "AMIT", ["919694259428"], email="amit@x.com")
    f = tmp_path / "r.csv"
    with open(f, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["name", "slug_code", "phone", "emails"])
        w.writerow(["Anil Rathi", "ANIL", "9414000002; 09983153889", "anil@x.com"])  # a second number (+ the same one)
        w.writerow(["Someone Else", "SOME", "9694259428", "some@x.com"])  # Amit's number: must be skipped
        w.writerow(["New Person", "NEWP", "98765 43210", ""])  # a reporter with only a phone
    import_reporters(Namespace(csv=str(f), dry_run=False))
    with session_scope() as db:
        anil = db.query(Reporter).filter_by(slug_code="ANIL").one()
        assert anil.phone_list == ["919983153889", "919414000002"]
        assert db.query(Reporter).filter_by(slug_code="SOME").first() is None
        assert find_reporter(db, phone="919876543210").name == "New Person"
        assert find_reporter(db, phone="919694259428").name == "Amit Kumawat"


def test_a_known_number_names_the_sender_but_is_not_a_reporter(tmp_path):
    from app.cli import import_known_numbers
    from app.db import session_scope
    from app.intake import find_reporter, new_item
    f = tmp_path / "k.csv"
    with open(f, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["phone", "name", "kind"])
        w.writerow(["9000007001", "Jatin Sir (Head Assignment)", "desk"])
    import_known_numbers(Namespace(csv=str(f), dry_run=False))
    now = datetime.now(timezone.utc)
    with session_scope() as db:
        assert find_reporter(db, phone="919000007001") is None
        item = new_item(db, source="whatsapp", reporter=None, sender_name="~", sender_contact="919000007001",
                        conversation_key="k1", received_at=now)
        assert item.sender_name == "Jatin Sir (Head Assignment)" and item.reporter_id is None


def test_the_api_saves_several_numbers_and_refuses_a_number_that_is_taken():
    from app.api.desk import _apply_reporter
    from app.db import session_scope
    from fastapi import HTTPException
    import pytest
    with session_scope() as db:
        a = _reporter(db, "A One", "AONE", ["919111111111"])
        b = _reporter(db, "B Two", "BTWO", ["919222222222"])
        _apply_reporter(db, a, {"phones": ["9333333333", "919111111111"]})
        assert a.phone_list == ["919333333333", "919111111111"] and a.phone == "919333333333"
        with pytest.raises(HTTPException) as e:
            _apply_reporter(db, b, {"phones": ["9111111111"]})
        assert e.value.status_code == 409


def test_a_number_with_a_plus_keeps_its_country_and_a_bad_number_is_refused_or_reported(tmp_path, capsys):
    import pytest
    from fastapi import HTTPException

    from app.api.desk import _clean_phones
    from app.cli import import_reporters
    from app.db import session_scope
    from app.models import Reporter
    assert _clean_phones(["+4412345678901", "9876543210", "09876543211"]) == ["4412345678901", "919876543210",
                                                                              "919876543211"]
    with pytest.raises(HTTPException):
        _clean_phones(["98765"])
    f = tmp_path / "r.csv"
    with open(f, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["name", "slug_code", "phone"])
        w.writerow(["Typo Person", "TYPO", "987654321"])  # 9 digits
    import_reporters(Namespace(csv=str(f), dry_run=False))
    assert "is not a phone number" in capsys.readouterr().out
    with session_scope() as db:
        assert db.query(Reporter).filter_by(slug_code="TYPO").one().phone_list == []


def test_an_older_client_replaces_only_the_first_number_and_a_legacy_number_stays_first(tmp_path):
    from app.api.desk import _apply_reporter
    from app.cli import import_reporters
    from app.db import session_scope
    from app.models import Reporter
    with session_scope() as db:
        r = _reporter(db, "Anil Rathi", "ANIL", ["919983153889", "919414000001"], email="anil@x.com")
        _apply_reporter(db, r, {"phone": "9000000001"})  # the old single-number edit
        assert r.phone_list == ["919000000001", "919414000001"]
        _apply_reporter(db, r, {"phone": None})  # drops only the first
        assert r.phone_list == ["919414000001"]
    with session_scope() as db:  # a reporter saved before reporter_phones: only the legacy column is set
        r = _reporter(db, "Old Timer", "OLDT", email="old@x.com")
        r.phone = "919111111111"
    f = tmp_path / "r.csv"
    with open(f, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["name", "slug_code", "phone", "emails"])
        w.writerow(["Old Timer", "OLDT", "9222222222", "old@x.com"])
    import_reporters(Namespace(csv=str(f), dry_run=False))
    with session_scope() as db:
        assert db.query(Reporter).filter_by(slug_code="OLDT").one().phone_list == ["919111111111", "919222222222"]


def test_the_importer_clears_the_sub_district_only_when_the_district_changes(tmp_path):
    from app.cli import import_reporters
    from app.db import session_scope
    from app.models import Reporter
    with session_scope() as db:
        for name, code in (("Badla Zila", "BADLA"), ("Wahi Zila", "WAHI")):
            _reporter(db, name, code, [], email=f"{code.lower()}@x.com")
            r = db.query(Reporter).filter_by(slug_code=code).one()
            r.district_code, r.sub_district = "DNP", "Sikrai"
    f = tmp_path / "r.csv"
    f.write_text("name,slug_code,emails,district_code\nBadla Zila,BADLA,badla@x.com,JPR\nWahi Zila,WAHI,wahi@x.com,DNP\n", encoding="utf-8")
    import_reporters(Namespace(csv=str(f), dry_run=False))
    with session_scope() as db:
        got = {r.slug_code: (r.district_code, r.sub_district) for r in db.query(Reporter)}
        assert got["BADLA"] == ("JPR", None) and got["WAHI"] == ("DNP", "Sikrai")
