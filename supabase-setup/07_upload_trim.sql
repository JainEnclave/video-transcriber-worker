-- Download only a part of a video/song (start and end time, in seconds)
-- Run once in Supabase Dashboard > SQL Editor (after 06). Safe to run again.
alter table public.downloads add column if not exists start_sec numeric;
alter table public.downloads add column if not exists end_sec   numeric;

-- Check
select count(*) = 2 as trim_columns
from information_schema.columns
where table_name = 'downloads' and column_name in ('start_sec', 'end_sec');
