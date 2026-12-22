-- 10: SRT subtitle file for a finished transcript (made on request)
alter table public.transcripts add column if not exists srt text;
alter table public.transcripts add column if not exists srt_status text;

-- Check (should show: srt_columns = true)
select count(*) = 2 as srt_columns
from information_schema.columns
where table_schema = 'public' and table_name = 'transcripts' and column_name in ('srt', 'srt_status');
