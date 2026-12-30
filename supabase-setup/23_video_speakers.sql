-- 23: a conversation in a video script ("शिव: …", "पुरुष 1: …"): the voice of every speaker,
-- e.g. {"शिव": "male", "महाकाल": "male_deep", "स्थान": "story"}. Empty = one voice, as before.
-- Running it twice changes nothing.

alter table public.videos add column if not exists speaker_voices jsonb not null default '{}'::jsonb;

-- Check: should show speaker_voices
select column_name from information_schema.columns
where table_schema = 'public' and table_name = 'videos' and column_name = 'speaker_voices';
