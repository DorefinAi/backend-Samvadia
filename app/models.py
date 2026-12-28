"""Tables. The SQL in alembic/versions/0001_initial.py is generated from this file.

items      one incoming story (portal submission, email thread, or a burst of WhatsApp messages)
messages   every raw message that fed an item, kept as received (training data)
media      every file: Supabase Storage stop-over, then FTP <base>/<slug>/<original name>
decisions  append-only desk decisions (training labels)
decision_actions, reject_reasons, approve_reasons   the desk's choices with English/Hindi labels (seeded in 0005)
desk_uploads  a file the desk sends to a story in parts, until it is joined into a media row (0026)
locations  the districts: slug city codes, Hindi names, aliases reporters type, the newsroom FTP top folder
"""
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, DateTime, Double, ForeignKey, Index, Integer, SmallInteger, String, Text,
    UniqueConstraint, func, text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from pgvector.sqlalchemy import Vector
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base

ROLES = ("super_admin", "admin", "assignment_desk", "chief_editor", "reporter")
# desk: typed in by the desk with "+ New story", for a WhatsApp group the API cannot read (owner, 19 Dec 2026; 0026)
SOURCES = ("portal", "outlook", "whatsapp", "desk")
MESSAGE_DIRECTIONS = ("in", "out")  # out: a reply the newsroom sent from its WhatsApp Business app (0024)
DELIVERY_STATUSES = ("sent", "delivered", "read", "failed")  # an out reply's WhatsApp ticks, in order (0024)
PRIORITIES = ("normal", "high", "breaking")
# Same list as assignment-desk/src/lib/slug.ts CATEGORIES
CATEGORIES = ("Politics", "Crime", "Accident", "Courts", "Civic", "Education", "Weather", "Health", "Business",
              "Agriculture", "Sports", "Entertainment")
STORY_TYPES = ("AV", "AVB", "PKG", "SF", "WT", "PTC", "BYTE", "LIVE", "TEXT", "BRIEF", "121",
               "VO", "VOXPOP", "SPL", "GFX", "NONE")  # NONE = No Visuals: the slug carries no type (owner, 26 Dec 2026)
_ONE_TYPE = "(" + "|".join(t for t in STORY_TYPES if t != "NONE") + ")"
_STORY_TYPE_CHECK = f"story_type IS NULL OR story_type = 'NONE' OR story_type ~ '^{_ONE_TYPE}(_{_ONE_TYPE}){{0,3}}$'"
# collecting: messages/files still arriving · needs_desk: slug cannot be built (unknown sender,
# no usable subject); intake_note says why · uploading: slug built, files going to FTP
# on_ftp: done · ftp_failed: retries used up
# ready: slug built, files kept here until the desk approves (FTP_UPLOAD_ON=approve)
INTAKE_STATES = ("collecting", "needs_desk", "ready", "uploading", "on_ftp", "ftp_failed")
# held: parked by the desk · sent_back: back to the reporter for more · duplicate: items.duplicate_of says of what
# merged: the desk merged it into another story (items.merged_into, app/services/merge.py); its messages and files are
# on that story until an un-merge (0021)
REVIEW_STATES = ("pending", "approved", "rejected", "held", "sent_back", "duplicate", "merged")
MEDIA_STATES = ("awaiting_upload", "downloading", "in_storage", "on_ftp", "failed", "skipped", "link_only")
# The codes seeded in 0005 (decision_actions, reject_reasons, approve_reasons); the tables hold the labels.
# reopen undoes a wrong decision and is left out of training (target 'exclude').
DECISION_ACTIONS = ("approve", "needs_more", "hold", "duplicate", "reject", "reopen")
DECISION_TARGETS = ("positive", "negative", "weak_positive", "exclude")
REJECT_REASONS = ("duplicate", "not_newsworthy", "pr_puff", "routine_event", "unverified", "no_visuals", "incomplete",
                  "wrong_beat", "too_late", "legal_risk", "communal_risk", "quality", "other")
REASON_OWNERS = ("scorer", "dedupe", "intake", "policy", "desk")  # which stage should have caught it
APPROVE_REASONS = ("must_carry", "exclusive", "good_visual", "audience", "ready_to_air", "follow_up", "filler")
# waiting: approved, files not yet on FTP · ready: in the feed (an UPDATE is a new ready row, the old one stays)
STORY_STATES = ("waiting", "ready")
STORY_KINDS = ("original", "update", "kill")
# previews: thumbnails and 480p clips of FTP footage (long transcodes kept off the intake/FTP queues)
# checks: the duplicate check, in its own loop so it never delays an upload (and an upload never delays it)
# portal_media: reporters' portal files from Cloudflare R2 (up to 5 GB), in a loop of their own
QUEUES = ("default", "media", "gpu", "cloud", "previews", "checks", "portal_media")
# story: news for the desk · press_release · day_plan · not_a_story: bounces, bulletins, newsletters
ITEM_KINDS = ("story", "press_release", "day_plan", "not_a_story")
# not_checked: nothing to match on (no district or no reporter slug, or not a story) · waiting: looked for on the
# newsroom FTP until footage_wait_until · found · not_found: still nothing at footage_wait_until · manual: the desk
# picked it · none: the desk says there is none
FOOTAGE_STATES = ("not_checked", "waiting", "found", "not_found", "manual", "none")
# footage_previews: what one FTP footage file is, and its thumbnail / 480p preview (app/services/footage_previews.py)
FOOTAGE_FILE_KINDS = ("image", "video", "other")
FOOTAGE_PREVIEW_STATES = ("pending", "done", "failed", "skipped")
EMBEDDING_DIM = 1024  # BGE-M3


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))


def _created() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


def _updated() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint(_in("role", ROLES), name="users_role_check"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    username: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    email: Mapped[str | None] = mapped_column(Text)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"), default=True)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class UserPermissionOverride(Base):
    """One permission set on or off for one user, whatever their role says (owner console). No row = the role decides.
    Keys are checked against app.security.CATALOGUE when written; a key that later leaves the catalogue is ignored."""
    __tablename__ = "user_permission_overrides"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    permission: Mapped[str] = mapped_column(Text, primary_key=True)
    allowed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    updated_at: Mapped[datetime] = _updated()


class Reporter(Base):
    """The reporter master: phone/email -> city code and reporter code for the slug."""
    __tablename__ = "reporters"

    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    name_hi: Mapped[str | None] = mapped_column(Text)  # for the reporter line in the story: संवाददाता: …
    slug_code: Mapped[str] = mapped_column(String(16), nullable=False)  # e.g. SUNITA
    city_code: Mapped[str | None] = mapped_column(String(8))  # e.g. UDR; the slug's city (defaults to the district)
    district: Mapped[str | None] = mapped_column(Text)  # free text, kept for older clients
    district_code: Mapped[str | None] = mapped_column(ForeignKey("locations.code"))  # links items to a district
    # Optional and only shown: the folder and the slug go by the district (owner, 24 Dec 2026)
    sub_district: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(String(20), unique=True)  # digits only, with country code
    # The first address, kept for older clients. All addresses (this one included) are in reporter_emails.
    email: Mapped[str | None] = mapped_column(Text, unique=True)  # stored lowercase
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"), default=True)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    emails: Mapped[list["ReporterEmail"]] = relationship(
        lazy="selectin", order_by="ReporterEmail.position", cascade="all, delete-orphan")
    phones: Mapped[list["ReporterPhone"]] = relationship(
        lazy="selectin", order_by="ReporterPhone.position", cascade="all, delete-orphan")

    @property
    def email_list(self) -> list[str]:
        """Every address, the first one first (a reporter created the old way may only have `email`)."""
        out = [e.email for e in self.emails]
        if self.email and self.email not in out:
            out.insert(0, self.email)
        return out

    @property
    def phone_list(self) -> list[str]:
        """Every number (digits, country code), the first one first (a reporter created the old way may only have `phone`)."""
        out = [p.phone for p in self.phones]
        if self.phone and self.phone not in out:
            out.insert(0, self.phone)
        return out


class ReporterEmail(Base):
    """A reporter can mail from several addresses; a message from any of them is that reporter's."""
    __tablename__ = "reporter_emails"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    reporter_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("reporters.id", ondelete="CASCADE"), nullable=False,
                                                   index=True)
    email: Mapped[str] = mapped_column(Text, nullable=False, unique=True)  # stored lowercase
    position: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    created_at: Mapped[datetime] = _created()


class ReporterPhone(Base):
    """A reporter can message from several numbers; a WhatsApp message from any of them is that reporter's."""
    __tablename__ = "reporter_phones"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    reporter_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("reporters.id", ondelete="CASCADE"), nullable=False,
                                                   index=True)
    phone: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)  # digits only, with country code
    position: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    created_at: Mapped[datetime] = _created()


class KnownNumber(Base):
    """A number the desk knows that is not a reporter (desk staff, offices, officials, sources): the name shows
    instead of "Unknown sender", and nobody has to add them as reporters."""
    __tablename__ = "known_numbers"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    phone: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)  # digits only, with country code
    name: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, server_default="other", default="other")
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()


class UserSession(Base):
    __tablename__ = "sessions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    csrf_token: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = _created()


class Item(Base):
    __tablename__ = "items"
    __table_args__ = (
        CheckConstraint(_in("source", SOURCES), name="items_source_check"),
        CheckConstraint(_in("intake_state", INTAKE_STATES), name="items_intake_state_check"),
        CheckConstraint(_in("review_state", REVIEW_STATES), name="items_review_state_check"),
        CheckConstraint(_STORY_TYPE_CHECK, name="items_story_type_check"),
        CheckConstraint(_in("priority", PRIORITIES), name="items_priority_check"),
        CheckConstraint(_in("kind", ITEM_KINDS), name="items_kind_check"),
        CheckConstraint(_in("footage_status", FOOTAGE_STATES), name="items_footage_status_check"),
        CheckConstraint("duplicate_of IS NULL OR duplicate_of <> id", name="items_no_self_duplicate"),
        CheckConstraint("merged_into IS NULL OR merged_into <> id", name="items_not_merged_into_self"),  # 0021
        # a merged story always has its target, and only a merged one has one (0021)
        CheckConstraint("(review_state = 'merged') = (merged_into IS NOT NULL)", name="items_merged_has_target"),
        CheckConstraint("cardinality(entities) <= 3", name="items_entities_max3"),  # 0016
        Index("items_received_idx", "received_at"),
        Index("items_conversation_idx", "source", "conversation_key"),
        # one story per "+ New story" form sent: conversation_key is desk:<client_id> (0026)
        Index("items_desk_client_key", "conversation_key", unique=True, postgresql_where=text("source = 'desk'")),
        Index("items_kind_received_idx", "kind", "received_at"),
        Index("items_slug_key_idx", "slug_key"),
        Index("items_slug_lower_idx", text("lower(slug)")),  # same_slug_ci: one folder per slug, any case
        Index("items_ftp_folder_lower_idx", text("lower(ftp_folder)")),  # stories sharing an FTP folder (0018)
        Index("items_footage_due_idx", "footage_checked_at",
              postgresql_where=text("footage_status IN ('waiting', 'found')")),
        Index("items_event_key_idx", "event_key", postgresql_where=text("event_key IS NOT NULL")),
        Index("items_duplicate_of_idx", "duplicate_of", postgresql_where=text("duplicate_of IS NOT NULL")),
        Index("items_merged_into_idx", "merged_into", postgresql_where=text("merged_into IS NOT NULL")),  # 0021
        Index("items_list_at_idx", text("(COALESCE(last_piece_at, received_at)) DESC")),  # the desk list (0021)
        # ops status (0009)
        Index("ix_items_open_review", "review_state",
              postgresql_where=text("review_state IN ('pending', 'held', 'sent_back')")),
        Index("ix_items_in_intake", "intake_state",
              postgresql_where=text("intake_state IN ('collecting', 'uploading')")),
        Index("ix_items_whatsapp_last", "last_message_at", postgresql_where=text("source = 'whatsapp'")),
        # the sender's usual district (app/services/district_suggest.py, 0019): only stories that have a district
        Index("items_reporter_district_idx", "reporter_id", "received_at",
              postgresql_where=text("district_code IS NOT NULL")),
        Index("items_sender_district_idx", "source", "sender_contact", "received_at",
              postgresql_where=text("district_code IS NOT NULL")),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    reporter_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("reporters.id"))
    sender_name: Mapped[str | None] = mapped_column(Text)
    sender_contact: Mapped[str | None] = mapped_column(Text)  # phone digits or email
    conversation_key: Mapped[str | None] = mapped_column(Text)  # WhatsApp wa_id or email conversationId
    headline: Mapped[str] = mapped_column(Text, nullable=False, server_default="", default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, server_default="", default="")
    slug_subject: Mapped[str | None] = mapped_column(Text)  # English keywords for the slug, if given
    story_type: Mapped[str | None] = mapped_column(String(40))  # one, or several joined as in the slug: AV_AVB (0036)
    category: Mapped[str | None] = mapped_column(Text)
    priority: Mapped[str] = mapped_column(String(16), nullable=False, server_default="normal", default="normal")
    tags: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, server_default=text("'{}'"), default=list)
    city_code: Mapped[str | None] = mapped_column(String(8))  # overrides the reporter's city for this story
    slug: Mapped[str | None] = mapped_column(String(160))  # not unique: one slug, one FTP folder (160 since 0021)
    slug_edited: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"), default=False)
    ftp_folder: Mapped[str | None] = mapped_column(Text)
    # The place folder inside the district's folder (a key of locations.folder_rules.places), picked at Approve
    place_folder: Mapped[str | None] = mapped_column(Text)
    # Portal v2 stories are saved on arrival, before the desk decides, in Vartamaan_DND laid out like the district's own
    # folders (0023); the approve step then leaves them where they are.
    arrival_save: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"), default=False)
    intake_state: Mapped[str] = mapped_column(String(24), nullable=False, server_default="collecting", default="collecting")
    intake_note: Mapped[str | None] = mapped_column(Text)
    review_state: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending", default="pending")
    reject_reason: Mapped[str | None] = mapped_column(String(32))
    reject_note: Mapped[str | None] = mapped_column(Text)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_message_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    # The received_at of the newest story merged into this one, when later than its own; NULL = received_at
    # (app/services/merge.py). The desk list places a story at COALESCE(last_piece_at, received_at): list_at() (0021)
    last_piece_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1", default=1)
    # True for a random 10%: the desk sees no AI panel or AI draft, so these decisions are clean labels.
    blind: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"), default=False)
    embedding = mapped_column(Vector(EMBEDDING_DIM), nullable=True)  # filled by the dedupe step (AI stage)
    event_key: Mapped[str | None] = mapped_column(Text)  # one real-world event across items (AI stage), with embedding
    # Brain tags (app/brain, migration 0016). Values come from config (BRAIN_* settings), not from fixed lists here.
    beat: Mapped[str | None] = mapped_column(Text)
    event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("story_events.id", ondelete="SET NULL"))
    entities: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, server_default=text("'{}'"), default=list)
    urgency: Mapped[str | None] = mapped_column(Text)  # BREAKING / TODAY / CAN_WAIT (priority stays for FLASH)
    sensitivity: Mapped[str | None] = mapped_column(Text)  # NORMAL / VERIFY / LEGAL
    sub_location: Mapped[str | None] = mapped_column(Text)  # the town in the dateline, from the rule tagger
    district_confidence: Mapped[str | None] = mapped_column(Text)  # HIGH / MEDIUM / LOW / NONE (rule tagger)
    # Who set each tag: {"beat": "ai", "district": "rule", "urgency": "human", ...}. "human" = the desk changed or
    # explicitly confirmed it.
    tag_sources: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict)
    # loaded when read (no query while event_id is empty); the desk list loads it for a whole page (review 18)
    story_event: Mapped["StoryEvent | None"] = relationship(lazy="select", viewonly=True)
    # Set when the desk marks this item a duplicate, so the card can show of what
    duplicate_of: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("items.id", ondelete="SET NULL"))
    # Set when the desk merged this story into another (review_state merged): the story that now holds its messages
    # and files (app/services/merge.py, 0021). RESTRICT: a target is never deleted while stories are merged into it.
    merged_into: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("items.id", ondelete="RESTRICT"))
    # The slug the reporter typed (subject, else first line), what it says, and what kind of message this is
    reporter_slug: Mapped[str | None] = mapped_column(Text)
    slug_key: Mapped[str | None] = mapped_column(Text)  # lowercase a-z 0-9 only: matching resends and FTP folders
    parsed: Mapped[dict | None] = mapped_column(JSONB)  # {date, city_token, type, reporter_name}
    kind: Mapped[str] = mapped_column(String(16), nullable=False, server_default="story", default="story")
    district_code: Mapped[str | None] = mapped_column(ForeignKey("locations.code"))
    # Shown to the desk, never applied by itself (0019): {code, name, name_hi, source, reason}; null once the story has
    # a district or the desk decided it (app/services/district_suggest.py)
    district_suggestion: Mapped[dict | None] = mapped_column(JSONB)
    # The reporter's own footage on the newsroom FTP (app/services/footage.py)
    footage_status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="not_checked",
                                                default="not_checked")
    footage_path: Mapped[str | None] = mapped_column(Text)
    footage_files: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list)
    # {"path": footage_path, "names": [...]}: files the desk took off the story. Counts only while the path is the same
    footage_left_out: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    footage_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0", default=0)
    footage_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    footage_wait_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    reporter: Mapped["Reporter | None"] = relationship(lazy="selectin")  # not "joined": rows are locked FOR UPDATE
    district: Mapped["Location | None"] = relationship(lazy="selectin")
    media: Mapped[list["Media"]] = relationship(back_populates="item", order_by="Media.created_at",
                                                foreign_keys="Media.item_id")
    # Oldest first (the desk chat reads them in this order); created_at breaks a tie of equal received_at
    messages: Mapped[list["Message"]] = relationship(order_by="[Message.received_at, Message.created_at]",
                                                     foreign_keys="Message.item_id")
    # Who made the last decision, for "Rejected by ..." on the desk. Loaded on use (the desk list batches it with
    # selectinload), so the portal, the workers and intake's locked refresh don't pay for a users query
    reviewer: Mapped["User | None"] = relationship(foreign_keys=[reviewed_by], viewonly=True)
    # The desk's decisions, oldest first: the chat thread shows them between the messages. Read only here:
    # decisions are append-only rows written by app/api/desk.py
    decisions: Mapped[list["Decision"]] = relationship(
        primaryjoin="Item.id == Decision.item_id", order_by="[Decision.created_at, Decision.id]", viewonly=True)


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="messages_source_external_id_key"),
        CheckConstraint(_in("source", SOURCES), name="messages_source_check"),
        CheckConstraint(_in("direction", MESSAGE_DIRECTIONS), name="messages_direction_check"),
        CheckConstraint("delivery_status IS NULL OR " + _in("delivery_status", DELIVERY_STATUSES),
                        name="messages_delivery_status_check"),
        # un-merge finds what a merge moved (0021): only moved rows
        Index("ix_messages_origin_item", "origin_item_id", postgresql_where=text("origin_item_id IS NOT NULL")),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    external_id: Mapped[str] = mapped_column(Text, nullable=False)
    sender_contact: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text, nullable=False, server_default="", default="")
    raw: Mapped[dict | None] = mapped_column(JSONB)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # in: sent to the newsroom. out: a reply the newsroom sent from its WhatsApp Business app (0024), shown in the
    # conversation only, never in the story's text, slug or unread count.
    direction: Mapped[str] = mapped_column(String(3), nullable=False, server_default="in", default="in")
    # An out reply's WhatsApp ticks (Meta's status updates): sent < delivered < read, or failed; never moves back
    delivery_status: Mapped[str | None] = mapped_column(String(9))
    delivery_status_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The sender edited or deleted it in WhatsApp (0032, app/services/message_edits.py). edits: [{id, at, text (the
    # earlier one), applied, raw}]; changed_at: when Samvadia took the change in (unread counts)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    edits: Mapped[list | None] = mapped_column(JSONB)
    # A merge moved this message here from that story; an un-merge moves it back (0021). NULL: it came in here.
    origin_item_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("items.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _created()


class Media(Base):
    __tablename__ = "media"
    __table_args__ = (
        CheckConstraint(_in("state", MEDIA_STATES), name="media_state_check"),
        Index("ix_media_on_ftp_updated", "updated_at", postgresql_where=text("state = 'on_ftp'")),  # ops status (0009)
        # purge_previews (0010): only rows still holding a derived file, so both stay small
        Index("ix_media_preview_expires", "preview_expires_at", postgresql_where=text("preview_key IS NOT NULL")),
        Index("ix_media_thumb_created", "created_at", postgresql_where=text("thumb_key IS NOT NULL")),
        # un-merge finds what a merge moved (0021): only moved rows
        Index("ix_media_origin_item", "origin_item_id", postgresql_where=text("origin_item_id IS NOT NULL")),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), nullable=False, index=True)
    message_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("messages.id", ondelete="SET NULL"))
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    original_name: Mapped[str | None] = mapped_column(Text)  # as sent; None for WhatsApp photos/videos
    file_name: Mapped[str | None] = mapped_column(Text)  # final name inside the slug folder
    content_type: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, server_default="other", default="other")
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    sha256: Mapped[str | None] = mapped_column(String(64))
    external_ref: Mapped[str | None] = mapped_column(Text)  # WhatsApp media id or Graph attachment id
    storage_key: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    ftp_path: Mapped[str | None] = mapped_column(Text)
    # The full FTP path a write of this file was begun at, recorded right before its first byte (0018): only a file
    # at this very path is taken as ours on a retry (finished by appending), never one under a name recorded elsewhere.
    ftp_write_path: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    # The desk took it off the story in New story (0030): it stays with its message and is not saved with the story
    left_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # A merge moved this file here from that story; an un-merge moves it back (0021). NULL: it came in here.
    origin_item_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("items.id", ondelete="SET NULL"))
    storage_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Desk chat view (0010, app/services/previews.py): what the file is, and derived copies kept in Storage under
    # previews/<id>/ after the original has gone to FTP. The thumbnail goes THUMB_KEEP_DAYS after created_at.
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    duration_seconds: Mapped[float | None] = mapped_column(Double)
    thumb_key: Mapped[str | None] = mapped_column(Text)
    preview_key: Mapped[str | None] = mapped_column(Text)
    preview_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    item: Mapped[Item] = relationship(back_populates="media", foreign_keys=[item_id])


# joining: Complete is joining the parts into Storage (no row lock held meanwhile); the clean-up resets a dead one
DESK_UPLOAD_STATES = ("uploading", "joining", "done", "cancelled")


class DeskUpload(Base):
    """One file the desk sends to a story in parts (app/services/desk_uploads.py, 0026): the Cloudflare tunnel takes at
    most 100 MB per request. The parts wait on disk until the file is joined and stored as a media row (media_id)."""
    __tablename__ = "desk_uploads"
    __table_args__ = (
        CheckConstraint(_in("state", DESK_UPLOAD_STATES), name="desk_uploads_state_check"),
        CheckConstraint("size_bytes > 0", name="desk_uploads_size_bytes_check"),
        CheckConstraint("part_size > 0", name="desk_uploads_part_size_check"),
        CheckConstraint("parts > 0", name="desk_uploads_parts_check"),
        Index("ix_desk_uploads_item", "item_id"),
        Index("ix_desk_uploads_open", "updated_at", postgresql_where=text("state IN ('uploading', 'joining')")),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str | None] = mapped_column(Text)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    part_size: Mapped[int] = mapped_column(Integer, nullable=False)
    parts: Mapped[int] = mapped_column(Integer, nullable=False)
    parts_done: Mapped[list[int]] = mapped_column(ARRAY(Integer), nullable=False, server_default=text("'{}'"),
                                                  default=list)
    state: Mapped[str] = mapped_column(String(16), nullable=False, server_default="uploading", default="uploading")
    media_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("media.id", ondelete="SET NULL"))
    # While joining: the Storage key the file is being written to, so the clean-up can delete a half-stored one
    storage_key: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class DecisionAction(Base):
    """What the desk can do with an item, and how a training run reads it (target)."""
    __tablename__ = "decision_actions"
    __table_args__ = (CheckConstraint(_in("target", DECISION_TARGETS), name="decision_actions_target_check"),)

    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    label_en: Mapped[str] = mapped_column(Text, nullable=False)
    label_hi: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str] = mapped_column(String(16), nullable=False)
    sort_order: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0", default=0)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"), default=True)


class RejectReason(Base):
    """Why the desk said no, and which stage (owner) should learn from it."""
    __tablename__ = "reject_reasons"
    __table_args__ = (CheckConstraint(_in("owner", REASON_OWNERS), name="reject_reasons_owner_check"),)

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    label_en: Mapped[str] = mapped_column(Text, nullable=False)
    label_hi: Mapped[str] = mapped_column(Text, nullable=False)
    owner: Mapped[str] = mapped_column(String(16), nullable=False)
    sort_order: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0", default=0)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"), default=True)


class ApproveReason(Base):
    """Why the desk said yes (optional on approve)."""
    __tablename__ = "approve_reasons"

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    label_en: Mapped[str] = mapped_column(Text, nullable=False)
    label_hi: Mapped[str] = mapped_column(Text, nullable=False)
    sort_order: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0", default=0)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"), default=True)


class Decision(Base):
    """Append-only. A changed mind is a new row. Each row is a training label: what the desk saw, did, and why."""
    __tablename__ = "decisions"
    __table_args__ = (
        CheckConstraint("action <> 'reject' OR reject_reason IS NOT NULL", name="reject_needs_reason"),
        CheckConstraint("action <> 'duplicate' OR duplicate_of IS NOT NULL", name="duplicate_needs_target"),
        CheckConstraint("duplicate_of IS NULL OR duplicate_of <> item_id", name="no_self_duplicate"),
        CheckConstraint("importance IS NULL OR importance BETWEEN 1 AND 5", name="decisions_importance_check"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(16), ForeignKey("decision_actions.code"), nullable=False)
    reject_reason: Mapped[str | None] = mapped_column(String(32), ForeignKey("reject_reasons.code"))
    approve_reason: Mapped[str | None] = mapped_column(String(32), ForeignKey("approve_reasons.code"))
    importance: Mapped[int | None] = mapped_column(SmallInteger)  # 1-5, the desk's call
    duplicate_of: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("items.id"))
    note: Mapped[str | None] = mapped_column(Text)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)  # the item as the desk saw it
    seconds_on_item: Mapped[int | None] = mapped_column(Integer)  # from opening the item to deciding
    was_blind: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"), default=False)
    # The training label (brain, migration 0016): the tags as the desk left them, the brain call they answer, whether
    # the AI's tags were on screen, and whether every tag was shown and confirmed or edited
    final_tags: Mapped[dict | None] = mapped_column(JSONB)
    ai_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("ai_runs.id", ondelete="SET NULL"))
    tags_shown: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"), default=False)
    tags_complete: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"), default=False)
    # What the AI panel showed (empty for blind items, and until the AI stage exists)
    ai_score_shown: Mapped[int | None] = mapped_column(SmallInteger)
    ai_verdict_shown: Mapped[str | None] = mapped_column(Text)
    ai_model_version: Mapped[str | None] = mapped_column(Text)
    # The copy as it went out, and how far the desk moved it from the reporter's
    headline_final: Mapped[str | None] = mapped_column(Text)
    body_final: Mapped[str | None] = mapped_column(Text)
    slug_final: Mapped[str | None] = mapped_column(Text)
    headline_changed: Mapped[bool | None] = mapped_column(Boolean)
    body_edit_distance: Mapped[int | None] = mapped_column(Integer)
    # Filled later by the Octopus read-back
    aired: Mapped[bool | None] = mapped_column(Boolean)
    bulletin: Mapped[str | None] = mapped_column(Text)
    was_lead: Mapped[bool | None] = mapped_column(Boolean)
    created_at: Mapped[datetime] = _created()

    user: Mapped["User"] = relationship(lazy="selectin", viewonly=True)


Index("decisions_created_idx", Decision.created_at.desc())
Index("decisions_user_created_idx", Decision.user_id, Decision.created_at.desc())


class Audit(Base):
    __tablename__ = "audit"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    # Who acted when it was not a signed-in user: "owner:<sentry username>" (owner console). NULL otherwise.
    actor: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target_type: Mapped[str] = mapped_column(Text, nullable=False)
    target_id: Mapped[str] = mapped_column(Text, nullable=False)
    before: Mapped[dict | None] = mapped_column(JSONB)
    after: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _created()


Index("audit_target_created_idx", Audit.target_type, Audit.created_at.desc(), Audit.id.desc())


class Job(Base):
    """Background work. The worker claims rows with FOR UPDATE SKIP LOCKED."""
    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'running', 'done', 'failed')", name="jobs_status_check"),
        Index("jobs_pick_idx", "status", "queue", "run_after"),
        Index("ix_jobs_status_updated", "status", "updated_at"),  # ops status (0009)
        Index("jobs_dedupe_key", "dedupe_key", unique=True, postgresql_where=text("status IN ('pending', 'running')")),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(String(48), nullable=False)
    queue: Mapped[str] = mapped_column(String(16), nullable=False, server_default="default", default="default")
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending", default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="4", default=4)
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    dedupe_key: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class Event(Base):
    """Live updates for the SSE stream. Kept 24 hours so a reconnecting browser can catch up."""
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    app: Mapped[str] = mapped_column(String(16), nullable=False)  # desk | reporter
    type: Mapped[str] = mapped_column(String(48), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = _created()


class Location(Base):
    """City codes for the slug and the desk's location picker (seeded from the desk UI's list)."""
    __tablename__ = "locations"

    code: Mapped[str] = mapped_column(String(8), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)  # English: the feed's <category>
    name_hi: Mapped[str | None] = mapped_column(Text)  # Hindi: the city line and bureau in the story text
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"), default=True)
    aliases: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, server_default=text("'{}'"), default=list)
    ftp_folder: Mapped[str | None] = mapped_column(Text)  # the district's top folder on the newsroom FTP
    # Optional matcher overrides, e.g. {"containers": false} or {"max_depth": 5}; see app/services/footage.py;
    # {"places": {folder: name}}: places with a folder of their own inside the district's (app/services/save_place.py)
    folder_rules: Mapped[dict | None] = mapped_column(JSONB)


class FetchRun(Base):
    """What each pull added: backs the desk's Refresh result and fetch history."""
    __tablename__ = "fetch_runs"
    __table_args__ = (CheckConstraint("source IN ('whatsapp', 'outlook', 'octopus')", name="fetch_runs_source_check"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    added: Mapped[int] = mapped_column(Integer, nullable=False)
    titles: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, server_default=text("'{}'"), default=list)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)


class Story(Base):
    """What we published to Octopus. One item can have several stories (original, then UPDATEs, then KILL).
    A story row is never edited after it is ready: Octopus ignores a GUID it has seen, so a change is a new row."""
    __tablename__ = "stories"
    __table_args__ = (
        CheckConstraint(_in("state", STORY_STATES), name="stories_state_check"),
        CheckConstraint(_in("kind", STORY_KINDS), name="stories_kind_check"),
        UniqueConstraint("item_id", "version", name="stories_item_version_key"),
        Index("stories_feed_idx", "state", "published_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    replaces_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("stories.id"))
    slug: Mapped[str] = mapped_column(String(160), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)  # FLASH / UPDATE / KILL prefix + slug
    description: Mapped[str] = mapped_column(Text, nullable=False)  # city line, body, reporter line, (( )) block
    district: Mapped[str] = mapped_column(Text, nullable=False)  # the feed's first <category>
    guid: Mapped[str] = mapped_column(Text, nullable=False, unique=True)  # vartmaan-{story id}-v{version}, never reused
    read_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # set when it enters the feed
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = _created()


class FeedLog(Base):
    """Every request for the Octopus feed. RSS has no delivery receipt; this log is our only proof of collection."""
    __tablename__ = "feed_log"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    client_ip: Mapped[str | None] = mapped_column(Text)
    status: Mapped[int] = mapped_column(Integer, nullable=False)  # 200, 304, 204 for a HEAD, or 404 when refused
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    user_agent: Mapped[str | None] = mapped_column(Text)


class OpsLog(Base):
    """Every log line at OPS_LOG_LEVEL and up, already redacted (app/opslog.py). Sentry pulls it through
    GET /owner/logs with id as the cursor. Kept OPS_LOG_KEEP_DAYS (cleanup)."""
    __tablename__ = "ops_log"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False,
                                         index=True)  # the logger's time, not the insert time
    system: Mapped[str] = mapped_column(Text, nullable=False)  # samvadia-api | samvadia-worker
    level: Mapped[str] = mapped_column(Text, nullable=False)  # debug | info | warn | error
    logger: Mapped[str | None] = mapped_column(Text)
    message: Mapped[str] = mapped_column(Text, nullable=False)  # max 2000 chars
    slug: Mapped[str | None] = mapped_column(Text)
    item_id: Mapped[str | None] = mapped_column(Text)
    fields: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))  # scalars only, max 20 keys


class OpsHeartbeat(Base):
    """One row per running process (api, worker, worker:<queues>), beaten every 30 s. Kept 7 days after the last."""
    __tablename__ = "ops_heartbeat"

    process: Mapped[str] = mapped_column(Text, primary_key=True)
    system: Mapped[str] = mapped_column(Text, nullable=False)
    host: Mapped[str] = mapped_column(Text, nullable=False)
    pid: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    beat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    info: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))


LOGIN_APPS = ("assignment-desk", "reporter-portal")
LOGIN_RESULTS = ("success", "bad_password", "totp_failed", "locked", "unknown_user")


class LoginEvent(Base):
    """Every sign-in attempt, append-only (dev-docs/ops-status-contract.md section 5). Written by POST /auth/login
    on its own session, never failing the login. Read by GET /owner/ops/logins. Kept 90 days (cleanup)."""
    __tablename__ = "login_event"
    __table_args__ = (
        CheckConstraint(_in("app", LOGIN_APPS), name="login_event_app_check"),
        CheckConstraint(_in("result", LOGIN_RESULTS), name="login_event_result_check"),
        Index("ix_login_event_at", "at"),
        Index("ix_login_event_session", "session_id", postgresql_where=text("session_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    app: Mapped[str] = mapped_column(Text, nullable=False)
    username: Mapped[str] = mapped_column(Text, nullable=False)  # as typed (max 200)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    ip: Mapped[str | None] = mapped_column(Text)
    user_agent: Mapped[str | None] = mapped_column(Text)  # max 200
    result: Mapped[str] = mapped_column(Text, nullable=False)
    # The session a successful sign-in started (no foreign key: sessions are deleted at logout); gives the IP of
    # an active session
    session_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))


class FootagePreview(Base):
    """Thumbnail and preview of one file of a reporter's own footage on the newsroom FTP, keyed by the file's identity
    (full FTP path, size, modified time), so items that point at the same folder share the work and a re-check
    never redoes a file that did not change. Derived files live in Storage under previews/footage/<key>/; purged
    like the media previews (preview_expires_at, THUMB_KEEP_DAYS after made_at). Not linked to items: an item's
    footage_files say which keys are its own (app/services/footage_previews.py)."""
    __tablename__ = "footage_previews"
    __table_args__ = (
        CheckConstraint(_in("kind", FOOTAGE_FILE_KINDS), name="footage_previews_kind_check"),
        CheckConstraint(_in("state", FOOTAGE_PREVIEW_STATES), name="footage_previews_state_check"),
        # purge_previews: only rows still holding a derived file
        Index("ix_footage_previews_expires", "preview_expires_at", postgresql_where=text("preview_key IS NOT NULL")),
        Index("ix_footage_previews_thumb_made", "made_at", postgresql_where=text("thumb_key IS NOT NULL")),
    )

    key: Mapped[str] = mapped_column(String(20), primary_key=True)  # sha1("<path>|<size>|<modified>")[:20]
    path: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int | None] = mapped_column(BigInteger)
    modified: Mapped[str | None] = mapped_column(Text)  # as in items.footage_files (ISO, UTC, "Z")
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    duration_seconds: Mapped[float | None] = mapped_column(Double)
    thumb_key: Mapped[str | None] = mapped_column(Text)
    preview_key: Mapped[str | None] = mapped_column(Text)
    preview_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(8), nullable=False, server_default="pending", default="pending")
    error: Mapped[str | None] = mapped_column(Text)
    made_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # the last attempt, done or not
    created_at: Mapped[datetime] = _created()


class CameraLink(Base):
    """A video on the camera ingest drive that belongs to a story (0028, app/services/camera_links.py). The file stays on
    that drive. removed_at: the desk took it off, so the automatic match leaves it off."""
    __tablename__ = "camera_links"
    __table_args__ = (
        CheckConstraint("how IN ('name', 'slug', 'desk')", name="camera_links_how_check"),
        UniqueConstraint("item_id", "path", name="camera_links_once"),
        Index("camera_links_path_idx", "path", postgresql_where=text("removed_at IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()"))
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)  # from the drive's top: 2026/DECEMBER/22 DEC/NAME.MXF
    is_dir: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"), default=False)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    modified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    how: Mapped[str] = mapped_column(Text, nullable=False)  # name / slug: attached by itself; desk: picked
    added_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = _created()
    removed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ItemRead(Base):
    """Per-person read state of a desk story, like WhatsApp's: when this user last opened it, or that they marked it
    unread. No row: never opened (app/services/reads.py has the unread rule and the baseline cutoff)."""
    __tablename__ = "item_reads"
    __table_args__ = (Index("ix_item_reads_item", "item_id"),)  # ON DELETE CASCADE from items

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), primary_key=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    marked_unread: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"), default=False)


class DuplicateMatch(Base):
    """A pair of stories the duplicate check found alike (app/services/duplicates.py): item_id was checked, other_id
    is the story it looks like. score 0..1; level likely | possible; reasons: what matched. The desk decides."""
    __tablename__ = "duplicate_matches"
    __table_args__ = (Index("ix_duplicate_matches_other", "other_id"),
                      CheckConstraint("level IN ('likely', 'possible')", name="duplicate_matches_level_check"),
                      CheckConstraint("item_id <> other_id", name="duplicate_matches_check"),
                      # 0016
                      CheckConstraint("found_by IN ('reporter', 'stage_b')", name="duplicate_matches_found_by_check"),
                      CheckConstraint("kind IN ('duplicate', 'update', 'companion', 'possible')",
                                      name="duplicate_matches_kind_check"),
                      CheckConstraint("outcome IS NULL OR outcome IN ('confirmed', 'dismissed')",
                                      name="duplicate_matches_outcome_check"))

    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), primary_key=True)
    other_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), primary_key=True)
    score: Mapped[float] = mapped_column(Double, nullable=False)
    level: Mapped[str] = mapped_column(Text, nullable=False)
    reasons: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list)
    # duplicate | update | companion | possible, and what the desk said: confirmed | dismissed (training data for
    # the threshold later)
    # which rule found the pair: reporter (2 Dec, same reporter's resends) or stage_b (meaning, same district)
    found_by: Mapped[str] = mapped_column(Text, primary_key=True, server_default="reporter", default="reporter")
    kind: Mapped[str] = mapped_column(Text, nullable=False, server_default="possible", default="possible")
    outcome: Mapped[str | None] = mapped_column(Text)
    outcome_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    outcome_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class StoryEvent(Base):
    """One real-world storyline that stories are grouped under (an election, a strike). The brain picks a recent one
    of the same district or proposes a new name; the desk confirms."""
    __tablename__ = "story_events"
    __table_args__ = (Index("ix_story_events_candidates", "org_id", "district_code", "last_seen"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    parent_event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("story_events.id", ondelete="SET NULL"))
    beat: Mapped[str | None] = mapped_column(Text)
    district_code: Mapped[str | None] = mapped_column(ForeignKey("locations.code"))
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at: Mapped[datetime] = _created()


class AiRun(Base):
    """One brain call, failed ones included: the exact prompt, the raw and parsed answer, errors and latency. A
    decision points at the run it answers (decisions.ai_run_id); training replays prompt_messages."""
    __tablename__ = "ai_runs"
    __table_args__ = (Index("ix_ai_runs_item", "item_id", "created_at"),
                      Index("ix_ai_runs_version", "prompt_version", "created_at"))

    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), nullable=False)
    desk: Mapped[str] = mapped_column(Text, nullable=False, server_default="assignment", default="assignment")
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    model_version: Mapped[str | None] = mapped_column(Text)
    adapter_version: Mapped[str | None] = mapped_column(Text)
    prompt_messages: Mapped[list] = mapped_column(JSONB, nullable=False)
    raw_output: Mapped[str | None] = mapped_column(Text)
    parsed_output: Mapped[dict | None] = mapped_column(JSONB)
    errors: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = _created()


class ProducerMemory(Base):
    """Layer 2 (not switched on): rules learned per producer from their decisions. Empty until the nightly job."""
    __tablename__ = "producer_memory"

    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    producer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    learned_rules: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list)
    decisions_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"), default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ModelRegistry(Base):
    """Trained adapters and their scores (empty until the first fine-tune). status CANDIDATE / CHAMPION / RETIRED."""
    __tablename__ = "model_registry"
    __table_args__ = (CheckConstraint("status IN ('CANDIDATE', 'CHAMPION', 'RETIRED')",
                                      name="model_registry_status_check"),)

    version: Mapped[str] = mapped_column(Text, primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    desk: Mapped[str] = mapped_column(Text, nullable=False, server_default="assignment", default="assignment")
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    adapter_path: Mapped[str | None] = mapped_column(Text)
    trained_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    train_rows: Mapped[int | None] = mapped_column(Integer)
    metrics: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="CANDIDATE", default="CANDIDATE")
    created_at: Mapped[datetime] = _created()


class IntakeFailure(Base):
    """A WhatsApp message or email that could not be stored (app/services/missed.py): kept with its raw content and
    retried; after INTAKE_RETRY_HOURS it becomes a warning story on the desk. Nothing is dropped silently."""
    __tablename__ = "intake_failures"
    __table_args__ = (UniqueConstraint("source", "external_id"),
                      CheckConstraint("source IN ('whatsapp', 'outlook')", name="intake_failures_source_check"),
                      CheckConstraint("resolved_how IN ('stored', 'warning_story')",
                                      name="intake_failures_resolved_how_check"),
                      Index("ix_intake_failures_open", "last_tried_at", postgresql_where=text("resolved_at IS NULL")))

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    external_id: Mapped[str] = mapped_column(Text, nullable=False)
    sender_contact: Mapped[str | None] = mapped_column(Text)
    sender_name: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    raw: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict)
    error: Mapped[str] = mapped_column(Text, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"), default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_tried_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_how: Mapped[str | None] = mapped_column(Text)
    item_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("items.id", ondelete="SET NULL"))


class KV(Base):
    """Small bits of state, e.g. the Outlook delta link."""
    __tablename__ = "kv"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[dict] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = _updated()
