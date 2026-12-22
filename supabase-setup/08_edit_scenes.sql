-- "Edit scenes": change the pictures of a finished video and re-make it
-- Run once in Supabase Dashboard > SQL Editor (after 07). Safe to run again.
alter table public.videos add column if not exists editable      boolean not null default false;
alter table public.videos add column if not exists scenes        jsonb;   -- scene list saved after making
alter table public.videos add column if not exists scene_changes jsonb;   -- changes asked for the next re-make
alter table public.videos add column if not exists remake        boolean not null default false;
alter table public.videos add column if not exists remake_count  int     not null default 0;
alter table public.videos add column if not exists remake_day    date;

-- Check
select count(*) = 6 as edit_columns
from information_schema.columns
where table_name = 'videos'
  and column_name in ('editable', 'scenes', 'scene_changes', 'remake', 'remake_count', 'remake_day');
