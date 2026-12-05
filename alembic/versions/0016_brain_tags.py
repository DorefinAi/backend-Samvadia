"""brain tags: per-story tag fields, events, AI runs, decision labels, and the empty layer-2 / registry tables

Phase 1 brain (Samvadia_Brain_Phase1_Prompt.md), stage A1 and section 6. Storage only: nothing here changes how a story
moves through the desk.

  items      beat, event_id, entities (up to 3), urgency, sensitivity, sub_location, district_confidence, and
             tag_sources {"beat": "ai" | "rule" | "human", ...}: who set each tag
  story_events  one real-world storyline (an election, a strike) that stories are grouped under
  ai_runs    every brain call, failed ones too: the exact prompt, the raw and parsed answer, errors, latency
  decisions  final_tags (the tags as the desk left them), ai_run_id, tags_shown (were the AI's tags on screen),
             tags_complete (every tag shown and confirmed or edited): the training label
  duplicate_matches  found_by (reporter | stage_b), kind (duplicate | update | companion | possible) and the desk's
                     outcome (confirmed | dismissed)
  producer_memory, model_registry  empty until layer 2 and the first fine-tune

Additive only, and safe to run again after a partial run (every constraint is dropped if present before it is
added). Downgrade drops what this adds. ("events" is the desk's live-update stream, hence story_events.)

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-03
"""

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    CREATE TABLE IF NOT EXISTS story_events (
        id uuid PRIMARY KEY,
        org_id uuid NOT NULL,
        name text NOT NULL,
        parent_event_id uuid REFERENCES story_events (id) ON DELETE SET NULL,
        beat text,
        district_code text REFERENCES locations (code),
        first_seen timestamptz NOT NULL DEFAULT now(),
        last_seen timestamptz NOT NULL DEFAULT now(),
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_story_events_candidates ON story_events (org_id, district_code, last_seen)",
    "ALTER TABLE items ADD COLUMN IF NOT EXISTS beat text",
    "ALTER TABLE items ADD COLUMN IF NOT EXISTS event_id uuid REFERENCES story_events (id) ON DELETE SET NULL",
    "ALTER TABLE items ADD COLUMN IF NOT EXISTS entities text[] NOT NULL DEFAULT '{}'",
    "ALTER TABLE items ADD COLUMN IF NOT EXISTS urgency text",
    "ALTER TABLE items ADD COLUMN IF NOT EXISTS sensitivity text",
    "ALTER TABLE items ADD COLUMN IF NOT EXISTS sub_location text",
    "ALTER TABLE items ADD COLUMN IF NOT EXISTS district_confidence text",
    "ALTER TABLE items ADD COLUMN IF NOT EXISTS tag_sources jsonb NOT NULL DEFAULT '{}'::jsonb",
    "ALTER TABLE items DROP CONSTRAINT IF EXISTS items_entities_max3",
    "ALTER TABLE items ADD CONSTRAINT items_entities_max3 CHECK (cardinality(entities) <= 3)",
    "CREATE INDEX IF NOT EXISTS ix_items_event ON items (event_id) WHERE event_id IS NOT NULL",
    """
    CREATE TABLE IF NOT EXISTS ai_runs (
        id uuid PRIMARY KEY,
        org_id uuid NOT NULL,
        item_id uuid NOT NULL REFERENCES items (id) ON DELETE CASCADE,
        desk text NOT NULL DEFAULT 'assignment',
        prompt_version text NOT NULL,
        model_version text,
        adapter_version text,
        prompt_messages jsonb NOT NULL,
        raw_output text,
        parsed_output jsonb,
        errors jsonb NOT NULL DEFAULT '[]'::jsonb,
        latency_ms integer,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_ai_runs_item ON ai_runs (item_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_ai_runs_version ON ai_runs (prompt_version, created_at)",
    "ALTER TABLE decisions ADD COLUMN IF NOT EXISTS final_tags jsonb",
    "ALTER TABLE decisions ADD COLUMN IF NOT EXISTS ai_run_id uuid REFERENCES ai_runs (id) ON DELETE SET NULL",
    "ALTER TABLE decisions ADD COLUMN IF NOT EXISTS tags_shown boolean NOT NULL DEFAULT false",
    "ALTER TABLE decisions ADD COLUMN IF NOT EXISTS tags_complete boolean NOT NULL DEFAULT false",
    # Both duplicate rules write here: found_by says which (the 2 Dec same-reporter rule, or stage B); each replaces
    # only its own rows, and the desk is shown one suggestion per pair (the stronger kind)
    "ALTER TABLE duplicate_matches ADD COLUMN IF NOT EXISTS found_by text NOT NULL DEFAULT 'reporter'",
    "ALTER TABLE duplicate_matches DROP CONSTRAINT IF EXISTS duplicate_matches_pkey",
    "ALTER TABLE duplicate_matches ADD PRIMARY KEY (item_id, other_id, found_by)",
    "ALTER TABLE duplicate_matches DROP CONSTRAINT IF EXISTS duplicate_matches_found_by_check",
    """ALTER TABLE duplicate_matches ADD CONSTRAINT duplicate_matches_found_by_check
       CHECK (found_by IN ('reporter', 'stage_b'))""",
    "ALTER TABLE duplicate_matches ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'possible'",
    "ALTER TABLE duplicate_matches ADD COLUMN IF NOT EXISTS outcome text",
    "ALTER TABLE duplicate_matches ADD COLUMN IF NOT EXISTS outcome_by uuid REFERENCES users (id)",
    "ALTER TABLE duplicate_matches ADD COLUMN IF NOT EXISTS outcome_at timestamptz",
    "ALTER TABLE duplicate_matches DROP CONSTRAINT IF EXISTS duplicate_matches_kind_check",
    """ALTER TABLE duplicate_matches ADD CONSTRAINT duplicate_matches_kind_check
       CHECK (kind IN ('duplicate', 'update', 'companion', 'possible'))""",
    "ALTER TABLE duplicate_matches DROP CONSTRAINT IF EXISTS duplicate_matches_outcome_check",
    """ALTER TABLE duplicate_matches ADD CONSTRAINT duplicate_matches_outcome_check
       CHECK (outcome IS NULL OR outcome IN ('confirmed', 'dismissed'))""",
    """
    CREATE TABLE IF NOT EXISTS producer_memory (
        producer_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        org_id uuid NOT NULL,
        learned_rules jsonb NOT NULL DEFAULT '[]'::jsonb,
        decisions_count integer NOT NULL DEFAULT 0,
        updated_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (org_id, producer_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS model_registry (
        version text PRIMARY KEY,
        org_id uuid NOT NULL,
        desk text NOT NULL DEFAULT 'assignment',
        prompt_version text NOT NULL,
        adapter_path text,
        trained_at timestamptz,
        train_rows integer,
        metrics jsonb NOT NULL DEFAULT '{}'::jsonb,
        status text NOT NULL DEFAULT 'CANDIDATE' CHECK (status IN ('CANDIDATE', 'CHAMPION', 'RETIRED')),
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
]

DOWNGRADE = [
    "DROP TABLE IF EXISTS model_registry",
    "DROP TABLE IF EXISTS producer_memory",
    "ALTER TABLE duplicate_matches DROP CONSTRAINT IF EXISTS duplicate_matches_outcome_check",
    "ALTER TABLE duplicate_matches DROP CONSTRAINT IF EXISTS duplicate_matches_kind_check",
    "ALTER TABLE duplicate_matches DROP COLUMN IF EXISTS outcome_at",
    "ALTER TABLE duplicate_matches DROP COLUMN IF EXISTS outcome_by",
    "ALTER TABLE duplicate_matches DROP COLUMN IF EXISTS outcome",
    "ALTER TABLE duplicate_matches DROP COLUMN IF EXISTS kind",
    "DELETE FROM duplicate_matches WHERE found_by <> 'reporter'",
    "ALTER TABLE duplicate_matches DROP CONSTRAINT IF EXISTS duplicate_matches_found_by_check",
    "ALTER TABLE duplicate_matches DROP CONSTRAINT IF EXISTS duplicate_matches_pkey",
    "ALTER TABLE duplicate_matches ADD PRIMARY KEY (item_id, other_id)",
    "ALTER TABLE duplicate_matches DROP COLUMN IF EXISTS found_by",
    "ALTER TABLE decisions DROP COLUMN IF EXISTS tags_complete",
    "ALTER TABLE decisions DROP COLUMN IF EXISTS tags_shown",
    "ALTER TABLE decisions DROP COLUMN IF EXISTS ai_run_id",
    "ALTER TABLE decisions DROP COLUMN IF EXISTS final_tags",
    "DROP TABLE IF EXISTS ai_runs",
    "DROP INDEX IF EXISTS ix_items_event",
    "ALTER TABLE items DROP CONSTRAINT IF EXISTS items_entities_max3",
    "ALTER TABLE items DROP COLUMN IF EXISTS tag_sources",
    "ALTER TABLE items DROP COLUMN IF EXISTS district_confidence",
    "ALTER TABLE items DROP COLUMN IF EXISTS sub_location",
    "ALTER TABLE items DROP COLUMN IF EXISTS sensitivity",
    "ALTER TABLE items DROP COLUMN IF EXISTS urgency",
    "ALTER TABLE items DROP COLUMN IF EXISTS entities",
    "ALTER TABLE items DROP COLUMN IF EXISTS event_id",
    "ALTER TABLE items DROP COLUMN IF EXISTS beat",
    "DROP TABLE IF EXISTS story_events",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
