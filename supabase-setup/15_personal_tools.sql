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
