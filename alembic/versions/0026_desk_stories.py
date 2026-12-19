"""Desk stories: the "+ New story" form and its file uploads (owner, 19 Dec 2026)

Stories from a WhatsApp group the API cannot read are typed in by the desk, with files from the PC and/or a footage
folder already on the newsroom drive (app/api/desk.py POST /desk/items, app/services/desk_uploads.py).

desk_uploads (new table): one row per file the desk sends to a story in parts (the Cloudflare tunnel takes at most
100 MB per request). The parts wait on disk under LOCAL_STORAGE_DIR/desk-uploads/<id>/ until Complete joins them into a
media row (state uploading -> joining -> done, or cancelled). storage_key: where a join is writing, so the clean-up can
delete a half-stored file.

'desk' joins the allowed source of items and messages (items_source_check, messages_source_check). media.source has no
check. items_desk_client_key: unique (conversation_key) WHERE source = 'desk', so one "+ New story" form (its client_id,
conversation_key desk:<client_id>) makes one story even when it is sent twice at once.

Locks, in steps, as 0021 (review, 19 Dec 2026):
1. One short transaction (lock_timeout 5s): desk_uploads and its indexes. Only the foreign keys touch live tables (a
   brief SHARE ROW EXCLUSIVE on items, media and users).
2. Committed, then each statement on its own (autocommit, session lock_timeout 5s, reset in every case):
   - the items check swapped: DROP and ADD ... NOT VALID in one ALTER TABLE, so one short transaction of its own (a
     catalogue change under the exclusive lock, no scan); then the messages check the same way, separately
   - VALIDATE of each (a scan under a lock that lets reads and writes go on)
   - CREATE UNIQUE INDEX CONCURRENTLY items_desk_client_key (writes go on; an index a failed build left invalid is
     dropped first)
Run it in a quiet window anyway: a swap waits for open transactions on its table, and times out (run it again) when
one is long. Safe to run again: every step checks what is already there.

Downgrade: refused (raises, nothing changed) while any item or message has source 'desk', or a desk upload is still
uploading or joining. Then drops desk_uploads and the index, and puts the old checks back NOT VALID, then validated,
in the same steps as the upgrade.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-19
"""
import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
NEW_SOURCES = "('portal', 'outlook', 'whatsapp', 'desk')"
OLD_SOURCES = "('portal', 'outlook', 'whatsapp')"
CHECKS = (("items", "items_source_check"), ("messages", "messages_source_check"))


def _scalar(sql: str, **params):
    return op.get_bind().execute(sa.text(sql), params).scalar()


def _definition(name: str) -> str | None:
    return _scalar("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n", n=name)


def _swap_checks(sources: str, wanted: bool) -> None:
    """Each table's source check swapped in one ALTER TABLE (its own short transaction in autocommit), NOT VALID, then
    validated. wanted: whether 'desk' must be in the check (upgrade) or not (downgrade)."""
    op.execute("SET lock_timeout = '5s'")
    try:
        for table, name in CHECKS:
            definition = _definition(name)
            if not definition or ("'desk'" in definition) != wanted:
                op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}, "
                           f"ADD CONSTRAINT {name} CHECK (source IN {sources}) NOT VALID")
        for table, name in CHECKS:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")
    finally:
        op.execute("RESET lock_timeout")


def upgrade() -> None:
    # step 1: the new table, one short transaction
    op.execute(LOCK_TIMEOUT)
    op.execute("""
        CREATE TABLE IF NOT EXISTS desk_uploads (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            item_id uuid NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            created_by uuid REFERENCES users(id),
            filename text NOT NULL,
            content_type text,
            size_bytes bigint NOT NULL CONSTRAINT desk_uploads_size_bytes_check CHECK (size_bytes > 0),
            part_size integer NOT NULL CONSTRAINT desk_uploads_part_size_check CHECK (part_size > 0),
            parts integer NOT NULL CONSTRAINT desk_uploads_parts_check CHECK (parts > 0),
            parts_done integer[] NOT NULL DEFAULT '{}',
            state varchar(16) NOT NULL DEFAULT 'uploading'
                CONSTRAINT desk_uploads_state_check CHECK (state IN ('uploading', 'joining', 'done', 'cancelled')),
            media_id uuid REFERENCES media(id) ON DELETE SET NULL,
            storage_key text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_desk_uploads_item ON desk_uploads (item_id)")
    # the limits and the stale-upload clean-up (app/services/desk_uploads.py): only open rows
    op.execute("CREATE INDEX IF NOT EXISTS ix_desk_uploads_open ON desk_uploads (updated_at) "
               "WHERE state IN ('uploading', 'joining')")

    # step 2: committed first; each statement on its own
    with op.get_context().autocommit_block():
        _swap_checks(NEW_SOURCES, wanted=True)
        op.execute("SET lock_timeout = '5s'")
        try:
            valid = _scalar("SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                            "WHERE c.relname = 'items_desk_client_key'")
            if valid is False:  # left invalid by a failed earlier build
                op.execute("DROP INDEX CONCURRENTLY IF EXISTS items_desk_client_key")
            op.execute("CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS items_desk_client_key "
                       "ON items (conversation_key) WHERE source = 'desk'")
        finally:
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    used = _scalar("SELECT (SELECT count(*) FROM items WHERE source = 'desk') "
                   "+ (SELECT count(*) FROM messages WHERE source = 'desk')")
    if used:
        raise RuntimeError(f"{used} stories or messages were typed in by the desk (source 'desk'): going below 0026 "
                           "would break the source check. Delete or move them first.")
    if _scalar("SELECT to_regclass('desk_uploads') IS NOT NULL"):
        sending = _scalar("SELECT count(*) FROM desk_uploads WHERE state IN ('uploading', 'joining')")
        if sending:
            raise RuntimeError(f"{sending} desk file upload(s) are still being sent or joined: let them finish or "
                               "cancel them first.")
    op.execute("DROP TABLE IF EXISTS desk_uploads")
    op.execute("DROP INDEX IF EXISTS items_desk_client_key")
    with op.get_context().autocommit_block():
        _swap_checks(OLD_SOURCES, wanted=False)
