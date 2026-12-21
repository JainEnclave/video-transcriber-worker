-- Phone notifications, step-wise progress and the admin usage meter
-- Run once in Supabase Dashboard > SQL Editor (after 05_downloads.sql). Safe to run again.

-- 1) Devices that asked for notifications (user_id empty = admin)
create table if not exists public.push_subs (
  id         bigserial primary key,
  user_id    uuid references public.app_users(id) on delete cascade,
  endpoint   text not null unique,
  p256dh     text not null,
  auth       text not null,
  created_at timestamptz not null default now()
);
create index if not exists push_subs_user_idx on public.push_subs (user_id);
alter table public.push_subs enable row level security;
revoke all on public.push_subs from anon, authenticated;
grant all on public.push_subs to service_role;
grant usage, select on all sequences in schema public to service_role;

-- 2) Progress in percent (for the progress bar)
alter table public.videos    add column if not exists progress_pct int;
alter table public.downloads add column if not exists progress_pct int;

-- 3) Usage meter for the admin: database size and file storage per bucket
create or replace function public.admin_usage()
returns jsonb language sql stable security definer set search_path = public, storage as $$
  select jsonb_build_object(
    'db_bytes', pg_database_size(current_database()),
    'buckets', coalesce((
      select jsonb_object_agg(bucket_id, jsonb_build_object('bytes', bytes, 'files', files))
      from (
        select bucket_id,
               sum(coalesce((metadata->>'size')::bigint, 0)) as bytes,
               count(*) as files
        from storage.objects
        group by bucket_id
      ) b
    ), '{}'::jsonb)
  )
$$;
revoke all on function public.admin_usage() from public, anon, authenticated;
grant execute on function public.admin_usage() to service_role;

-- Check
select (select count(*) from information_schema.tables
        where table_schema = 'public' and table_name = 'push_subs') = 1 as push_table,
       (select count(*) from information_schema.columns
        where table_name = 'videos' and column_name = 'progress_pct') = 1 as videos_progress,
       public.admin_usage() -> 'db_bytes' as db_bytes;
