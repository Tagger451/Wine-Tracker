-- Family wine & spirits list.
--
-- Who's in the family: the `family` table maps each allowed email to the
-- person's name. Only those emails can sign in (see hook_family_only), and
-- every table and the label photos are readable only by them.

-- ------------------------------------------------------------------ family

create table public.family (
  email    text primary key check (email = lower(trim(email)) and email like '%@%'),
  name     text not null unique check (length(trim(name)) between 1 and 40),
  added_at timestamptz not null default now()
);
comment on table public.family is
  'Who can sign in. Add a row (email in lower case, and the name the app shows) to let someone in.';

alter table public.family enable row level security;

-- The signed-in person's name, or null if their email isn't on the list.
-- security definer so it can read `family` whatever the caller may see.
create function public.my_name() returns text
language sql stable security definer set search_path = '' as $$
  select f.name from public.family f
  where f.email = lower(coalesce(auth.jwt() ->> 'email', ''))
$$;

create function public.is_family() returns boolean
language sql stable security definer set search_path = '' as $$
  select public.my_name() is not null
$$;

create policy "family sees the family" on public.family
  for select to authenticated using (public.is_family());

-- Runs before Supabase creates a new account: only emails on the list get one,
-- so a stranger can't even get a sign-in code sent. Turn it on in the dashboard:
-- Authentication > Hooks > Before User Created > Postgres > public.hook_family_only.
create function public.hook_family_only(event jsonb) returns jsonb
language plpgsql stable security definer set search_path = '' as $$
begin
  if exists (select 1 from public.family f
             where f.email = lower(coalesce(event -> 'user' ->> 'email', ''))) then
    return '{}'::jsonb;
  end if;
  return jsonb_build_object('error', jsonb_build_object(
    'message', 'This email isn''t on the family list.', 'http_code', 403));
end;
$$;
grant execute on function public.hook_family_only(jsonb) to supabase_auth_admin;
revoke execute on function public.hook_family_only(jsonb) from authenticated, anon, public;

-- ------------------------------------------------------------------ bottles

-- Wines and spirits share one table: for a spirit, `winery` is the distillery
-- and `type` is the spirit type (Bourbon, Gin...). Prices are text ("18.99")
-- so nothing ever rounds them.
create table public.bottles (
  id               text primary key default gen_random_uuid()::text
                   check (id ~ '^[A-Za-z0-9_-]{1,64}$'),
  category         text not null default 'wine' check (category in ('wine', 'spirit')),
  name             text not null default '' check (length(name) <= 200),
  winery           text not null default '' check (length(winery) <= 200),
  year             text not null default '' check (length(year) <= 20),
  type             text not null default '' check (length(type) <= 200),
  grape            text not null default '' check (length(grape) <= 200),
  age              text not null default '' check (length(age) <= 40),
  abv              text not null default '' check (abv ~ '^(\d{1,2}(\.\d)?|100)?$'),
  price            text not null default '' check (price ~ '^(\d{1,5}\.\d{2})?$'),
  price_source     text not null default '' check (length(price_source) <= 80),
  price_url        text not null default ''
                   check (price_url = '' or (price_url ~ '^https?://' and length(price_url) <= 500)),
  price_checked_at timestamptz,
  photo            text not null default '' check (length(photo) <= 200), -- path in the labels bucket
  added_by         text not null default coalesce(public.my_name(), ''),
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now()
);

create table public.ratings (
  bottle_id  text not null references public.bottles(id) on delete cascade,
  person     text not null default public.my_name(),
  -- 1-4 Not for me, 5-7 It's fine, 8-10 Loved it; 0 = only a note
  score      smallint not null default 0 check (score between 0 and 10),
  note       text not null default '' check (length(note) <= 500),
  updated_at timestamptz not null default now(),
  primary key (bottle_id, person)
);
create index ratings_person on public.ratings(person);

create function public.touch_updated_at() returns trigger
language plpgsql set search_path = '' as $$
begin
  new.updated_at := now();
  return new;
end;
$$;
create trigger bottles_touch before update on public.bottles
  for each row execute function public.touch_updated_at();
create trigger ratings_touch before update on public.ratings
  for each row execute function public.touch_updated_at();

alter table public.bottles enable row level security;
alter table public.ratings enable row level security;

-- Anyone in the family can add, change or remove a bottle.
create policy "family reads bottles" on public.bottles
  for select to authenticated using (public.is_family());
create policy "family adds bottles" on public.bottles
  for insert to authenticated with check (public.is_family());
create policy "family edits bottles" on public.bottles
  for update to authenticated using (public.is_family()) with check (public.is_family());
create policy "family removes bottles" on public.bottles
  for delete to authenticated using (public.is_family());

-- Everyone sees every rating; each person can only change their own.
create policy "family reads ratings" on public.ratings
  for select to authenticated using (public.is_family());
create policy "rate as yourself" on public.ratings
  for insert to authenticated with check (person = public.my_name());
create policy "change your own rating" on public.ratings
  for update to authenticated using (person = public.my_name()) with check (person = public.my_name());
create policy "remove your own rating" on public.ratings
  for delete to authenticated using (person = public.my_name());

revoke all on public.family, public.bottles, public.ratings from anon;
grant select on public.family to authenticated;
grant select, insert, update, delete on public.bottles, public.ratings to authenticated;

-- ------------------------------------------------------------------ label photos

insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('labels', 'labels', false, 5242880, array['image/jpeg', 'image/png', 'image/webp'])
on conflict (id) do nothing;

create policy "family reads labels" on storage.objects
  for select to authenticated using (bucket_id = 'labels' and public.is_family());
create policy "family adds labels" on storage.objects
  for insert to authenticated with check (bucket_id = 'labels' and public.is_family());
create policy "family replaces labels" on storage.objects
  for update to authenticated using (bucket_id = 'labels' and public.is_family())
  with check (bucket_id = 'labels' and public.is_family());
create policy "family removes labels" on storage.objects
  for delete to authenticated using (bucket_id = 'labels' and public.is_family());

-- ------------------------------------------------------------------ keep-alive

-- Free Supabase projects pause after a quiet week. A scheduled GitHub job calls
-- keep_alive() so there's always some database activity. It stores one
-- timestamp and can't read anything.
create table public.heartbeat (
  id        smallint primary key default 1 check (id = 1),
  last_ping timestamptz not null default now()
);
alter table public.heartbeat enable row level security;
revoke all on public.heartbeat from anon, authenticated;

create function public.keep_alive() returns timestamptz
language sql volatile security definer set search_path = '' as $$
  insert into public.heartbeat (id, last_ping) values (1, now())
  on conflict (id) do update set last_ping = excluded.last_ping
  returning last_ping
$$;
revoke execute on function public.keep_alive() from public;
grant execute on function public.keep_alive() to anon, authenticated;
