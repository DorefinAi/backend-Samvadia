"""Merge stories by hand (desk module B), and slugs up to 160 characters

items.merged_into (uuid, nullable, FK items ON DELETE RESTRICT): set on a story the desk merged into another (the
target, the earliest of them). Its review_state is then 'merged' (a new value in items_review_state_check); the row is
kept, so an un-merge can bring it back. A merged story always has its target and only a merged one has one
(items_merged_has_target); a target cannot be deleted while stories are merged into it (RESTRICT: un-merge first).
Partial index on merged_into (only merged rows).

items.last_piece_at (timestamptz, nullable, no default): the received_at of the newest story merged into this one,
when later than its own; NULL = its own received_at. The desk list filters and orders on
COALESCE(last_piece_at, received_at) (index items_list_at_idx). Nothing is backfilled: NULL is right for every row.

messages.origin_item_id / media.origin_item_id (uuid, nullable, FK items ON DELETE SET NULL): set on a message or file
moved into the target by a merge: the story it came from, so an un-merge puts it back. NULL for everything else.

items.slug and stories.slug: varchar(96) -> varchar(160). Widening a varchar is a catalogue change in Postgres (no table
rewrite).

Locks, in two steps:
1. One short transaction (lock_timeout 5s): the new columns (nullable, no default: no rewrite), every foreign key and
   check added NOT VALID (no scan of existing rows), the review-state check swapped, the slugs widened. This takes
   ACCESS EXCLUSIVE on items, messages, media and stories for a moment (catalogue changes only, no scan): writes and
   reads of those tables wait for it, usually well under a second.
2. Committed, then each statement on its own (autocommit): VALIDATE of every new constraint (SHARE UPDATE EXCLUSIVE:
   reads and writes go on; FKs also take ROW SHARE on items) and CREATE INDEX CONCURRENTLY of the four indexes (writes go
   on). These scan the tables, seconds on today's sizes.
Run it in a quiet window anyway (no desk work, the worker idle): step 1 has to wait for every open transaction on those
tables, and a long one makes it time out (then run again when quieter), and CREATE INDEX CONCURRENTLY waits for open
transactions too. Safe to run again: every step checks what is already there (an index left invalid by a failed
concurrent build is dropped and built again).

Downgrade: refused (raises, nothing changed) while any story is review_state 'merged': un-merge them in the desk first.
Then drops the four columns, the constraints and the indexes, and puts back the old check and varchar(96). Narrowing
the slugs fails (on purpose, nothing is cut) while a slug longer than 96 exists. One transaction (it is the rare way).

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-08
"""

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
NEW_REVIEW_STATES = "('pending', 'approved', 'rejected', 'held', 'sent_back', 'duplicate', 'merged')"
OLD_REVIEW_STATES = "('pending', 'approved', 'rejected', 'held', 'sent_back', 'duplicate')"

# (table, name, definition), added NOT VALID in step 1 and validated in step 2
CONSTRAINTS = (
    ("items", "items_merged_into_fkey", "FOREIGN KEY (merged_into) REFERENCES items(id) ON DELETE RESTRICT"),
    ("items", "items_not_merged_into_self", "CHECK (merged_into IS NULL OR merged_into <> id)"),
    ("items", "items_merged_has_target", "CHECK ((review_state = 'merged') = (merged_into IS NOT NULL))"),
    ("messages", "messages_origin_item_id_fkey",
     "FOREIGN KEY (origin_item_id) REFERENCES items(id) ON DELETE SET NULL"),
    ("media", "media_origin_item_id_fkey", "FOREIGN KEY (origin_item_id) REFERENCES items(id) ON DELETE SET NULL"),
)
# (name, CREATE INDEX CONCURRENTLY body), built in step 2
INDEXES = (
    ("items_merged_into_idx", "ON items (merged_into) WHERE merged_into IS NOT NULL"),
    ("ix_messages_origin_item", "ON messages (origin_item_id) WHERE origin_item_id IS NOT NULL"),
    ("ix_media_origin_item", "ON media (origin_item_id) WHERE origin_item_id IS NOT NULL"),
    ("items_list_at_idx", "ON items ((COALESCE(last_piece_at, received_at)) DESC)"),
)


def _scalar(sql: str, **params):
    return op.get_bind().execute(sa.text(sql), params).scalar()


def _has_constraint(table: str, name: str) -> bool:
    return bool(_scalar("SELECT 1 FROM pg_constraint WHERE conname = :n AND conrelid = CAST(:t AS regclass)",
                        n=name, t=table))


def _build_index(name: str, body: str) -> None:
    """CREATE INDEX CONCURRENTLY, once: an index a failed earlier build left invalid is dropped first."""
    valid = _scalar("SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                    "WHERE c.relname = :n", n=name)
    if valid is False:
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
    op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} {body}")


def upgrade() -> None:
    # step 1: catalogue changes only, one short transaction
    op.execute(LOCK_TIMEOUT)
    op.execute("ALTER TABLE items ADD COLUMN IF NOT EXISTS merged_into uuid")
    op.execute("ALTER TABLE items ADD COLUMN IF NOT EXISTS last_piece_at timestamptz")
    for table in ("messages", "media"):
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS origin_item_id uuid")
    for table, name, definition in CONSTRAINTS:
        if not _has_constraint(table, name):
            op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} {definition} NOT VALID")
    states = _scalar("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'items_review_state_check'")
    if not states or "merged" not in states:
        op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS items_review_state_check")
        op.execute(f"ALTER TABLE items ADD CONSTRAINT items_review_state_check CHECK (review_state IN "
                   f"{NEW_REVIEW_STATES}) NOT VALID")
    op.execute("ALTER TABLE items ALTER COLUMN slug TYPE varchar(160)")
    op.execute("ALTER TABLE stories ALTER COLUMN slug TYPE varchar(160)")

    # step 2: committed first; each statement on its own, none blocks the desk's reads and writes
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        for table, name, _ in (*CONSTRAINTS, ("items", "items_review_state_check", "")):
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")
        for name, body in INDEXES:
            _build_index(name, body)
        op.execute("RESET lock_timeout")


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    # No merge or un-merge may commit between the count and the drops: writes to items wait until the end
    op.execute("LOCK TABLE items IN SHARE ROW EXCLUSIVE MODE")
    merged = _scalar("SELECT count(*) FROM items WHERE review_state = 'merged' OR merged_into IS NOT NULL")
    if merged:
        raise RuntimeError(f"{merged} stories are merged into others: un-merge them in the desk first. Going below "
                           "0021 now would leave them without their messages and files (those stay on the target).")
    op.execute("ALTER TABLE stories ALTER COLUMN slug TYPE varchar(96)")
    op.execute("ALTER TABLE items ALTER COLUMN slug TYPE varchar(96)")
    for name, _ in INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
    for table in ("media", "messages"):
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS origin_item_id")  # its FK goes with it
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS items_merged_has_target")
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS items_review_state_check")
    op.execute(f"ALTER TABLE items ADD CONSTRAINT items_review_state_check CHECK (review_state IN {OLD_REVIEW_STATES})")
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS items_not_merged_into_self")
    op.execute("ALTER TABLE items DROP CONSTRAINT IF EXISTS items_merged_into_fkey")
    op.execute("ALTER TABLE items DROP COLUMN IF EXISTS merged_into")
    op.execute("ALTER TABLE items DROP COLUMN IF EXISTS last_piece_at")
