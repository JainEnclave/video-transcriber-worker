-- Downloader: audio / video from a link (YouTube, Facebook, Instagram, ...)
-- Run once in Supabase Dashboard > SQL Editor (after 04_users_quota.sql). Safe to run again.

-- 1) Download jobs
create table if not exists public.downloads (
  id           uuid primary key default gen_random_uuid(),
  user_id      uuid references public.app_users(id),        -- empty = admin
  url          text not null,
  platform     text not null default 'other',
  kind         text not null check (kind in ('video', 'audio')),
  status       text not null default 'pending'
               check (status in ('pending', 'processing', 'done', 'error', 'expired')),
  progress     text,
  error        text,
  title        text,
  storage      text check (storage in ('supabase', 'github')),
  file_path    text,
  size_bytes   bigint,
  duration_sec numeric,
  created_at   timestamptz not null default now(),
  updated_at   timestamptz not null default now()
);
create index if not exists downloads_user_idx on public.downloads (user_id, created_at desc);

alter table public.downloads enable row level security;
revoke all on public.downloads from anon, authenticated;
grant all on public.downloads to service_role;

-- 2) Private storage bucket for downloaded files (50 MB per file)
insert into storage.buckets (id, name, public, file_size_limit)
values ('downloads', 'downloads', false, 52428800)
on conflict (id) do update set public = false, file_size_limit = 52428800;

-- 3) Quota and credits now also count 'download'
alter table public.usage   drop constraint if exists usage_kind_check;
alter table public.usage   add  constraint usage_kind_check   check (kind in ('transcript', 'video', 'download'));
alter table public.credits drop constraint if exists credits_kind_check;
alter table public.credits add  constraint credits_kind_check check (kind in ('transcript', 'video', 'download'));

drop function if exists public.quota_summary(uuid, int, int);
create or replace function public.quota_summary(p_user uuid, p_free_t int, p_free_v int, p_free_d int)
returns jsonb language sql stable security definer set search_path = public as $$
  with today as (
    select kind, count(*) as n from usage
    where user_id = p_user and source = 'free' and not refunded and created_at >= ist_today_start()
    group by kind
  ), cr as (
    select c.kind, sum(greatest(c.amount - coalesce(u.n, 0), 0)) as left_n
    from credits c
    left join (select credit_id, count(*) n from usage where not refunded group by credit_id) u
      on u.credit_id = c.id
    where c.user_id = p_user and c.valid_till >= (now() at time zone 'Asia/Kolkata')::date
    group by c.kind
  )
  select jsonb_build_object(
    'transcript', jsonb_build_object(
      'free_used',  coalesce((select n from today where kind = 'transcript'), 0),
      'free_limit', p_free_t,
      'credits_left', coalesce((select left_n from cr where kind = 'transcript'), 0)),
    'video', jsonb_build_object(
      'free_used',  coalesce((select n from today where kind = 'video'), 0),
      'free_limit', p_free_v,
      'credits_left', coalesce((select left_n from cr where kind = 'video'), 0)),
    'download', jsonb_build_object(
      'free_used',  coalesce((select n from today where kind = 'download'), 0),
      'free_limit', p_free_d,
      'credits_left', coalesce((select left_n from cr where kind = 'download'), 0))
  )
$$;
revoke all on function public.quota_summary(uuid, int, int, int) from public, anon, authenticated;
grant execute on function public.quota_summary(uuid, int, int, int) to service_role;

-- 4) A failed download gives its unit back
drop trigger if exists downloads_refund on public.downloads;
create trigger downloads_refund after update of status on public.downloads
  for each row execute function public.refund_on_error();

-- 5) Admin's transcripts: auto-delete after 3 days, only for transcripts made from now on
insert into public.app_state (key, value)
values ('admin_transcript_expiry_from', now()::text)
on conflict (key) do nothing;

-- Check
select (select count(*) from information_schema.tables
        where table_schema = 'public' and table_name = 'downloads') = 1 as downloads_table,
       (select public from storage.buckets where id = 'downloads') as downloads_bucket_public,
       (select value from public.app_state where key = 'admin_transcript_expiry_from') as admin_expiry_from;
