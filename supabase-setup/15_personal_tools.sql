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
