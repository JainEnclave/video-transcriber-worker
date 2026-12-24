-- 15: personal tools: keep forever + folders, brand kit, YouTube watch, posts, own photos, tools jobs
-- Run this BEFORE deploying the new edge function.

-- keep forever (admin) and folders
alter table public.transcripts add column if not exists keep boolean not null default false;
alter table public.transcripts add column if not exists folder text;
alter table public.videos add column if not exists keep boolean not null default false;
alter table public.videos add column if not exists folder text;
alter table public.downloads add column if not exists keep boolean not null default false;
alter table public.downloads add column if not exists folder text;

-- Tools (compress for WhatsApp, remove photo background, video editor, reel from own photos)
-- make their file in the Downloads list
alter table public.downloads add column if not exists tool jsonb;
alter table public.downloads drop constraint if exists downloads_kind_check;
alter table public.downloads add constraint downloads_kind_check check (kind in ('video', 'audio', 'image'));

-- YouTube channel watch (admin): new videos get a transcript + summary by themselves
create table if not exists public.watches (
  id            uuid primary key default gen_random_uuid(),
  channel_id    text not null unique,
  title         text,
  channel_url   text,
  last_video_id text,
  last_checked  timestamptz,
  active        boolean not null default true,
  created_at    timestamptz not null default now()
);
alter table public.watches enable row level security;
revoke all on public.watches from anon, authenticated;
grant all on public.watches to service_role;
alter table public.transcripts add column if not exists watch_id uuid references public.watches(id) on delete set null;
alter table public.transcripts add column if not exists summary jsonb;

-- Posts to your Facebook Page / Instagram (admin), now or at a set time
create table if not exists public.posts (
  id           uuid primary key default gen_random_uuid(),
  media_table  text not null check (media_table in ('videos', 'downloads')),
  media_id     uuid not null,
  targets      text[] not null,
  caption      text,
  scheduled_at timestamptz not null default now(),
  status       text not null default 'pending' check (status in ('pending', 'posting', 'done', 'error')),
  error        text,
  results      jsonb,
  created_at   timestamptz not null default now(),
  updated_at   timestamptz not null default now()
);
create index if not exists posts_due_idx on public.posts (status, scheduled_at);
alter table public.posts enable row level security;
revoke all on public.posts from anon, authenticated;
grant all on public.posts to service_role;

-- Google Drive backup of kept items: each item is uploaded once
alter table public.transcripts add column if not exists backed_up_at timestamptz;
alter table public.videos      add column if not exists backed_up_at timestamptz;
alter table public.downloads   add column if not exists backed_up_at timestamptz;

-- Check (every value should be true)
select
  exists (select 1 from information_schema.columns where table_name = 'transcripts' and column_name = 'keep')  as keep_ready,
  exists (select 1 from information_schema.columns where table_name = 'downloads'   and column_name = 'tool')  as tools_ready,
  exists (select 1 from information_schema.columns where table_name = 'transcripts' and column_name = 'summary') as summary_ready,
  exists (select 1 from information_schema.columns where table_name = 'downloads'   and column_name = 'backed_up_at') as backup_ready,
  to_regclass('public.watches') is not null as watch_ready,
  to_regclass('public.posts')   is not null as posts_ready;
