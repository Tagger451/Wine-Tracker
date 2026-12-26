-- An email pasted into the family table can bring along a line break or other
-- invisible character. It looks right in the dashboard but never matches the
-- address someone signs in with. Clean each row as it's saved.
create function public.clean_family_row() returns trigger
language plpgsql set search_path = '' as $$
begin
  new.email := lower(regexp_replace(new.email, '[\s\u00a0\u200b\u200c\u200d\ufeff]+', '', 'g'));
  new.name := regexp_replace(new.name, '^[\s\u00a0\u200b\u200c\u200d\ufeff]+|[\s\u00a0\u200b\u200c\u200d\ufeff]+$', '', 'g');
  return new;
end;
$$;
revoke execute on function public.clean_family_row() from public, anon, authenticated;

create trigger clean_family_row before insert or update on public.family
  for each row execute function public.clean_family_row();

-- Clean the rows that are already there.
update public.family set email = email;
