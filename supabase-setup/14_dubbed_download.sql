-- 14: download a video with its voice translated into another language
-- Run this BEFORE deploying the new edge function.
alter table public.downloads add column if not exists dub jsonb;

-- Check (should show: dub_ready = true)
select exists (
  select 1 from information_schema.columns
  where table_schema = 'public' and table_name = 'downloads' and column_name = 'dub'
) as dub_ready;
