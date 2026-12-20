-- Video Transcriber: option to also write song lyrics
-- Run once in Supabase Dashboard > SQL Editor (project: AudioVideo Project).
alter table public.transcripts
  add column if not exists include_lyrics boolean not null default false;

-- Check: should return include_lyrics | boolean
select column_name, data_type
from information_schema.columns
where table_schema = 'public' and table_name = 'transcripts' and column_name = 'include_lyrics';
