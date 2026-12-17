-- Reporter photo/video/audio uploads kept in R2 until the office has them on the newsroom drive (owner, 16 Dec 2026).
-- state: uploading (parts arriving) -> ready (whole file in R2) -> claimed (the office is fetching it: the reporter can no
--        longer remove it) -> done (the office saved it; the R2 object is deleted).
--        cancelled (the reporter removed it), aborted (never finished in 24 h, or its size came out wrong), expired (not
--        collected in 7 days) and rejected (the office can never take it) end it too; each deletes the R2 object.
create table if not exists uploads (
  id text primary key,
  submission_id text not null,
  user_id text not null,
  r2_key text not null,
  r2_upload_id text not null,
  filename text not null,
  content_type text not null,
  size integer not null,
  part_size integer not null,
  state text not null,
  created_at integer not null,
  completed_at integer,
  done_at integer
);
create index if not exists uploads_state on uploads (state, completed_at);
create index if not exists uploads_submission on uploads (submission_id);
create index if not exists uploads_created on uploads (created_at);

-- One row per part R2 has accepted, so an upload can carry on after a dropped connection or a closed browser.
create table if not exists parts (
  upload_id text not null,
  n integer not null,
  etag text not null,
  size integer not null,
  primary key (upload_id, n)
);
