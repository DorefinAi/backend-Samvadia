-- The office's access to the reporter portal's tables (Samvadia, 16 Dec 2026). Run once in the Supabase SQL editor of
-- the portal project. Safe to run again.
-- The office connects with the project's secret (service_role) key. Newer Supabase projects no longer grant tables
-- to service_role by themselves, so without this every office call answers "permission denied" (403).
-- What the office does (app/services/portal_cloud.py): reads and updates submissions; adds, reads and updates
-- portal_locations (portal-locations) and portal_reporters (portal-login). It never deletes.
grant usage on schema public to service_role;
grant select, insert, update on public.submissions, public.portal_reporters, public.portal_locations to service_role;
