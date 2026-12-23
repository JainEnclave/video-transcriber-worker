-- 13: text from photos / screenshots / camera scans / PDF (saved in History like a transcript)
-- Run this BEFORE deploying the new edge function.
alter table public.transcripts add column if not exists source_lang text;

alter table public.transcripts drop constraint if exists transcripts_platform_check;
alter table public.transcripts add constraint transcripts_platform_check
  check (platform in ('youtube', 'facebook', 'instagram', 'other', 'image'));

-- Check (should show: ocr_ready = true)
select exists (
  select 1 from information_schema.columns
  where table_schema = 'public' and table_name = 'transcripts' and column_name = 'source_lang'
) and exists (
  select 1 from pg_constraint
  where conname = 'transcripts_platform_check' and pg_get_constraintdef(oid) like '%image%'
) as ocr_ready;
