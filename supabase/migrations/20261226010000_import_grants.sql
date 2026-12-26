-- Newer Supabase projects don't give the secret key (service_role) any rights on
-- new tables. scripts/import_to_supabase.py uses it to copy the old home-server
-- list, so allow what that needs: read the names, and read and add bottles and ratings.
grant select on public.family to service_role;
grant select, insert on public.bottles, public.ratings to service_role;
