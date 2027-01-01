-- 26) Posts tab: a post leaves the app when it is marked "Posted", and every post still there
--     at 11:00 PM (India time) of its day is deleted too.
--     Only a short memory is kept (not shown in the app), so that
--       - the same subject is not written again (first 120 letters, 21 days),
--       - the same photo is not used again (photo id, 90 days),
--       - the morning run / "Write the day's posts" do not write a posted post again.
--     The stored photo files are removed by the edge function (list: social_photo_trash).
--     Only the Posts tab (social_drafts); FB Page / Instagram scheduling (posts) is not touched.
--     Run AFTER deploying the new edge function. Running it twice changes nothing.

create table if not exists public.social_memory (
  id         bigserial primary key,
  account_id text not null,
  for_date   date not null,
  slot       integer not null,
  line       text,                       -- first 120 letters of the post
  photo_refs text[] not null default '{}',
  how        text not null check (how in ('posted', 'not_posted')),
  posted_at  timestamptz,
  created_at timestamptz not null default now()
);
create index if not exists social_memory_day on public.social_memory (for_date, account_id);
alter table public.social_memory enable row level security;
revoke all on public.social_memory from anon, authenticated;
grant all on public.social_memory to service_role;
grant usage, select on sequence public.social_memory_id_seq to service_role;

-- photo files of deleted posts, removed from Storage by the edge function
create table if not exists public.social_photo_trash (
  path     text primary key,
  added_at timestamptz not null default now()
);
alter table public.social_photo_trash enable row level security;
revoke all on public.social_photo_trash from anon, authenticated;
grant all on public.social_photo_trash to service_role;

-- keeps the short memory of the given posts and deletes them; returns their stored photo files
create or replace function public.social_forget(p_ids uuid[])
returns text[]
language plpgsql
security definer
set search_path = public
as $$
declare
  files text[];
begin
  insert into social_memory (account_id, for_date, slot, line, photo_refs, how, posted_at)
  select d.account_id, d.for_date, d.slot,
         left(regexp_replace(coalesce(d.body, ''), '\s+', ' ', 'g'), 120),
         coalesce(array(select coalesce(nullif(p->>'ref', ''), p->>'page')
                          from jsonb_array_elements(coalesce(d.photos, '[]'::jsonb)) p
                         where coalesce(nullif(p->>'ref', ''), p->>'page', '') <> ''), '{}'),
         case when d.status = 'posted' then 'posted' else 'not_posted' end,
         d.posted_at
    from social_drafts d
   where d.id = any(p_ids) and d.status <> 'writing';

  select coalesce(array_agg(distinct p->>'path'), '{}') into files
    from social_drafts d, jsonb_array_elements(coalesce(d.photos, '[]'::jsonb)) p
   where d.id = any(p_ids) and d.status <> 'writing'
     and coalesce(p->>'path', '') <> '' and p->>'path' not like 'ext:%';

  insert into social_photo_trash (path) select unnest(files) on conflict do nothing;
  delete from social_drafts where id = any(p_ids) and status <> 'writing';
  return files;
end;
$$;

-- 11 PM: every post of today and before (a post being written right now waits for the next night).
-- With p_today = false only the days before today (used once below, for the old posts).
create or replace function public.social_clear_day(p_today boolean default true)
returns int
language plpgsql
security definer
set search_path = public
as $$
declare
  today date := (now() at time zone 'Asia/Kolkata')::date;
  ids   uuid[];
begin
  select coalesce(array_agg(id), '{}') into ids from social_drafts
   where status <> 'writing' and (for_date < today or (p_today and for_date = today));
  perform social_forget(ids);
  delete from social_memory where for_date < today - 100;  -- the memory is needed for 90 days
  return coalesce(array_length(ids, 1), 0);
end;
$$;

revoke all on function public.social_forget(uuid[]) from public, anon, authenticated;
revoke all on function public.social_clear_day(boolean) from public, anon, authenticated;
grant execute on function public.social_forget(uuid[]) to service_role;
grant execute on function public.social_clear_day(boolean) to service_role;

-- every night at 11:00 PM India time (17:30 UTC)
create extension if not exists pg_cron;
select cron.unschedule('mediora-posts-2300') where exists (select 1 from cron.job where jobname = 'mediora-posts-2300');
select cron.schedule('mediora-posts-2300', '30 17 * * *', $$ select public.social_clear_day(true); $$);

-- the posts already in the app, as asked: every post of the days before today, and today's posts
-- that are already marked "Posted" (today's not-posted posts stay until 11 PM)
select public.social_clear_day(false);
select public.social_forget(coalesce(array(select id from public.social_drafts where status = 'posted'), '{}'));

-- Check (the SQL Editor shows this last result): night job active = true, and what is left
select (select active from cron.job where jobname = 'mediora-posts-2300') as night_job_active,
       (select count(*) from public.social_drafts) as posts_left_in_app,
       (select count(*) from public.social_drafts
         where for_date < (now() at time zone 'Asia/Kolkata')::date or status = 'posted') as old_or_posted_left,
       (select count(*) from public.social_memory) as short_memories,
       (select count(*) from public.social_photo_trash) as photo_files_to_remove;
