-- 11: "Reel from a video" (cut reels out of a long or horizontal video)
alter table public.videos add column if not exists clip jsonb;

-- allow the new voice value 'clip' (the video's own sound)
alter table public.videos drop constraint if exists videos_voice_check;
alter table public.videos add constraint videos_voice_check
  check (voice in ('ai_male', 'ai_female', 'own_recording', 'own_clone', 'clip'));

-- Check (should show: clip_ready = true)
select exists (
  select 1 from information_schema.columns
  where table_schema = 'public' and table_name = 'videos' and column_name = 'clip'
) and exists (
  select 1 from pg_constraint
  where conname = 'videos_voice_check' and pg_get_constraintdef(oid) like '%clip%'
) as clip_ready;
