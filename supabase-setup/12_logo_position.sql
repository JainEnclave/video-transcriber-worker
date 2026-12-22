-- 12: where the logo goes in a video (asked every time)
alter table public.videos add column if not exists logo_pos text not null default 'top_right';

-- Check (should show: logo_pos_ready = true)
select exists (
  select 1 from information_schema.columns
  where table_schema = 'public' and table_name = 'videos' and column_name = 'logo_pos'
) as logo_pos_ready;
