-- Video style: caption look, word highlight, voice speed, language, logo, end text
-- Run once in Supabase Dashboard > SQL Editor (after 08). Safe to run again.
alter table public.videos add column if not exists caption_style text    not null default 'classic';
alter table public.videos add column if not exists highlight     boolean not null default false;
alter table public.videos add column if not exists voice_speed   int     not null default 0;
alter table public.videos add column if not exists language      text    not null default 'hindi';
alter table public.videos add column if not exists add_logo      boolean not null default false;
alter table public.videos add column if not exists end_text      text;

-- Check
select count(*) = 6 as style_columns
from information_schema.columns
where table_name = 'videos'
  and column_name in ('caption_style', 'highlight', 'voice_speed', 'language', 'add_logo', 'end_text');
