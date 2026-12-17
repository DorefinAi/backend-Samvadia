-- Reporter portal, cloud side (Supabase, Mumbai). Text only: no video, no photos, no desk data.
-- Run once in the Supabase SQL editor of each project (samvadia-portal and samvadia-portal-test). Safe to run again.
-- The contract is in portal_cloud/README.md.

-- One row per reporter who may use the portal: the Supabase login (auth.users) linked to the reporter in the
-- office reporter list. Written by the office only (python -m app.cli portal-login).
create table if not exists public.portal_reporters (
  user_id            uuid primary key references auth.users (id) on delete cascade,
  office_reporter_id uuid not null unique,
  username           text not null unique check (username ~ '^[A-Z0-9_]{2,40}$'),
  name               text not null,
  name_hi            text,
  district           text,
  ftp_folder         text,          -- the district's FTP folder, shown with the slug
  active             boolean not null default true,
  created_at         timestamptz not null default now()
);

-- One row per story a reporter sends. The reporter writes the text columns once (insert only); the office fills the
-- rest when it pulls the story (pulled_at, office_item_id) and whenever the desk acts on it (status ...).
create table if not exists public.submissions (
  id             uuid primary key default gen_random_uuid(),
  user_id        uuid not null default auth.uid() references public.portal_reporters (user_id),
  client_id      uuid not null,                      -- made on the phone: a second tap of Send stores nothing new
  headline       text not null check (char_length(btrim(headline)) between 1 and 160),
  body           text not null check (char_length(btrim(body)) between 1 and 20000),
  slug_subject   text check (char_length(slug_subject) <= 80),   -- English keywords for the slug, optional
  story_type     text check (char_length(story_type) <= 16),
  notes          text check (char_length(notes) <= 2000),
  urgent         boolean not null default false,
  created_at     timestamptz not null default now(),
  -- the office's columns
  pulled_at      timestamptz,
  office_item_id uuid,
  status         text not null default 'sent'
                 check (status in ('sent', 'received', 'with_desk', 'approved', 'rejected', 'sent_back', 'held',
                                   'refused')),
  status_note    text,
  slug           text,
  ftp_folder     text,
  status_at      timestamptz,
  unique (user_id, client_id)
);
create index if not exists submissions_to_pull on public.submissions (created_at) where pulled_at is null;
create index if not exists submissions_mine on public.submissions (user_id, created_at desc);

-- The reporter's district picker. The office syncs active locations with portal-locations.
create table if not exists public.portal_locations (
  code       text primary key check (code ~ '^[A-Z]{2,5}$'),
  name       text not null check (char_length(btrim(name)) between 1 and 60),
  name_hi    text check (char_length(name_hi) <= 60),
  ftp_folder text check (char_length(ftp_folder) <= 120),
  sort       integer not null default 0,
  active     boolean not null default true,
  created_at timestamptz not null default now()
);
create index if not exists portal_locations_active_sort on public.portal_locations (sort, name) where active;

alter table public.portal_reporters enable row level security;
alter table public.submissions enable row level security;
alter table public.portal_locations enable row level security;

-- A reporter sees their own profile and their own stories, nothing else. The office uses the service-role key,
-- which bypasses these rules.
drop policy if exists "own profile" on public.portal_reporters;
create policy "own profile" on public.portal_reporters for select to authenticated using (user_id = auth.uid());

drop policy if exists "own stories" on public.submissions;
create policy "own stories" on public.submissions for select to authenticated using (user_id = auth.uid());

drop policy if exists "send a story" on public.submissions;
create policy "send a story" on public.submissions for insert to authenticated
  with check (user_id = auth.uid()
              and exists (select 1 from public.portal_reporters p where p.user_id = auth.uid() and p.active));

-- Column rights: a reporter may only write the text columns, once. No update, no delete; the office's columns
-- (status, slug, pulled_at ...) can only be set by the office.
revoke all on public.portal_reporters from anon, authenticated;
revoke all on public.submissions from anon, authenticated;
grant select on public.portal_reporters to authenticated;
grant select on public.submissions to authenticated;
grant insert (client_id, headline, body, slug_subject, story_type, notes, urgent) on public.submissions to authenticated;

drop policy if exists "active locations" on public.portal_locations;
create policy "active locations" on public.portal_locations for select to authenticated using (active);
revoke all on public.portal_locations from anon, authenticated;
grant select on public.portal_locations to authenticated;

-- The office (service-role key). Newer Supabase projects grant nothing to service_role by themselves (grant_office.sql).
grant usage on schema public to service_role;
grant select, insert, update on public.submissions, public.portal_reporters, public.portal_locations to service_role;
