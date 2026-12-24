-- 15: personal tools: keep forever + folders, brand kit, YouTube watch, posts, own photos, tools jobs
-- Run this BEFORE deploying the new edge function.

-- keep forever (admin) and folders
alter table public.transcripts add column if not exists keep boolean not null default false;
alter table public.transcripts add column if not exists folder text;
alter table public.videos add column if not exists keep boolean not null default false;
alter table public.videos add column if not exists folder text;
alter table public.downloads add column if not exists keep boolean not null default false;
alter table public.downloads add column if not exists folder text;
