"""Admin commands.

    python -m app.cli create-user --username vansh --name "Vansh Arora" --role super_admin
    python -m app.cli import-reporters reporters.csv [--dry-run]
    python -m app.cli import-known-numbers numbers.csv [--dry-run]   # name, phone, kind, note: desk, offices, officials
    python -m app.cli reporter-login --phone 919876543210 --username sunita
    python -m app.cli backfill-items [--dry-run]     # reporter slug, district, kind for items from before build 1

The password is asked for on the terminal (or read from VAI_PASSWORD).
reporters.csv columns (header row, any order; only name and slug_code are required):
    name, slug_code, district_code, city_code, district, phone, emails, active
emails: one or more addresses separated by ; or spaces (the old single `email` column also works).
phone (or phones): one or more numbers separated by ; or , (spaces inside a number are fine). 10-digit Indian mobiles get 91 in front. A row
never takes a number that belongs to another reporter (that row is skipped and printed).
city_code defaults to district_code. A row matches an existing reporter by phone, else by any of its emails,
and updates it, unless the names share no word (then the row is skipped); emails are added to the ones the reporter already has. active: yes/no/true/false (default yes).
"""
import argparse
import csv
import getpass
import os
import re
import sys

from sqlalchemy import select

from app.config import get_settings
from app.db import session_scope
from app.models import ROLES, KnownNumber, Location, Reporter, ReporterEmail, ReporterPhone, User
from app.security import hash_password
from app.services.whatsapp import PHONE_TEXT_MAX, digits, is_label, phone_with_country


def _password() -> str:
    password = os.environ.get("VAI_PASSWORD") or getpass.getpass("Password (8+ characters): ")
    if len(password) < 8:
        sys.exit("Password must be at least 8 characters.")
    return password


def create_user(args) -> None:
    if args.role not in ROLES:
        sys.exit(f"Role must be one of {', '.join(ROLES)}.")
    with session_scope() as db:
        if db.scalar(select(User.id).where(User.username == args.username.lower())):
            sys.exit("That username is taken.")
        db.add(User(org_id=get_settings().org_id, name=args.name, username=args.username.lower(),
                    password_hash=hash_password(_password()), role=args.role))
    print(f"Created {args.role} {args.username.lower()}.")


def repair_whatsapp_edits(args) -> None:
    from app.services import message_edits
    print(message_edits.repair(save=args.apply))
    if not args.apply:
        print("Nothing saved. Run again with --apply to save it.")


EMAIL = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


def _row_emails(row: dict) -> list[str]:
    raw = " ".join(row.get(k) or "" for k in ("emails", "email"))
    out = []
    for e in re.split(r"[;,\s]+", raw.lower()):
        if e and EMAIL.match(e) and e not in out:
            out.append(e)
    return out


def _row_phones(row: dict) -> tuple[list[str], list[str]]:
    """(the good numbers, the values that are not phone numbers) of one CSV row."""
    out: list[str] = []
    bad: list[str] = []
    for raw in re.split(r"[;,/|\n]+", ";".join(row.get(k) or "" for k in ("phones", "phone"))):
        if not digits(raw):
            continue
        number = phone_with_country(raw) if len(raw.strip()) <= PHONE_TEXT_MAX else ""
        if not number:
            bad.append(raw.strip())
        elif number not in out:
            out.append(number)
    return out, bad


_phone91 = phone_with_country


def _same_person(a: str, b: str) -> bool:
    """The two names share at least one word (so a row can fix spelling, but never turn one person into another)."""
    words = lambda x: {w for w in re.sub(r"[^\w\s]", " ", x.lower()).split() if len(w) > 1}
    return bool(words(a) & words(b))


def _phone_owner(db, number: str):
    listed = select(ReporterPhone.reporter_id).where(ReporterPhone.phone == number)
    return db.scalar(select(Reporter).where((Reporter.phone == number) | Reporter.id.in_(listed)).limit(1))


def _owner(db, email: str):
    listed = select(ReporterEmail.reporter_id).where(ReporterEmail.email == email)
    return db.scalar(select(Reporter).where((Reporter.email == email) | Reporter.id.in_(listed)).limit(1))


def import_reporters(args) -> None:
    """Add or update reporters from a CSV (see the module docstring). Prints one line per skipped row."""
    added = updated = skipped = 0
    with session_scope() as db, open(args.csv, encoding="utf-8-sig", newline="") as f:
        codes = set(db.scalars(select(Location.code)))
        for n, row in enumerate(csv.DictReader(f), start=2):
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
            name, slug_code = row.get("name", ""), re.sub(r"[^A-Z0-9]", "", row.get("slug_code", "").upper())[:16]
            if not name or len(slug_code) < 2:
                print(f"line {n}: skipped, needs name and slug_code")
                skipped += 1
                continue
            district_code = row.get("district_code", "").upper() or None
            if district_code and district_code not in codes:
                print(f"line {n}: unknown district_code {district_code}, left empty")
                district_code = None
            city_code = row.get("city_code", "").upper() or district_code
            phones, bad_phones = _row_phones(row)
            for bad in bad_phones:
                print(f"line {n}: {bad!r} is not a phone number, left out")
            emails = _row_emails(row)
            existing = None
            for number in phones:
                existing = existing or _phone_owner(db, number)
            for email in emails:
                existing = existing or _owner(db, email)
            if existing is not None and not (_same_person(existing.name, name) or any(
                    e in existing.email_list for e in emails)):
                print(f"line {n}: skipped, {name} is not {existing.name} (same phone, different name)")
                skipped += 1
                continue
            owners = {o.id for o in (_owner(db, e) for e in emails) if o is not None}
            owners |= {o.id for o in (_phone_owner(db, n) for n in phones) if o is not None}
            if existing is not None:
                owners.discard(existing.id)
            if owners:
                print(f"line {n}: skipped, an email belongs to another reporter")
                skipped += 1
                continue
            active = row.get("active", "yes").lower() not in ("no", "false", "0", "n")
            reporter = existing or Reporter(org_id=get_settings().org_id, name=name, slug_code=slug_code)
            reporter.name, reporter.slug_code, reporter.active = name, slug_code, active
            if district_code and district_code != reporter.district_code:
                reporter.sub_district = None  # a place in the district before
            reporter.district_code = district_code or reporter.district_code
            reporter.city_code = city_code or reporter.city_code
            reporter.district = row.get("district") or reporter.district
            if existing is None:
                db.add(reporter)
            have_phones = {p.phone for p in reporter.phones}
            if reporter.phone and reporter.phone not in have_phones:  # saved before reporter_phones: keep it first
                reporter.phones.insert(0, ReporterPhone(phone=reporter.phone))
                have_phones.add(reporter.phone)
            for number in phones:
                if number not in have_phones:
                    reporter.phones.append(ReporterPhone(phone=number))
            for position, row_phone in enumerate(reporter.phones):
                row_phone.position = position
            reporter.phone = reporter.phone or (phones[0] if phones else None)
            all_emails = reporter.email_list + [e for e in emails if e not in reporter.email_list]
            have = {e.email for e in reporter.emails}
            for e in all_emails:
                if e not in have:
                    reporter.emails.append(ReporterEmail(email=e))
            for position, row_email in enumerate(reporter.emails):
                row_email.position = position
            reporter.email = reporter.email or (all_emails[0] if all_emails else None)
            db.flush()
            if existing is None:
                added += 1
            else:
                updated += 1
        if args.dry_run:
            db.rollback()
    print(f"Reporters added: {added}, updated: {updated}, skipped: {skipped}."
          + (" Dry run: nothing saved." if args.dry_run else ""))


def import_known_numbers(args) -> None:
    """Names for numbers that are not reporters. CSV columns: phone, name, kind (desk/office/official/source/other),
    note. A number that already belongs to a reporter is skipped and printed."""
    added = updated = skipped = 0
    with session_scope() as db, open(args.csv, encoding="utf-8-sig", newline="") as f:
        for n, row in enumerate(csv.DictReader(f), start=2):
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
            number, name = _phone91(row.get("phone", "")), row.get("name", "")
            if not number or not name:
                print(f"line {n}: skipped, needs a valid phone and a name")
                skipped += 1
                continue
            if _phone_owner(db, number) is not None:
                print(f"line {n}: skipped, {number} belongs to a reporter")
                skipped += 1
                continue
            kind = row.get("kind", "").lower()[:16] or "other"
            existing = db.scalar(select(KnownNumber).where(KnownNumber.phone == number))
            if existing is None:
                db.add(KnownNumber(phone=number, name=name, kind=kind, note=row.get("note") or None))
                added += 1
            else:
                existing.name, existing.kind = name, kind
                existing.note = row.get("note") or existing.note
                updated += 1
        if args.dry_run:
            db.rollback()
    print(f"Known numbers added: {added}, updated: {updated}, skipped: {skipped}."
          + (" Dry run: nothing saved." if args.dry_run else ""))


def reporter_login(args) -> None:
    with session_scope() as db:
        reporter = _phone_owner(db, phone_with_country(args.phone) or digits(args.phone))
        if reporter is None:
            sys.exit("No reporter with that phone. Import the reporter list first.")
        if reporter.user_id:
            sys.exit("This reporter already has a login.")
        user = User(org_id=get_settings().org_id, name=reporter.name, username=args.username.lower(),
                    password_hash=hash_password(_password()), role="reporter")
        db.add(user)
        db.flush()
        reporter.user_id = user.id
    print(f"Reporter login {args.username.lower()} created for {reporter.name}.")


def portal_locations(args) -> None:
    """Copy the office's active locations to the cloud portal's district list (portal v2)."""
    from app.services import portal_cloud
    with session_scope() as db:
        try:
            sent, skipped, gone = portal_cloud.sync_locations(db)
        except (ValueError, portal_cloud.CloudError, portal_cloud.CloudRefused) as e:
            sys.exit(str(e))
    print(f"{len(sent)} districts sent to the portal.")
    if skipped:
        print(f"Skipped (the portal needs 2-5 capital letters): {', '.join(skipped)}")
    if gone:
        print(f"Switched off in the portal (not active here any more): {', '.join(gone)}")


def portal_login(args) -> None:
    """Cloud portal logins (portal_cloud/README.md), by slug code. New passwords go only to --out, a CSV the desk
    chief hands out from; they are never printed. --out must be outside every git repository."""
    import csv
    from pathlib import Path

    from app.services import portal_cloud
    out = Path(args.out).resolve() if args.out else None
    if not args.disable:
        if out is None:
            sys.exit("--out is required: the file the new passwords are written to.")
        if any((p / ".git").exists() for p in out.parents):
            sys.exit(f"{out} is inside a git repository; write the passwords somewhere else.")
    failed = 0
    with session_scope() as db:
        for code in args.code:
            try:
                password = portal_cloud.set_login(db, code, reset=args.reset, disable=args.disable)
            except (ValueError, portal_cloud.CloudError, portal_cloud.CloudRefused) as e:
                print(f"{code.upper()}: not done: {e}")
                failed += 1
                continue
            if password is None:
                print(f"{code.upper()}: portal login switched off")
                continue
            # written at once, one row per login, so a later failure never loses a password already set
            new = not out.exists()
            with out.open("a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=["username", "password"])
                if new:
                    w.writeheader()
                w.writerow({"username": code.strip().upper(), "password": password})
            print(f"{code.upper()}: portal login {'reset' if args.reset else 'created'} (password in {out.name})")
    if failed:
        sys.exit(1)


def portal_shared_login(args) -> None:
    """Portal v2's one shared login (username REPORTER). The password goes only to --out (outside git), never printed."""
    import csv
    from pathlib import Path

    from app.services import portal_cloud
    out = Path(args.out).resolve()
    if any((p / ".git").exists() for p in out.parents):
        sys.exit(f"{out} is inside a git repository; write the password somewhere else.")
    try:
        password = portal_cloud.set_shared_login(reset=args.reset)
    except (ValueError, portal_cloud.CloudError, portal_cloud.CloudRefused) as e:
        sys.exit(f"not done: {e}")
    new = not out.exists()
    with out.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["username", "password"])
        if new:
            w.writeheader()
        w.writerow({"username": portal_cloud.SHARED_USERNAME, "password": password})
    print(f"Shared portal login {'reset' if args.reset else 'created'}: username reporter (password in {out.name})")


def backfill_items(args) -> None:
    """Reporter slug, district, kind and the footage search for items that came in before build 1.
    Safe to run again. A decided (approved or rejected) item keeps kind 'story', so nothing the desk already
    handled disappears from its default view; slugs, FTP folders and stories are never touched."""
    from app.intake import assign_district, first_line
    from app.models import Item, Message
    from app.services import districts as district_service
    from app.services import footage
    from app.services.reporter_slug import parse
    from app.services.slug import IST
    from app.services.triage import classify

    counts = {"items": 0, "slug": 0, "district": 0, "kind_changed": 0, "searching": 0}
    with session_scope() as db:
        districts = district_service.load(db)
        aliases, hindi = district_service.all_aliases(districts), district_service.hindi_names(districts)
        for item in db.scalars(select(Item).where(Item.reporter_slug.is_(None)).order_by(Item.received_at)):
            counts["items"] += 1
            messages = db.scalars(select(Message).where(Message.item_id == item.id, Message.direction == "in")
                                  .order_by(Message.received_at)).all()
            messages = [m for m in messages if not is_label(m)]
            first = messages[0] if messages else None
            subject = (first.raw or {}).get("subject") if first else None
            text = first.text if first else item.body
            if item.source != "portal":
                for m in messages or [None]:
                    found = parse((m.raw or {}).get("subject") if m else None, first_line(m.text if m else item.body),
                                  received=item.received_at.astimezone(IST).date(), aliases=aliases, hindi=hindi)
                    if found:
                        item.reporter_slug, item.slug_key, item.parsed = found.reporter_slug, found.slug_key, found.stored()
                        counts["slug"] += 1
                        break
            before = item.district_code
            assign_district(db, item, districts)
            counts["district"] += item.district_code is not None and before != item.district_code
            if item.review_state == "pending":
                kind = classify(source=item.source, subject=subject, first_line=first_line(text or ""),
                                sender_address=item.sender_contact, sender_name=item.sender_name,
                                known_reporter=item.reporter_id is not None, has_slug=bool(item.reporter_slug))
                counts["kind_changed"] += kind != item.kind
                item.kind = kind
            footage.start(item)
            counts["searching"] += item.footage_status == "waiting"
        if args.dry_run:
            db.rollback()
    print(", ".join(f"{k}: {v}" for k, v in counts.items()) + (" (dry run: nothing saved)" if args.dry_run else ""))


def learn_slug_words(args) -> None:
    """Learn the slug subject word list (app/services/slug_words.json) from the stories whose reporters typed a
    slug, and print how well it does on the latest --test-days of them, which it is not learned from. Reads the
    database only; writes the word list file (unless --dry-run)."""
    import dataclasses
    import json
    from datetime import timedelta
    from pathlib import Path

    from app.models import Item
    from app.services import districts as district_service
    from app.services import slug_subject
    from app.services.slug import IST

    if args.test_days < 0:
        sys.exit("--test-days must be 0 or more")
    with session_scope() as db:
        skip = slug_subject.district_words(district_service.load(db))
        rows = db.execute(select(Item.body, Item.parsed, Item.reporter_slug, Item.received_at, Item.sender_contact)
                          .where(Item.reporter_slug.is_not(None), Item.source != "portal")
                          .order_by(Item.received_at)).all()
        db.rollback()
    stories = [(body or "", (parsed or {}).get("subject") or "", (parsed or {}).get("reporter_name"), slug, at,
                slug_subject.habit_key(who) or "")
               for body, parsed, slug, at, who in rows]
    if args.history:  # older mail, read from the mailbox: a JSON list of {text, subject, rname, slug, at, who}
        from datetime import datetime, timezone
        seen = {(s[3].lower(), s[0][:200]) for s in stories}
        for h in json.loads(Path(args.history).read_text(encoding="utf-8")):
            key = ((h.get("slug") or "").lower(), (h.get("text") or "")[:200])
            if key in seen:
                continue
            seen.add(key)
            at = datetime.fromisoformat(h["at"].replace("Z", "+00:00"))
            if at.tzinfo is None:  # a date without a zone is UTC, so it sorts with the others
                at = at.replace(tzinfo=timezone.utc)
            stories.append((h.get("text") or "", h.get("subject") or "", h.get("rname"), h.get("slug"), at,
                            slug_subject.habit_key(h.get("who")) or ""))
        stories.sort(key=lambda s: s[4])
    if not stories:
        print("no stories with a typed slug: nothing learned")
        return
    last = stories[-1][4].astimezone(IST).date()
    if args.window_days:  # mail from long ago is about other topics and other reporters: it makes the pick worse
        stories = [s for s in stories if s[4].astimezone(IST).date() >= last - timedelta(days=args.window_days)]
    cut = last - timedelta(days=args.test_days - 1)
    old = [s for s in stories if s[4].astimezone(IST).date() < cut]
    new = [s[:4] + (s[5] or None,) for s in stories if s[4].astimezone(IST).date() >= cut]
    if args.test_days and old and new:
        keys = [s[5] or None for s in old]
        held, _ = slug_subject.learn([s[:4] for s in old], None, keys, recent=slug_subject.RECENT_STORIES)
        held = dataclasses.replace(held, ranker=slug_subject.learn_ranker([s[:4] for s in old], skip, None, keys))
        empty = slug_subject.Lexicon()
        for name, words in (("word list", held), ("no word list", empty)):
            r = slug_subject.evaluate(new, words, skip)
            print(f"{name:>13}: {r['one_word']}/{r['stories']} ({r['one_word'] / max(r['stories'], 1):.0%}) share a word "
                  f"with the reporter's slug, {r['two_words']} ({r['two_words'] / max(r['stories'], 1):.0%}) two "
                  f"[learned before {cut}, tested on {cut} to {last}]")
    keys = [s[5] or None for s in stories]
    words, used = slug_subject.learn([s[:4] for s in stories], None, keys, recent=slug_subject.RECENT_STORIES)
    words = dataclasses.replace(words, ranker=slug_subject.learn_ranker([s[:4] for s in stories], skip, None, keys))
    data = words.to_json(used)
    print(f"learned from {used} stories: {len(data['words'])} words, {len(words.spelling)} spellings")
    if args.dry_run:
        print("dry run: slug_words.json not written")
        return
    out = Path(args.out) if args.out else slug_subject.word_list_path()
    if "site-packages" in out.resolve().parts and not args.out:
        print(f"refusing to write the installed copy {out}: run from the backend folder, or pass --out "
              f"(and point {slug_subject.LEXICON_ENV} at it)")
        sys.exit(2)
    tmp = out.with_suffix(".tmp")  # write then rename: a running app never reads half a file
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    try:
        tmp.replace(out)
    except PermissionError:  # Windows: the app was reading the file at that instant
        sys.exit(f"could not replace {out} (in use right now): run the command again; the new list is in {tmp}")
    print(f"written: {out} (running apps read it again on their next slug)")


def build_slug_context(args) -> None:
    """Build the trained slug model's context file (app/services/slug_model.py): each reporter's latest subjects and an
    index of the last --window-days of typed-slug stories (database + optional older-mail JSON), so the prompt can show
    REPORTER_USUAL and SIMILAR_PAST. Reads only; writes the file (temp then rename)."""
    import json
    from datetime import datetime, timedelta, timezone
    from pathlib import Path

    from app.models import Item
    from app.services import slug_model, slug_subject
    from app.services.slug import IST

    with session_scope() as db:
        rows = db.execute(select(Item.body, Item.parsed, Item.reporter_slug, Item.received_at, Item.sender_contact)
                          .where(Item.reporter_slug.is_not(None), Item.source != "portal")
                          .order_by(Item.received_at)).all()
        db.rollback()
    stories = [(body or "", (parsed or {}).get("subject") or "", (parsed or {}).get("reporter_name"), slug, at,
                slug_subject.habit_key(who) or "") for body, parsed, slug, at, who in rows]
    if args.history:
        seen = {(s[3].lower(), s[0][:200]) for s in stories}
        for h in json.loads(Path(args.history).read_text(encoding="utf-8")):
            key = ((h.get("slug") or "").lower(), (h.get("text") or "")[:200])
            if key in seen or not h.get("slug") or not h.get("at"):  # a record with no slug or no time is skipped
                continue
            seen.add(key)
            at = datetime.fromisoformat(h["at"].replace("Z", "+00:00"))
            stories.append((h.get("text") or "", h.get("subject") or "", h.get("rname"), h.get("slug"),
                            at if at.tzinfo else at.replace(tzinfo=timezone.utc), slug_subject.habit_key(h.get("who")) or ""))
    stories.sort(key=lambda s: s[4])
    if not stories:
        sys.exit("no stories with a typed slug")
    last = stories[-1][4].astimezone(IST).date()
    if args.window_days:  # 0 = all, as in learn-slug-words
        stories = [s for s in stories if s[4].astimezone(IST).date() >= last - timedelta(days=args.window_days)]
    items = []
    for text, subject, rname, slug, _, key in stories:
        words = slug_subject.reporter_words(subject, rname)
        if words:
            items.append((slug_subject.opening(slug_subject.clean_lines(slug_subject.hide_slug(text, slug))), words, key))
    ctx, stem_lists = slug_model.build_context(items)
    out = Path(args.out) if args.out else slug_model.DEFAULT_CONTEXT
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(ctx.to_json(stem_lists), ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(out)
    print(f"context written: {out}: {len(ctx.subjects)} stories indexed, {len(ctx.usual)} reporters")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(required=True)
    p = sub.add_parser("create-user")
    p.add_argument("--username", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--role", required=True)
    p.set_defaults(fn=create_user)
    p = sub.add_parser("import-reporters")
    p.add_argument("csv")
    p.add_argument("--dry-run", action="store_true", help="show what would change, save nothing")
    p.set_defaults(fn=import_reporters)
    p = sub.add_parser("import-known-numbers", help="names for desk/office/official numbers that are not reporters")
    p.add_argument("csv")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=import_known_numbers)
    p = sub.add_parser("backfill-items", help="reporter slug, district, kind for items from before build 1")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=backfill_items)
    p = sub.add_parser("repair-whatsapp-edits", help="edited and deleted WhatsApp messages taken in before 24 Dec 2026")
    p.add_argument("--apply", action="store_true", help="save it; without this only the counts are shown")
    p.set_defaults(fn=repair_whatsapp_edits)
    p = sub.add_parser("learn-slug-words", help="learn the slug subject word list from reporters' own slugs")
    p.add_argument("--test-days", type=int, default=1, help="score on the latest N days, learned without them (0: skip)")
    p.add_argument("--dry-run", action="store_true", help="score and count only, write nothing")
    p.add_argument("--history", help="JSON file of older mail read from the mailbox (text, subject, rname, slug, at, who)")
    p.add_argument("--window-days", type=int, default=365, help="learn only from the last N days of stories (0: all)")
    p.add_argument("--out", help="write here instead of the word list the app reads (SLUG_WORDS_FILE or the shipped one)")
    p.set_defaults(fn=learn_slug_words)
    p = sub.add_parser("build-slug-context", help="the trained slug model's context file (reporter habits, similar stories)")
    p.add_argument("--history", help="JSON file of older mail, as for learn-slug-words")
    p.add_argument("--window-days", type=int, default=365)
    p.add_argument("--out", help="default: slug_model.DEFAULT_CONTEXT (the slug-model cache folder)")
    p.set_defaults(fn=build_slug_context)
    p = sub.add_parser("portal-locations", help="copy the office's active locations to the cloud portal's district list")
    p.set_defaults(fn=portal_locations)
    p = sub.add_parser("portal-shared-login", help="portal v2's one shared login (username reporter)")
    p.add_argument("--out", required=True, help="CSV the password is written to (outside git)")
    p.add_argument("--reset", action="store_true", help="a new password for the existing login")
    p.set_defaults(fn=portal_shared_login)
    p = sub.add_parser("portal-login", help="cloud reporter portal logins, by slug code (portal_cloud/README.md)")
    p.add_argument("--code", action="append", required=True, help="a reporter's slug code; repeat for more")
    p.add_argument("--out", help="CSV the new passwords are added to (outside git); required unless --disable")
    p.add_argument("--reset", action="store_true", help="a new password for an existing login")
    p.add_argument("--disable", action="store_true", help="switch the login off")
    p.set_defaults(fn=portal_login)
    p = sub.add_parser("reporter-login")
    p.add_argument("--phone", required=True)
    p.add_argument("--username", required=True)
    p.set_defaults(fn=reporter_login)
    args = parser.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
