"""contact-match/link_contacts.py: approved pairs into the reporter records."""
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

from app.db import session_scope

ROOT = Path(__file__).resolve().parents[3]
if not (ROOT / "contact-match").exists():
    pytest.skip("the contact-match folder is not next to this backend", allow_module_level=True)
sys.path[:0] = [str(ROOT / "contact-match")]
import link_contacts as lc  # noqa: E402


def rep(db, name, code, phones=(), emails=()):
    from app.config import get_settings
    from app.models import Reporter, ReporterEmail, ReporterPhone
    r = Reporter(org_id=get_settings().org_id, name=name, slug_code=code, phone=(phones or [None])[0], email=(emails or [None])[0],
                 phones=[ReporterPhone(phone=p, position=n) for n, p in enumerate(phones)],
                 emails=[ReporterEmail(email=e, position=n) for n, e in enumerate(emails)])
    db.add(r)
    db.flush()
    return r.id


def pair(db, phone, email, name="X Y", state="approved"):
    db.execute(text("insert into contact_matches (phone, email, verdict, score, phone_name, email_name, state) values (:p, :e, 'sure', 9, :n, :n, :s)"),
               {"p": phone, "e": email, "n": name, "s": state})


def test_every_case(stack):
    from app.config import get_settings
    from app.intake import find_reporter
    from app.models import Item, Reporter
    with session_scope() as db:
        a = rep(db, "Surya S", "SURYAS", ["919000000001", "919000000002"])
        b = rep(db, "Surya Singh", "SURYA", (), ["s@x.in"])
        item = Item(org_id=get_settings().org_id, source="whatsapp", headline="h", body="b", reporter_id=a)
        db.add(item)
        db.flush()
        iid = item.id
        c = rep(db, "Has Phone", "HASP", ["919000000003"])
        e = rep(db, "Has Mail", "HASM", (), ["m@x.in"])
        db.execute(text("insert into known_numbers (phone, name, kind) values ('919000000005', 'Cam', 'camera')"))
        pair(db, "919000000001", "s@x.in")
        pair(db, "919000000002", "s@x.in")  # the same person's other number: nothing left to do after the join
        pair(db, "919000000003", "p@x.in")
        pair(db, "919000000004", "m@x.in")
        pair(db, "919000000005", "cam@x.in")
        pair(db, "919000000006", "new@x.in", "Surya Dev")
        pair(db, "919000000007", "no@x.in", state="pending")
    with session_scope() as db:
        did = [lc.link(db, m) for m in lc.plan(db)]
    assert sorted(did) == sorted(["join", "left alone", "add email", "add number", "left alone", "new"])
    with session_scope() as db:
        for phone in ("919000000001", "919000000002"):
            assert find_reporter(db, phone=phone).id == b
        assert find_reporter(db, email="s@x.in").id == b and db.get(Item, iid).reporter_id == b
        assert db.get(Reporter, a).active is False and db.get(Reporter, b).phone == "919000000001"
        assert find_reporter(db, email="p@x.in").id == c and find_reporter(db, phone="919000000004").id == e
        new = find_reporter(db, phone="919000000006")
        assert new.id == find_reporter(db, email="new@x.in").id and new.slug_code == "SURYAD"
        assert find_reporter(db, phone="919000000005") is None and find_reporter(db, phone="919000000007") is None
    with session_scope() as db:  # again: nothing changes
        assert {lc.link(db, m) for m in lc.plan(db)} == {"left alone"}
