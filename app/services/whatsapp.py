"""WhatsApp Cloud API: webhook signature check, payload parsing, media download."""
import hashlib
import hmac
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx

from app.config import get_settings

MEDIA_TYPES = ("image", "video", "audio", "document", "voice")
ECHO_FIELD = "smb_message_echoes"  # coexistence: what the newsroom sent from its WhatsApp Business app
ECHO_LABELS: dict[str, str] = {"image": "Photo", "video": "Video", "audio": "Audio", "voice": "Voice note",
                               "document": "Document"}
# A reply's WhatsApp ticks in order. failed is not on the scale: see tick_moves_on.
TICK_ORDER: dict[str, int] = {"sent": 1, "delivered": 2, "read": 3}


def tick_moves_on(current: str | None, new: str | None) -> bool:
    """Whether a reply's ticks change from current to new. Forward only (Meta may send them out of order); failed
    shows unless the reply was already read; a later delivered or read replaces failed (it did arrive after all); the
    same status twice changes nothing."""
    if new not in (*TICK_ORDER, "failed") or new == current:
        return False
    if new == "failed":
        return current != "read"
    return current == "failed" or TICK_ORDER[new] > TICK_ORDER.get(current or "", 0)


def verify_signature(app_secret: str, raw_body: bytes, header: str | None) -> bool:
    """Meta signs every POST with X-Hub-Signature-256: sha256=<hex hmac of the raw body>."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256="):])


PHONE_TEXT_MAX = 20  # a phone number as typed (+, spaces, dashes): longer is not a number (desk API 422, CSV import)


def digits(phone: str | None) -> str:
    return "".join(c for c in (phone or "") if c.isdigit())


def phone_with_country(raw: str | None) -> str:
    """A saved number: digits with the country code, or "" when it is not a phone number. A number typed with a
    leading + is taken as it is (any country); without one, an Indian mobile: 10 digits get 91 in front and a leading
    0 is dropped."""
    text = (raw or "").strip()
    number = digits(text)
    if not text.startswith("+"):
        if len(number) == 11 and number.startswith("0"):
            number = number[1:]
        if len(number) == 10:
            number = "91" + number
    return number if 11 <= len(number) <= 15 else ""


@dataclass
class IncomingMessage:
    id: str
    wa_id: str
    sender_name: str | None
    received_at: datetime
    text: str
    media_id: str | None = None
    media_type: str | None = None
    mime_type: str | None = None
    filename: str | None = None
    raw: dict = field(default_factory=dict)
    # A note about the message (WhatsApp did not pass on its content), shown on the desk but never part of the story
    # text that goes to Octopus
    note_only: bool = False
    # The id of an earlier message this one edits, or (deletes) takes back: app/services/message_edits.py
    changes: str | None = None
    deletes: bool = False


@dataclass
class Status:
    """One of Meta's status updates: the ticks of a message the newsroom sent."""
    message_id: str
    status: str  # sent, delivered, read, failed
    at: datetime


# WhatsApp tells us only that something came (a poll, a view-once photo...)
NOT_PASSED_ON = ("[WhatsApp did not pass on what was sent here (a poll, a view-once photo or similar): its content did not come "
                 "through. Ask the reporter to send it again.]")
EDIT_NOT_PASSED_ON = ("[The reporter changed an earlier message, but WhatsApp did not pass on the new text: its content did not "
                      "come through. Ask the reporter to send it again.]")
# Not news, and nothing to read: a reaction is an emoji on an earlier message, a sticker a decoration
SKIPPED_TYPES = ("reaction", "sticker")


def parse_webhook(payload: dict) -> list[IncomingMessage]:
    """Flatten Meta's entry/changes/value structure into messages. Status updates are ignored. Every message type
    becomes a message (owner, 2 Dec 2026: nothing missed): text and media as they are, a location or a contact card
    as readable text, anything else as a note naming its type, so the desk sees that something came. Only reactions
    and stickers are left out."""
    out: list[IncomingMessage] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in value.get("contacts", [])}
            for m in value.get("messages", []):
                msg = message_from_raw(m, names.get(m.get("from")))
                if msg is not None:
                    out.append(msg)
    return out


def parse_echoes(payload: dict) -> list[IncomingMessage]:
    """The replies the newsroom sent from its WhatsApp Business app (webhook field smb_message_echoes, coexistence).
    wa_id is the reporter the reply went TO. Files are never downloaded (the newsroom has them): the text says what was
    sent, with its caption or file name. Reactions and stickers are left out, as for incoming messages."""
    out: list[IncomingMessage] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            if change.get("field") != ECHO_FIELD:
                continue
            for m in (change.get("value") or {}).get("message_echoes", []) or []:
                if not isinstance(m, dict):
                    continue
                msg = message_from_raw(m)
                if msg is None:
                    continue
                msg.wa_id = m.get("to") or ""
                if msg.media_type:
                    name = f": {msg.filename}" if msg.filename else ""
                    msg.text = f"[{ECHO_LABELS.get(msg.media_type, 'File')} sent{name}] {msg.text}".strip()
                    msg.media_id = None  # never downloaded
                if msg.wa_id:
                    out.append(msg)
    return out


def parse_statuses(payload: dict) -> list[Status]:
    """Meta's status updates (field messages, value.statuses): the ticks of a message the newsroom sent. Only the four
    states the desk shows; anything else (deleted, warning, a new kind) is left out."""
    out: list[Status] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            for s in (change.get("value") or {}).get("statuses", []) or []:
                if isinstance(s, dict) and s.get("id") and s.get("status") in (*TICK_ORDER, "failed"):
                    out.append(Status(message_id=s["id"], status=s["status"], at=_received(s)))
    return out


def _received(m: dict) -> datetime:
    try:
        return datetime.fromtimestamp(int(m.get("timestamp")), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return datetime.now(timezone.utc)  # a missing or odd timestamp must not lose the message


def message_from_raw(m: dict, sender_name: str | None = None) -> IncomingMessage | None:
    """One message of a webhook (also used to retry a stored failure). None for reactions and stickers."""
    kind = m.get("type") or "unknown"
    if kind in SKIPPED_TYPES or _album(m):
        return None
    msg_id = m.get("id") or f"wamid.missing-{m.get('from', '')}-{m.get('timestamp', '')}"
    msg = IncomingMessage(id=msg_id, wa_id=m.get("from", ""), sender_name=sender_name, received_at=_received(m),
                          text="", raw=m)
    body = m.get(kind) if isinstance(m.get(kind), dict) else {}
    if kind in ("edit", "revoke") and body.get("original_message_id"):
        inner = body.get("message") if isinstance(body.get("message"), dict) else {}
        if kind == "edit":  # the whole new message is inside: read as if it had been sent like that
            new = message_from_raw({**inner, "id": msg_id, "from": m.get("from"), "timestamp": m.get("timestamp")}, sender_name) \
                if inner.get("type") else None
            if new is not None and not new.note_only:
                new.raw, new.changes = m, body["original_message_id"]
                return new
        else:
            msg.changes, msg.deletes = body["original_message_id"], True
            return msg
    if kind == "text":
        msg.text = body.get("body", "")
    elif kind in MEDIA_TYPES:
        msg.media_id = body.get("id")
        msg.media_type = kind
        msg.mime_type = body.get("mime_type")
        msg.filename = body.get("filename")  # only documents carry a name
        msg.text = body.get("caption", "")
    elif kind == "location":
        msg.text = location_text(body)
    elif kind == "contacts":
        msg.text = contacts_text(m.get("contacts") or [])
    elif kind == "interactive":
        reply = body.get("button_reply") or body.get("list_reply") or {}
        msg.text = " - ".join(x for x in (reply.get("title"), reply.get("description")) if x)
    elif kind == "button":
        msg.text = body.get("text", "")
    else:  # unsupported (view once, polls...), system, order, anything new: say so instead of dropping it
        msg.text = NOT_PASSED_ON if kind == "unsupported" else EDIT_NOT_PASSED_ON if kind == "edit" else f"[WhatsApp {kind} message: its content did not come through]"
        msg.note_only = True
    return msg


def _album(m: dict) -> bool:
    """WhatsApp's label for photos and videos sent together: each of them comes as a message of its own."""
    return m.get("type") == "unsupported" and isinstance(m.get("unsupported"), dict) and m["unsupported"].get("type") == "album"


def is_note(text: str) -> bool:
    """One of our own notes about a message (note_only), not the reporter's words."""
    return text.startswith("[WhatsApp ") or text == EDIT_NOT_PASSED_ON


def is_label(message) -> bool:
    """A stored message that only names an edit, a delete or an album (taken in before 24 Dec 2026): not shown."""
    raw = message.raw if isinstance(message.raw, dict) else {}
    return message.source == "whatsapp" and message.text.startswith("[WhatsApp ") and (raw.get("type") in ("edit", "revoke") or _album(raw))


def location_text(loc: dict) -> str:
    lat, lng = loc.get("latitude"), loc.get("longitude")
    place = ", ".join(x for x in (loc.get("name"), loc.get("address")) if x)
    where = f" ({lat}, {lng}) https://maps.google.com/?q={lat},{lng}" if lat is not None and lng is not None else ""
    return f"Location: {place or 'pin'}{where}"


def contacts_text(contacts: list) -> str:
    """'Contact: Ramesh Kumar +91 98290 12345, +91 141 2223333' per card: the numbers a reporter shares are news."""
    lines = []
    for c in contacts:
        if not isinstance(c, dict):
            continue
        name = (c.get("name") or {}).get("formatted_name") or (c.get("org") or {}).get("company") or "?"
        phones = [p.get("phone") or p.get("wa_id") for p in c.get("phones") or [] if isinstance(p, dict)]
        emails = [e.get("email") for e in c.get("emails") or [] if isinstance(e, dict)]
        lines.append(f"Contact: {name} " + ", ".join(x for x in phones + emails if x))
    return "\n".join(lines).strip() or "Contact card (empty)"


def _auth() -> dict:
    return {"Authorization": f"Bearer {get_settings().whatsapp_token}"}


def media_info(media_id: str) -> dict:
    """{url, mime_type, file_size}. The url is valid for 5 minutes; ask again if it expires."""
    s = get_settings()
    r = httpx.get(f"https://graph.facebook.com/{s.graph_api_version}/{media_id}", headers=_auth(), timeout=30)
    r.raise_for_status()
    return r.json()


def stream_media(url: str) -> Iterator[bytes]:
    with httpx.stream("GET", url, headers=_auth(), timeout=300, follow_redirects=True) as r:
        r.raise_for_status()
        yield from r.iter_bytes(1024 * 1024)
